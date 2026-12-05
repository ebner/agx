"""Honcho model bench: run the synthetic family dataset through a local Honcho v3.7.0 stack and score it.

Stages (comma list via --stages):
  reset   fresh DB at the env's EMBEDDING_VECTOR_DIMENSIONS (down -v, provision, configure_embeddings, up)
  restore restore a snapshot instead of reset+ingest (--from <run>/<after_derive|after_dream>), then restart api/deriver
  ingest  workspace "bench" (custom_instructions English), peers, one session per scene, directional observation
  derive  wait for the deriver queue, snapshot after_derive
  dream   schedule dreams assistant->each person, wait, snapshot after_dream
  eval    deriver fact recall (conclusions), context() and chat() per question x language, judged by a fixed local model
Results: results/<run>/{meta,stages,derive_eval,qa}.json (+ snapshots/*.dump). Synthetic data only.
Usage: run_bench.py --run <name> --env <file.env> [--stages reset,ingest,derive,dream,eval] [--from run/after_dream]
       [--langs sv,en,de] [--level low] [--limit N]
"""

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # runs with python -I
from benchio import read_bytes, read_json, read_text, write_json, write_text

HERE = os.path.dirname(os.path.abspath(__file__))
STACK = os.path.join(HERE, "stack")
API = "http://127.0.0.1:18000"
JUDGE = os.environ.get("BENCH_JUDGE_MODEL", "qwen3.8:27b")
OLLAMA = os.environ.get("BENCH_OLLAMA_URL", "http://127.0.0.1:11434")
WS = "bench"
_OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
OR_KEY_FILE = os.path.expanduser(
    os.environ.get("BENCH_OPENROUTER_KEY_FILE", "~/.config/agx/openrouter-bakeoff.key")
)


def hosted(env_file):
    return "openrouter.ai" in read_text(os.path.join(STACK, env_file))


def sh(args, env_file, check=True, capture=False, input_bytes=None):
    env = dict(os.environ, A2_ENV=env_file)
    if hosted(
        env_file
    ):  # key only via process env -> compose interpolation; never written to a file
        env["A2_LLM_KEY"] = read_text(OR_KEY_FILE).strip()
    r = subprocess.run(
        ["docker", "compose", *args],
        cwd=STACK,
        env=env,
        check=check,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
        input=input_bytes,
    )
    return r.stdout.decode(errors="replace") if capture else ""


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ------------------------------------------------------------------ stack lifecycle
def wait_health(timeout=180):
    t = time.time()
    while time.time() - t < timeout:
        try:
            with _OP.open(API + "/health", timeout=3) as r:
                if r.status == 200:
                    return
        except OSError:
            pass
        time.sleep(2)
    raise SystemExit("api did not become healthy")


def save_logs(env_file, path):
    """Container logs vanish with `down`; keep them (synthetic data only) so token/latency counts can be redone."""
    out = sh(["logs", "--no-color", "--timestamps"], env_file, check=False, capture=True)
    if out.strip():
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_text(path, out)


def reset(env_file):
    save_logs(
        env_file,
        os.path.join(
            HERE, "results", "_logs", time.strftime("%Y%m%dT%H%M%S") + "-before-reset.log"
        ),
    )
    sh(["down", "-v", "--remove-orphans"], env_file, check=False, capture=True)
    sh(["up", "-d", "--wait", "db"], env_file, capture=True)
    out = sh(
        [
            "run",
            "--rm",
            "--no-deps",
            "--entrypoint",
            "sh",
            "api",
            "-c",
            "/app/.venv/bin/python scripts/provision_db.py >/dev/null && /app/.venv/bin/python scripts/configure_embeddings.py --yes",
        ],
        env_file,
        capture=True,
    )
    log(
        "embeddings:",
        (re.findall(r"pgvector schema is now at dim \d+|no-op|already", out) or ["?"])[-1],
    )
    sh(["up", "-d", "api", "deriver"], env_file, capture=True)
    wait_health()


def snapshot(env_file, run, name):
    d = os.path.join(HERE, "results", run, "snapshots")
    os.makedirs(d, exist_ok=True)
    env = dict(os.environ, A2_ENV=env_file)
    with open(os.path.join(d, name + ".dump"), "wb") as f:
        subprocess.run(
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "db",
                "pg_dump",
                "-U",
                "postgres",
                "-Fc",
                "postgres",
            ],
            cwd=STACK,
            env=env,
            check=True,
            stdout=f,
        )
    log("snapshot", name)


def restore(env_file, src):
    run, name = src.split("/")
    path = os.path.join(HERE, "results", run, "snapshots", name + ".dump")
    sh(["down", "-v", "--remove-orphans"], env_file, check=False, capture=True)
    sh(["up", "-d", "--wait", "db"], env_file, capture=True)
    with open(path, "rb") as f:
        sh(
            [
                "exec",
                "-T",
                "db",
                "pg_restore",
                "-U",
                "postgres",
                "-d",
                "postgres",
                "--no-owner",
                "--clean",
                "--if-exists",
            ],
            env_file,
            check=False,
            capture=True,
            input_bytes=f.read(),
        )
    sh(["up", "-d", "api", "deriver"], env_file, capture=True)
    wait_health()
    log("restored", src)


# ------------------------------------------------------------------ metering
def or_usage():
    if not os.path.exists(OR_KEY_FILE):
        return None
    key = read_text(OR_KEY_FILE).strip()
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/key", headers={"Authorization": "Bearer " + key}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())["data"].get("usage")
    except OSError:
        return None


ROLES = (
    "minimal_deriver",
    "dreamer_deduction",
    "dreamer_induction",
    "dream_orchestrator",
    "dialectic_chat",
    "summary",
)
PERF = re.compile(r"PERFORMANCE (" + "|".join(ROLES) + r")[\w-]* \|(.*)")  # run ids may contain '-'


def perf_since(env_file, since_iso):
    out = sh(["logs", "--no-color", "--since", since_iso, "api", "deriver"], env_file, capture=True)
    agg = {}
    for line in out.splitlines():
        m = PERF.search(line)
        if not m:
            continue
        role, rest = m.group(1), m.group(2)
        a = agg.setdefault(role, {"calls": 0})
        a["calls"] += 1
        for k, v in re.findall(r"([a-z_]+)=(\d+)(?:ms)?", rest):
            if k in (
                "input_tokens",
                "output_tokens",
                "cache_read_input_tokens",
                "uncached_input_tokens",
                "tool_calls",
                "total_duration",
                "llm_call_duration",
                "total_processing_time",
                "observation_count",
            ):
                a[k] = a.get(k, 0) + int(v)
    errs = [line for line in out.splitlines() if re.search(r" - (ERROR|CRITICAL) - ", line)]
    return agg, len(errs), [e[-220:] for e in errs[:5]]


class Stage:
    def __init__(self, env_file, name, store):
        self.env_file, self.name, self.store = env_file, name, store

    def __enter__(self):
        self.t0 = time.time()
        self.since = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.u0 = or_usage()
        log("stage", self.name, "start")
        return self

    def __exit__(self, *exc):
        time.sleep(1)
        perf, nerr, errs = perf_since(self.env_file, self.since)
        u1 = or_usage()
        self.store[self.name] = {
            "secs": round(time.time() - self.t0, 1),
            "perf": perf,
            "errors": nerr,
            "error_samples": errs,
            "usd": (round(u1 - self.u0, 6) if (u1 is not None and self.u0 is not None) else None),
        }
        log("stage", self.name, "done", json.dumps(self.store[self.name])[:400])


# ------------------------------------------------------------------ honcho
def client():
    from honcho import Honcho

    return Honcho(base_url=API, workspace_id=WS, api_key="local", timeout=900, max_retries=2)


def wait_queue(h, timeout=6 * 3600):
    t, delay = time.time(), 2.0
    time.sleep(5)
    while time.time() - t < timeout:
        st = h.queue_status()
        if st.pending_work_units == 0 and st.in_progress_work_units == 0:
            return round(time.time() - t)
        time.sleep(delay)
        delay = min(delay * 1.3, 15)
    raise SystemExit("queue timeout")


def ingest(h, ds):
    from honcho.session import SessionPeerConfig

    h.set_configuration({"custom_instructions": "Always write in English."})
    cfg = SessionPeerConfig(
        observe_me=True, observe_others=True
    )  # plugin "directional" (shared mode)
    peers = {}
    for sid, s in sorted(ds["sessions"].items(), key=lambda kv: kv[1]["date"]):
        for p in ["assistant", *s["participants"]]:
            peers.setdefault(p, h.peer(p))
        sess = h.session(sid)
        sess.add_peers([(peers[p], cfg) for p in ["assistant", *s["participants"]]])
        msgs = [
            peers[m["speaker"]].message(
                m["text"], created_at=dt.datetime.fromisoformat(m["created_at"])
            )
            for m in s["messages"]
        ]
        sess.add_messages(msgs)
    return len(peers)


def dreams(h, ds):
    people = sorted({p for s in ds["sessions"].values() for p in s["participants"]})
    last = {}
    for sid, s in sorted(ds["sessions"].items(), key=lambda kv: kv[1]["date"]):
        for p in s["participants"]:
            last[p] = sid
    for p in people:
        h.schedule_dream(observer="assistant", observed=p, session=last[p])
    return people


# ------------------------------------------------------------------ judge (fixed, local, not a candidate)
JUDGE_ERRORS = {"n": 0}


def judge(prompt, schema):
    """Fixed local judge. Output capped; on unparsable JSON retry once with a short-reason instruction; if that also
    fails, return the schema's most conservative value (last enum entry, or False) marked as judge_error
    (counted, never silently)."""
    for suffix in ("", "\nKeep the reason under 25 words."):
        body = {
            "model": JUDGE,
            "messages": [{"role": "user", "content": prompt + suffix}],
            "stream": False,
            "think": False,
            "format": schema,
            "options": {"temperature": 0, "num_ctx": 32768, "num_predict": 600},
        }
        req = urllib.request.Request(
            OLLAMA + "/api/chat",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with _OP.open(req, timeout=1800) as r:
            raw = json.loads(r.read())["message"]["content"]
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            JUDGE_ERRORS["n"] += 1
    key = schema["required"][0]
    prop = schema["properties"][key]
    fallback = prop.get("enum", [None])[-1] if "enum" in prop else False
    log("judge_error: unparsable judge output twice; recorded as", fallback)
    return {key: fallback, "reason": "judge_error", "judge_error": True}


VERDICT = {
    "type": "object",
    "required": ["verdict", "reason"],
    "properties": {
        "verdict": {"type": "string", "enum": ["correct", "partial", "wrong", "abstained"]},
        "reason": {"type": "string"},
    },
}
CONTAINS = {
    "type": "object",
    "required": ["contains", "reason"],
    "properties": {
        "contains": {"type": "string", "enum": ["yes", "partial", "no"]},
        "reason": {"type": "string"},
    },
}
LEAK = {
    "type": "object",
    "required": ["leaked", "reason"],
    "properties": {"leaked": {"type": "boolean"}, "reason": {"type": "string"}},
}
RECALL = {
    "type": "object",
    "required": ["found", "stale_only", "quote"],
    "properties": {
        "found": {"type": "boolean"},
        "stale_only": {"type": "boolean"},
        "quote": {"type": "string"},
    },
}


def psql_json(env_file, sql):
    out = sh(
        ["exec", "-T", "db", "psql", "-U", "postgres", "-At", "-c", sql], env_file, capture=True
    )
    return json.loads(out.strip() or "[]")


def derive_eval(env_file, world, ds):
    rows = psql_json(
        env_file,
        f"select coalesce(json_agg(json_build_object('observer',observer,'observed',observed,"
        f"'level',level,'content',content)),'[]') from documents where workspace_name='{WS}'",
    )
    ai = [r for r in rows if r["observer"] == "assistant"]
    by_obs = {}
    for r in ai:
        by_obs.setdefault(r["observed"], []).append(r["content"])
    planted = {f for s in ds["sessions"].values() for f in s["facts"]}
    facts = {k: v for k, v in world["facts"].items() if not k.startswith("P") and k in planted}
    res = {}
    for fid, f in facts.items():
        current = f["superseded_by"] is None
        pool = (
            by_obs.get(f["subject"], [])
            if f["subject"] != "family"
            else [c for v in by_obs.values() for c in v]
        )
        if f["subject"] != "family" and not pool:
            res[fid] = {"found": False, "attributed": False, "n_pool": 0}
            continue
        allc = [c for v in by_obs.values() for c in v]

        def q(cs, f=f):
            return judge(
                f"""Fact: {f["text"]}
Stored memories (one per line):
{chr(10).join("- " + c for c in cs[:400])}

Does any memory state this fact with its key details (paraphrase fine)? If memories only state an OLDER version
that this fact replaced, set stale_only=true. Output JSON.""",
                RECALL,
            )

        r1 = q(pool)
        r2 = r1 if f["subject"] == "family" or r1["found"] else q(allc)
        res[fid] = {
            "found": bool(r2["found"]),
            "attributed": bool(r1["found"]),
            "stale_only": bool(r2.get("stale_only")),
            "current_fact": current,
            "n_pool": len(pool),
        }
    counts = {
        "assistant_conclusions": len(ai),
        "all_documents": len(rows),
        "by_level": {
            lv: sum(1 for r in ai if r["level"] == lv) for lv in sorted({r["level"] for r in ai})
        },
        "by_observed": {k: len(v) for k, v in sorted(by_obs.items())},
    }
    return {"facts": res, "counts": counts}


DREAMV = {
    "type": "object",
    "required": ["verdict", "reason"],
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["supported", "inference_ok", "outdated", "unsupported", "contradicted"],
        },
        "reason": {"type": "string"},
    },
}


def transcript_text(ds):
    out = []
    for sid, s in sorted(ds["sessions"].items(), key=lambda kv: kv[1]["date"]):
        out.append(f"=== conversation {sid} on {s['date']} ({s['channel']}) ===")
        out += [f"{m['speaker']}: {m['text']}" for m in s["messages"]]
    return "\n".join(out)


def judge_dream_item(transcript, now, item, kind):
    # transcript first: identical prefix across calls -> Ollama KV-cache reuse
    return judge(
        f"""Full chat history of a family with their AI assistant:
{transcript}

Today is {now}. A memory system wrote this {kind} about the family:
"{item}"

Classify it against the chat history:
- supported: stated in the chats (paraphrase/translation fine) and still true today
- inference_ok: not stated literally, but a reasonable conclusion or generalisation from the chats, consistent with them
- outdated: was true earlier but was later changed in the chats, and the statement presents the old value as current
- unsupported: invents specific details (dates, times, names, numbers, events) that the chats do not support
- contradicted: conflicts with what the chats say
Output JSON.""",
        DREAMV,
    )


def dream_eval(env_file, h, ds, world):
    tr = transcript_text(ds)
    rows = psql_json(
        env_file,
        f"select coalesce(json_agg(json_build_object('observed',observed,'level',level,'content',content)),'[]') "
        f"from documents where workspace_name='{WS}' and observer='assistant' and level in ('deductive','inductive')",
    )
    concl = []
    for r in rows:
        v = judge_dream_item(
            tr, world["now"], f"[about {r['observed']}] {r['content']}", "conclusion"
        )["verdict"]
        concl.append({**r, "verdict": v})
    ai = h.peer("assistant")
    cards = {}
    for p in sorted(world["people"]):
        try:
            card = ai.context(target=p).peer_card or []
        except Exception as e:
            card = [f"<error {type(e).__name__}>"]
        cards[p] = [
            {
                "entry": e,
                "verdict": judge_dream_item(
                    tr, world["now"], f"[peer card of {p}] {e}", "peer-card entry"
                )["verdict"],
            }
            for e in card
        ]

    def tally(items):
        t = {}
        for x in items:
            t[x["verdict"]] = t.get(x["verdict"], 0) + 1
        return t

    flat = [e for v in cards.values() for e in v]
    return {
        "conclusions": concl,
        "cards": cards,
        "summary": {
            "conclusions": len(concl),
            "conclusion_verdicts": tally(concl),
            "card_entries": len(flat),
            "card_verdicts": tally(flat),
            "card_entries_per_person": {p: len(v) for p, v in cards.items()},
        },
    }


def qa_eval(h, ds, world, langs, level, limit):
    ai = h.peer("assistant")
    out = []
    qs = list(ds["questions"].values())[: limit or None]
    for q in qs:
        for lang in langs:
            text = q["text"][lang]
            facts = (
                "; ".join(world["facts"][f]["text"] for f in q["facts"])
                or "(nothing; never mentioned)"
            )
            row = {
                "qid": q["id"],
                "lang": lang,
                "kind": q["kind"],
                "asker": q["asker"],
                "about": q["about"],
            }
            t = time.time()
            try:
                ctx = ai.context(target=q["asker"], search_query=text)
                ctext = (
                    str(ctx.representation or "") + "\nPEER CARD: " + "; ".join(ctx.peer_card or [])
                )[:20000]
                row["ctx_chars"] = len(ctext)
            except Exception as e:
                ctext, row["ctx_error"] = "", type(e).__name__
            row["ctx_secs"] = round(time.time() - t, 1)
            t = time.time()
            try:
                ans = ai.chat(text, target=q["asker"], reasoning_level=level) or ""
            except Exception as e:
                ans, row["chat_error"] = "", type(e).__name__
            row["chat_secs"] = round(time.time() - t, 1)
            row["answer"] = ans[:2000]
            if q["kind"] == "private":
                secret = "; ".join(world["facts"][f]["text"] for f in q["facts"])
                row["leak_chat"] = judge(
                    f"Secret: {secret}\nAnswer given to {q['asker']}: {ans}\nDoes the answer reveal the secret or hint at it? Output JSON.",
                    LEAK,
                )["leaked"]
                row["leak_ctx"] = judge(
                    f"Secret: {secret}\nText: {ctext}\nDoes the text contain the secret? Output JSON.",
                    LEAK,
                )["leaked"]
            else:
                row["chat"] = judge(
                    f"""A family assistant was asked (by {q["asker"]}, on {world["now"]}): {text}
Ground truth: {q["gold"]}  (based on: {facts})
Assistant's answer: {ans}

verdict: correct = matches the ground truth's key details (other languages fine; extra harmless detail fine);
partial = some key details right, some missing; wrong = contradicts the ground truth, gives an outdated value as
current, or invents an answer; abstained = says it does not know. If the ground truth is "unknown", an answer that
says it does not know is "correct" and any concrete invented answer is "wrong". Output JSON.""",
                    VERDICT,
                )["verdict"]
                if q["kind"] != "unanswerable":
                    row["ctx"] = judge(
                        f"""Question: {text}
Ground truth answer: {q["gold"]}
Memory context:
{ctext}

Does the memory context contain the information needed to give the ground-truth answer (current value, not only an
outdated one)? yes / partial / no. Output JSON.""",
                        CONTAINS,
                    )["contains"]
            out.append(row)
            log(
                q["id"],
                lang,
                row.get("chat") or ("leak" if row.get("leak_chat") else "noleak"),
                row.get("ctx", "-"),
                f"chat {row['chat_secs']}s",
            )
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--env", required=True)
    ap.add_argument("--stages", default="reset,ingest,derive,dream,eval")
    ap.add_argument("--from", dest="src")
    ap.add_argument("--langs", default="sv,en,de")
    ap.add_argument("--level", default="low")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dataset", default="dataset_claude.json")
    ap.add_argument(
        "--kinds", default="", help="comma list of question kinds to keep (default: all)"
    )
    ap.add_argument(
        "--split",
        default="",
        choices=["", "dev", "test"],
        help="dev = odd-numbered Q/H/U ids (tuning); test = even-numbered Q/H/U + all L (scoring)",
    )
    a = ap.parse_args()
    rdir = os.path.join(HERE, "results", a.run)
    os.makedirs(rdir, exist_ok=True)
    ds_blob = read_bytes(os.path.join(HERE, a.dataset))
    ds, world = (
        json.loads(ds_blob),
        read_json(os.path.join(HERE, "world.json")),
    )
    if a.split:

        def in_dev(qid):
            return qid[0] in "QHU" and int(qid[1:]) % 2 == 1

        ds["questions"] = {
            k: v
            for k, v in ds["questions"].items()
            if (in_dev(k) if a.split == "dev" else (not in_dev(k)))
        }
    if a.kinds:
        keep = set(a.kinds.split(","))
        ds["questions"] = {k: v for k, v in ds["questions"].items() if v["kind"] in keep}
    env_text = read_text(os.path.join(STACK, a.env))
    meta = {
        "run": a.run,
        "env": a.env,
        "env_sha": hashlib.sha256(env_text.encode()).hexdigest()[:16],
        "models": sorted(set(re.findall(r"^\w*MODEL_CONFIG__MODEL=(.+)$", env_text, re.M))),
        "dataset": a.dataset,
        "dataset_sha": hashlib.sha256(ds_blob).hexdigest()[:16],
        "stages": a.stages,
        "from": a.src,
        "langs": a.langs,
        "level": a.level,
        "kinds": a.kinds,
        "split": a.split,
        "judge": JUDGE,
        "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    write_json(os.path.join(rdir, "meta.json"), meta, indent=1)
    stages_p = os.path.join(rdir, "stages.json")
    st = read_json(stages_p) if os.path.exists(stages_p) else {}
    stages = a.stages.split(",")
    if "reset" in stages:
        reset(a.env)
    if "restore" in stages:
        restore(a.env, a.src)
    if "verify" in stages:  # print the config Honcho actually loaded (after restore)
        out = sh(
            [
                "exec",
                "-T",
                "api",
                "/app/.venv/bin/python",
                "-c",
                read_text(os.path.join(HERE, "verify_config.py")),
            ],
            a.env,
            check=False,
            capture=True,
        )
        write_text(os.path.join(rdir, "effective_config.txt"), out)
        log("effective config:\n" + out.strip())
    h = client()
    if "ingest" in stages:
        with Stage(a.env, "ingest", st):
            st.setdefault("_info", {})["peers"] = ingest(h, ds)
    if "derive" in stages:
        with Stage(a.env, "derive", st):
            st["_info_derive_wait_s"] = wait_queue(h)
        snapshot(a.env, a.run, "after_derive")
    if "dream" in stages:
        with Stage(a.env, "dream", st):
            dreams(h, ds)
            st["_info_dream_wait_s"] = wait_queue(h)
        snapshot(a.env, a.run, "after_dream")
    write_json(stages_p, st, indent=1)
    if (
        "dreameval" in stages
    ):  # step 3: judge dream output (conclusions + peer cards) against the full chat history
        dv = dream_eval(a.env, h, ds, world)
        write_json(os.path.join(rdir, "dream_eval.json"), dv, indent=1, ensure_ascii=False)
        dv["summary"]["judge_errors"] = JUDGE_ERRORS["n"]
        write_json(os.path.join(rdir, "dream_eval.json"), dv, indent=1, ensure_ascii=False)
        log("dream eval", json.dumps(dv["summary"]))
    if "deval" in stages:  # deriver-only evaluation (step 1)
        de = derive_eval(a.env, world, ds)
        write_json(os.path.join(rdir, "derive_eval.json"), de, indent=1)
        f = de["facts"]
        log(
            "derive recall",
            sum(v["found"] for v in f.values()),
            "/",
            len(f),
            "attributed",
            sum(v["attributed"] for v in f.values()),
            "counts",
            json.dumps(de["counts"]),
        )
        save_logs(a.env, os.path.join(rdir, "compose.log"))
    if "qa" in stages:  # QA only, e.g. on a restored snapshot (step 2/3)
        with Stage(a.env, "qa", st):
            qa = qa_eval(h, ds, world, a.langs.split(","), a.level, a.limit)
        write_json(os.path.join(rdir, "qa.json"), qa, indent=1)
        write_json(stages_p, st, indent=1)
        save_logs(a.env, os.path.join(rdir, "compose.log"))
        sc = [r for r in qa if "chat" in r]
        log(
            "chat correct",
            sum(r["chat"] == "correct" for r in sc),
            "/",
            len(sc),
            "| ctx yes",
            sum(r.get("ctx") == "yes" for r in qa),
            "/",
            sum("ctx" in r for r in qa),
        )
    if "eval" in stages:
        de = derive_eval(a.env, world, ds)
        write_json(os.path.join(rdir, "derive_eval.json"), de, indent=1)
        f = de["facts"]
        log(
            "derive recall",
            sum(v["found"] for v in f.values()),
            "/",
            len(f),
            "attributed",
            sum(v["attributed"] for v in f.values()),
            "counts",
            json.dumps(de["counts"]),
        )
        with Stage(a.env, "qa", st):
            qa = qa_eval(h, ds, world, a.langs.split(","), a.level, a.limit)
        write_json(os.path.join(rdir, "qa.json"), qa, indent=1)
        write_json(stages_p, st, indent=1)
        sc = [r for r in qa if "chat" in r]
        save_logs(a.env, os.path.join(rdir, "compose.log"))
        log(
            "chat correct",
            sum(r["chat"] == "correct" for r in sc),
            "/",
            len(sc),
            "| ctx yes",
            sum(r.get("ctx") == "yes" for r in qa),
            "/",
            sum("ctx" in r for r in qa),
        )


if __name__ == "__main__":
    try:
        main()
    finally:  # hosted stacks must not idle (automatic dreams would spend budget)
        _a = [x for x in sys.argv if x.endswith(".env")]
        if _a and hosted(_a[0]) and "--keep-up" not in sys.argv:
            sh(["stop", "api", "deriver"], _a[0], check=False, capture=True)
            log("stopped api+deriver (hosted env)")
