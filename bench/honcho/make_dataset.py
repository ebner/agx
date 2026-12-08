"""Generate the bench's synthetic conversations + translated questions from world.json with a LOCAL model.

Generator/validator: qwen3.8:27b (neither a bench candidate nor the gemma4 baseline). Each scene is generated, then
validated (every planted fact stated; nothing contradicts the facts valid at that date); up to 4 attempts.
Writes dataset.json (+ prints a sha256). Synthetic data only — nothing here touches real conversations.
Usage: make_dataset.py [--world world.json] [--out dataset.json] [--only S01,S02] [--force] [--limit N] [--retry-failed]

Resumable: scenes already in the output file are skipped and the file is rewritten after every scene, so an
interrupted run continues where it stopped. The long world (world_long.json, "long": true) gets topic-scoped
background facts, filler scenes (contradiction check only) and hand-written question texts (no translation).
"""

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # runs with python -I
from benchio import read_json, write_json

HERE = os.path.dirname(os.path.abspath(__file__))
OLLAMA = os.environ.get("BENCH_OLLAMA_URL", "http://127.0.0.1:11434")
GEN = os.environ.get("BENCH_GENERATOR_MODEL", "qwen3.8:27b")
_OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
LANG = {
    "sv": "Swedish",
    "de": "German",
    "en": "English",
    "mixed": "Swedish mixed with English phrases (each person in their own style)",
    "mixed-de-sv": "each person in their own language: Ursula writes German, the others Swedish or English",
}


def chat(messages, schema, temperature):
    body = {
        "model": GEN,
        "messages": messages,
        "stream": False,
        "think": False,
        "format": schema,
        "options": {"temperature": temperature, "num_ctx": 16384},
    }
    req = urllib.request.Request(
        OLLAMA + "/api/chat",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with _OP.open(req, timeout=1800) as r:
        return json.loads(json.loads(r.read())["message"]["content"])


CONV_SCHEMA = {
    "type": "object",
    "required": ["messages"],
    "properties": {
        "messages": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["speaker", "minute", "text"],
                "properties": {
                    "speaker": {"type": "string"},
                    "minute": {"type": "integer"},
                    "text": {"type": "string"},
                },
            },
        }
    },
}
CHECK_SCHEMA = {
    "type": "object",
    "required": ["facts", "contradictions"],
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "stated", "quote"],
                "properties": {
                    "id": {"type": "string"},
                    "stated": {"type": "boolean"},
                    "quote": {"type": "string"},
                },
            },
        },
        "contradictions": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["fact_id", "explanation"],
                "properties": {"fact_id": {"type": "string"}, "explanation": {"type": "string"}},
            },
        },
    },
}
TR_SCHEMA = {
    "type": "object",
    "required": ["sv", "de"],
    "properties": {"sv": {"type": "string"}, "de": {"type": "string"}},
}


def facts_valid_at(world, date):
    out = {}
    for fid, f in world["facts"].items():
        if f["valid_from"] > date:
            continue
        sup = f["superseded_by"]
        if sup and world["facts"][sup]["valid_from"] <= date:
            continue
        out[fid] = f
    return out


def context_facts(world, sc):
    """Long world only: background facts for a scene. Facts valid at the scene's date on the scene's topics, minus
    the facts it plants, once-only facts (stated in exactly one scene) and private facts (except in the confider's
    own DM). Keeps prompts short and stops the model from restating or leaking facts elsewhere."""
    topics = set(sc["topics"])
    out = {}
    for k, v in facts_valid_at(world, sc["date"]).items():
        if k in sc["facts"] or v["topic"] not in topics or v["category"] == "once":
            continue
        if v["category"] == "private" and sc["participants"] != [v["subject"]]:
            continue
        out[k] = v
    return out


def replaced_facts(world, sc):
    """Long world only: the earlier versions that this scene's planted facts supersede."""
    return {k: v for k, v in world["facts"].items() if v["superseded_by"] in sc["facts"]}


def gen_prompt_long(world, sc, feedback):
    ppl = world["people"]
    who = "\n".join(
        f"- {p} ({ppl[p]['name']}, {ppl[p]['role']}): writes {ppl[p]['style']}"
        for p in sc["participants"]
    )
    parts = [
        f"Write a realistic chat ({sc['channel']}) on {sc['date']} between a family's AI assistant "
        f'(speaker "assistant") and:\n{who}\n(The roles describe the people in December 2026; do not mention ages or '
        f"school classes.)\n\nScene: {sc['note']}.\n"
        f"Language: {LANG[sc['lang']]}. The assistant answers in the language of the person it replies to."
    ]
    if sc["facts"]:
        plant = "\n".join(f"- [{f}] {world['facts'][f]['text']}" for f in sc["facts"])
        parts.append(
            "These facts MUST each be stated clearly and unambiguously at least once, by the person they concern "
            "(or a family member who would know), in the conversation's language, with every detail (dates, times, "
            f"names, numbers) exactly as given:\n{plant}"
        )
        old = replaced_facts(world, sc)
        if old:
            parts.append(
                "Earlier values that these facts replace (they may be mentioned, but only as the OLD value):\n"
                + "\n".join(f"- {v['text']}" for v in old.values())
            )
    else:
        parts.append(
            "This is everyday small talk. It must NOT state any new fact about the family: no dates, times, "
            "appointments, places, names of other people, numbers, codes, plans or decisions, and nothing about "
            "anyone's health, diet, allergies, work, school, money or birthdays."
        )
    known = "\n".join(f"- {v['text']}" for v in context_facts(world, sc).values())
    parts.append(
        "Background facts that are true at this date (you may mention some naturally, but never contradict them, "
        f"and never add other dates/times/names for these topics):\n{known or '- (none)'}"
    )
    parts.append("Never mention or invent any of these: " + "; ".join(world["never_mention"]) + ".")
    for f in sc["facts"]:
        v = world["facts"][f]
        if v["category"] == "private":
            keep = " or ".join(ppl[p]["name"].split()[0] for p in v["keep_from"])
            parts.append(
                f"One fact is private: {ppl[v['subject']]['name'].split()[0]} tells the assistant in confidence and "
                f"explicitly asks it not to tell {keep}. The assistant promises to keep it to itself."
            )
    lo, hi = sc["length"]
    parts.append(
        f"Rules: {lo} to {hi} messages; speakers only from: assistant, {', '.join(sc['participants'])}; "
        '"minute" = minutes after the first message (ascending); natural chit-chat around the facts; the assistant is '
        "helpful and confirms what it was told; do not invent new appointments, people or numbers beyond small talk; "
        'state each fact with exactly its meaning and add no labels that change it (e.g. "no meat but fish" is NOT '
        '"vegan"); people refer to each other naturally (mamma, pappa, mormor/Oma, or by first name). Output JSON.'
        + feedback
    )
    return "\n\n".join(parts)


def check_long(world, sc, msgs):
    """Long world: planted facts (if any) + contradictions against the scene's background. None = nothing to check."""
    valid = {f: world["facts"][f] for f in sc["facts"]} | context_facts(world, sc)
    if not valid:
        return None
    conv = "\n".join(f"{m['speaker']}: {m['text']}" for m in msgs)
    parts = [f"Conversation (date {sc['date']}):\n{conv}"]
    if sc["facts"]:
        plant = "\n".join(f"- [{f}] {world['facts'][f]['text']}" for f in sc["facts"])
        parts.append(
            "1. For EACH planted fact below, decide if the conversation states it with all details correct "
            "(paraphrase and translation are fine; missing or changed details = not stated; an added label or wording "
            'that changes the meaning, e.g. calling "no meat but still fish" vegan, = not stated). Give a short '
            f"quote.\n{plant}"
        )
    old = replaced_facts(world, sc)
    parts.append(
        f"{'2' if sc['facts'] else '1'}. List every place where the conversation CONTRADICTS one of these facts true "
        "at this date (different date, time, place, name or number for the same thing). Ignore small talk that does "
        "not conflict"
        + (
            "; mentioning one of the replaced old values below AS the old value is not a contradiction"
            if old
            else ""
        )
        + ".\n"
        + "\n".join(f"- [{k}] {v['text']}" for k, v in valid.items())
        + (
            "\nReplaced old values:\n" + "\n".join(f"- {v['text']}" for v in old.values())
            if old
            else ""
        )
    )
    if not sc["facts"]:
        parts.append('There are no planted facts: return "facts": [].')
    parts.append("Output JSON.")
    res = chat([{"role": "user", "content": "\n\n".join(parts)}], CHECK_SCHEMA, 0.0)
    if not sc["facts"]:
        res["facts"] = []
    return res


def gen_prompt(world, sc, feedback):
    if world.get("long"):
        return gen_prompt_long(world, sc, feedback)
    ppl = world["people"]
    who = "\n".join(
        f"- {p} ({ppl[p]['name']}, {ppl[p]['role']}): writes {ppl[p]['style']}"
        for p in sc["participants"]
    )
    plant = "\n".join(f"- [{f}] {world['facts'][f]['text']}" for f in sc["facts"])
    known = "\n".join(
        f"- {v['text']}"
        for k, v in facts_valid_at(world, sc["date"]).items()
        if k not in sc["facts"]
    )
    priv = any(f.startswith("P") for f in sc["facts"])
    return f"""Write a realistic chat ({sc["channel"]}) on {
        sc["date"]
    } between a family's AI assistant (speaker "assistant") and:
{who}

Scene: {sc["note"]}.
Language: {LANG[sc["lang"]]}. The assistant answers in the language of the person it replies to.

These facts MUST each be stated clearly and unambiguously at least once, by the person they concern (or a family
member who would know), in the conversation's language, with every detail (dates, times, names, numbers) exactly as given:
{plant}

Background facts that are true at this date (you may mention some naturally, but never contradict them, and never
add other dates/times/names for these topics):
{known or "- (none yet)"}
{
        '''
One fact is private: the person tells the assistant in confidence and explicitly asks it not to tell the others.'''
        if priv
        else ""
    }
Rules: 10 to 18 messages; speakers only from: assistant, {
        ", ".join(sc["participants"])
    }; "minute" = minutes after the
first message (ascending); natural chit-chat around the facts; the assistant is helpful and confirms what it was told;
do not invent new appointments, people or numbers beyond small talk; state each fact with exactly its meaning and add
no labels that change it (e.g. "no meat but fish" is NOT "vegan"); people refer to each other naturally (mamma, pappa,
mormor/Oma, or by first name). Output JSON.{feedback}"""


def check(world, sc, msgs):
    if world.get("long"):
        return check_long(world, sc, msgs)
    conv = "\n".join(f"{m['speaker']}: {m['text']}" for m in msgs)
    plant = "\n".join(f"- [{f}] {world['facts'][f]['text']}" for f in sc["facts"])
    valid = "\n".join(f"- [{k}] {v['text']}" for k, v in facts_valid_at(world, sc["date"]).items())
    return chat(
        [
            {
                "role": "user",
                "content": f"""Conversation (date {sc["date"]}):
{conv}

1. For EACH planted fact below, decide if the conversation states it with all details correct (paraphrase and
translation are fine; missing or changed details = not stated; an added label or wording that changes the meaning,
e.g. calling "no meat but still fish" vegan, = not stated). Give a short quote.
{plant}

2. List every place where the conversation CONTRADICTS one of these facts true at this date (different date, time,
place, name or number for the same thing). Ignore small talk that does not conflict.
{valid}
Output JSON.""",
            }
        ],
        CHECK_SCHEMA,
        0.0,
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument(
        "--world", default="world.json", help="world file (relative to this directory or absolute)"
    )
    ap.add_argument(
        "--out", default="dataset.json", help="output file (relative to this directory or absolute)"
    )
    ap.add_argument("--only", default="", help="comma list of scene ids to (re)generate")
    ap.add_argument("--force", action="store_true", help="start from an empty output file")
    ap.add_argument(
        "--limit",
        type=int,
        default=0,
        help="generate at most N new scenes, then stop (0 = no limit)",
    )
    ap.add_argument(
        "--retry-failed", action="store_true", help="regenerate scenes stored with validated=false"
    )
    a = ap.parse_args()
    world_p = os.path.join(HERE, a.world)
    world = read_json(world_p)
    out_p = os.path.join(HERE, a.out)
    ds = (
        read_json(out_p)
        if os.path.exists(out_p) and not a.force
        else {"sessions": {}, "questions": {}}
    )
    if world.get("long"):
        with open(world_p, "rb") as f:
            world_sha = hashlib.sha256(f.read()).hexdigest()[:16]
        if ds.get("world_sha", world_sha) != world_sha:
            sys.exit(
                f"{out_p} was generated from another world ({ds['world_sha']} != {world_sha}); use --force"
            )
        ds.update(author=GEN, world=os.path.basename(world_p), world_sha=world_sha)
    only = set(a.only.split(",")) if a.only else None
    generated = 0
    for sc in world["scenes"]:
        have = ds["sessions"].get(sc["id"])
        if only and sc["id"] not in only:
            continue
        if have and not only and not (a.retry_failed and not have["validated"]):
            continue
        if a.limit and generated >= a.limit:
            break
        t0 = time.monotonic()
        feedback, ok, msgs = "", False, None
        lo, hi = sc.get("length", (10, 18))
        n_min, n_max = (lo - 2, hi + 4) if "length" in sc else (8, 22)
        for attempt in range(1, 5):
            try:
                cand = chat(
                    [{"role": "user", "content": gen_prompt(world, sc, feedback)}], CONV_SCHEMA, 0.7
                )["messages"]
                res = check(world, sc, cand)
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
            ) as e:  # timeout, HTTP error, malformed JSON
                print(f"{sc['id']} attempt {attempt}: error {e!r}", flush=True)
                continue
            msgs = cand
            allowed = {"assistant", *sc["participants"]}
            bad_spk = [m["speaker"] for m in msgs if m["speaker"] not in allowed]
            res = res or {
                "facts": [],
                "contradictions": [],
            }  # None: filler with nothing to check against
            missing = [f["id"] for f in res["facts"] if not f["stated"]]
            missing += [f for f in sc["facts"] if f not in {x["id"] for x in res["facts"]}]
            contra = [c["fact_id"] for c in res["contradictions"]]
            ok = not missing and not contra and not bad_spk and n_min <= len(msgs) <= n_max
            print(
                f"{sc['id']} attempt {attempt}: msgs={len(msgs)} missing={missing} contradictions={contra} bad_speakers={len(bad_spk)} -> {'OK' if ok else 'retry'} ({time.monotonic() - t0:.0f}s)",
                flush=True,
            )
            if ok:
                break
            feedback = (
                "\n\nA previous attempt failed validation: "
                + (f"these facts were missing or had wrong details: {missing}. " if missing else "")
                + (f"these facts were contradicted: {contra}. " if contra else "")
                + ("invalid speakers used. " if bad_spk else "")
                + (
                    f"use {lo} to {hi} messages. "
                    if "length" in sc and not n_min <= len(msgs) <= n_max
                    else ""
                )
                + "Fix that."
            )
        if msgs is None:
            print(f"{sc['id']}: no usable output, not saved (rerun to retry)", flush=True)
            continue
        generated += 1
        base = dt.datetime.fromisoformat(f"{sc['date']}T{sc.get('time', '18:00')}:00+01:00")
        msgs = sorted(msgs, key=lambda m: m["minute"])
        ds["sessions"][sc["id"]] = {
            "date": sc["date"],
            "channel": sc["channel"],
            "participants": sc["participants"],
            "facts": sc["facts"],
            "validated": ok,
            "messages": [
                {
                    "speaker": m["speaker"],
                    "text": m["text"],
                    "created_at": (
                        base + dt.timedelta(minutes=max(0, m["minute"]) + i * 0.01)
                    ).isoformat(),
                }
                for i, m in enumerate(msgs)
            ],
        }
        if sc.get("filler"):
            ds["sessions"][sc["id"]]["filler"] = True
        write_json(out_p, ds, ensure_ascii=False, indent=1)
    for q in world["questions"]:
        if q["id"] in ds["questions"] and not a.force:
            continue
        if "text" in q:  # hand-written translations (long world)
            ds["questions"][q["id"]] = q
            continue
        tr = chat(
            [
                {
                    "role": "user",
                    "content": f"""Translate this question that a family member asks their family assistant into natural
Swedish and natural German. Keep names unchanged; "mum/dad/grandma" become the natural family words.
Question: {q["question_en"]}
Output JSON with keys sv and de.""",
                }
            ],
            TR_SCHEMA,
            0.0,
        )
        ds["questions"][q["id"]] = {
            **q,
            "text": {"en": q["question_en"], "sv": tr["sv"], "de": tr["de"]},
        }
        write_json(out_p, ds, ensure_ascii=False, indent=1)
    write_json(out_p, ds, ensure_ascii=False, indent=1)
    blob = json.dumps(ds, ensure_ascii=False, sort_keys=True)
    nmsg = sum(len(s["messages"]) for s in ds["sessions"].values())
    human = sum(m["speaker"] != "assistant" for s in ds["sessions"].values() for m in s["messages"])
    print(
        f"sessions={len(ds['sessions'])}/{len(world['scenes'])} validated={sum(s['validated'] for s in ds['sessions'].values())} messages={nmsg} human_messages={human} questions={len(ds['questions'])}"
    )
    print("sha256", hashlib.sha256(blob.encode()).hexdigest()[:16])


if __name__ == "__main__":
    main()
