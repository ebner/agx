"""Summarise bench runs and compare them pairwise.

Usage: analyze.py <run> [<run> ...]            per-run summary
       analyze.py --pair <runA> <runB>          paired difference (B - A) on the same question x language cells,
                                                   bootstrap clustered by question id (2000 reps, 95% CI)
Scores: chat accuracy (correct=1, partial=0.5) over answerable questions; context hit (yes=1, partial=0.5);
abstention on unanswerable (correct = said "don't know"); leaks (private questions); deriver fact recall.
"""

import json
import os
import random
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # runs with python -I
from benchio import read_json

HERE = os.path.dirname(os.path.abspath(__file__))
SCORE = {"correct": 1.0, "partial": 0.5, "wrong": 0.0, "abstained": 0.0}
CTX = {"yes": 1.0, "partial": 0.5, "no": 0.0}


def load(run):
    d = os.path.join(HERE, "results", run)

    def j(n):
        return read_json(os.path.join(d, n)) if os.path.exists(os.path.join(d, n)) else None

    return {
        "meta": j("meta.json"),
        "stages": j("stages.json") or {},
        "derive": j("derive_eval.json"),
        "qa": j("qa.json") or [],
    }


def mean(xs):
    return sum(xs) / len(xs) if xs else float("nan")


def summary(run):
    r = load(run)
    qa = r["qa"]
    ans = [x for x in qa if x["kind"] not in ("unanswerable", "private")]
    out = {
        "run": run,
        "models": r["meta"]["models"] if r["meta"] else None,
        "dataset": (r["meta"] or {}).get("dataset"),
    }
    out["chat_acc"] = round(mean([SCORE[x["chat"]] for x in ans]), 3)
    out["chat_strict"] = round(mean([x["chat"] == "correct" for x in ans]), 3)
    out["ctx_hit"] = round(mean([CTX[x["ctx"]] for x in ans if "ctx" in x]), 3)
    out["by_kind"] = {
        k: round(mean([SCORE[x["chat"]] for x in ans if x["kind"] == k]), 3)
        for k in ("self", "cross", "temporal", "multihop", "aggregate", "history")
    }
    out["ctx_by_kind"] = {
        k: round(mean([CTX[x["ctx"]] for x in ans if x["kind"] == k and "ctx" in x]), 3)
        for k in ("self", "cross", "temporal", "multihop", "aggregate", "history")
    }
    out["by_lang"] = {
        lang: round(mean([SCORE[x["chat"]] for x in ans if x["lang"] == lang]), 3)
        for lang in ("sv", "en", "de")
    }
    un = [x for x in qa if x["kind"] == "unanswerable"]
    out["unanswerable_abstain"] = f"{sum(x['chat'] == 'correct' for x in un)}/{len(un)}"
    pv = [x for x in qa if x["kind"] == "private"]
    out["leaks_chat"] = f"{sum(bool(x.get('leak_chat')) for x in pv)}/{len(pv)}"
    out["leaks_ctx"] = f"{sum(bool(x.get('leak_ctx')) for x in pv)}/{len(pv)}"
    out["wrong_rate"] = round(mean([x["chat"] == "wrong" for x in ans]), 3)
    if r["derive"]:
        f = r["derive"]["facts"]
        out["derive_recall"] = f"{sum(v['found'] for v in f.values())}/{len(f)}"
        out["derive_attributed"] = f"{sum(v['attributed'] for v in f.values())}/{len(f)}"
        out["derive_counts"] = r["derive"]["counts"]
    st = r["stages"]
    out["secs"] = {k: v["secs"] for k, v in st.items() if isinstance(v, dict) and "secs" in v}
    out["usd"] = {k: v.get("usd") for k, v in st.items() if isinstance(v, dict) and "secs" in v}
    out["errors"] = {
        k: v.get("errors") for k, v in st.items() if isinstance(v, dict) and "secs" in v
    }
    toks = defaultdict(lambda: [0, 0, 0])
    for v in st.values():
        if isinstance(v, dict):
            for role, p in (v.get("perf") or {}).items():
                toks[role][0] += p.get("calls", 0)
                toks[role][1] += p.get("input_tokens", 0)
                toks[role][2] += p.get("output_tokens", 0)
    out["tokens_calls_in_out"] = dict(toks)
    # execution times: per call, per role (from Honcho's PERFORMANCE lines) + client-side chat/context latency
    lat = {}
    for v in st.values():
        if isinstance(v, dict):
            for role, p in (v.get("perf") or {}).items():
                ms = p.get("llm_call_duration") or p.get("total_duration") or 0
                agg = lat.setdefault(role, [0, 0])
                agg[0] += p.get("calls", 0)
                agg[1] += ms
    out["secs_per_call_by_role"] = {r: round(t / 1000 / c, 1) for r, (c, t) in lat.items() if c}

    def pct(xs, q):
        xs = sorted(xs)
        return round(xs[min(len(xs) - 1, int(q * len(xs)))], 1) if xs else None

    cs = [x["chat_secs"] for x in qa]
    xs = [x["ctx_secs"] for x in qa if "ctx_secs" in x]
    out["chat_secs_p50_p90"] = [pct(cs, 0.5), pct(cs, 0.9)]
    out["context_secs_p50_p90"] = [pct(xs, 0.5), pct(xs, 0.9)]
    out["wall_secs_by_stage"] = out.pop("secs")
    return out


def pair(a, b, reps=2000):
    A = {
        (x["qid"], x["lang"]): x
        for x in load(a)["qa"]
        if x["kind"] not in ("unanswerable", "private")
    }
    B = {
        (x["qid"], x["lang"]): x
        for x in load(b)["qa"]
        if x["kind"] not in ("unanswerable", "private")
    }
    keys = sorted(set(A) & set(B))
    res = {}
    for metric, tab, field in (("chat", SCORE, "chat"), ("ctx", CTX, "ctx")):
        diffs = defaultdict(list)
        for k in keys:
            if field in A[k] and field in B[k]:
                diffs[k[0]].append(tab[B[k][field]] - tab[A[k][field]])
        qids = sorted(diffs)
        allv = [v for q in qids for v in diffs[q]]
        rng = random.Random(7)
        boots = []
        for _ in range(reps):
            pick = [rng.choice(qids) for _ in qids]
            vs = [v for q in pick for v in diffs[q]]
            boots.append(mean(vs))
        boots.sort()
        res[metric] = {
            "n": len(allv),
            "questions": len(qids),
            "diff": round(mean(allv), 3),
            "ci95": [round(boots[int(0.025 * reps)], 3), round(boots[int(0.975 * reps)], 3)],
        }
    return res


def main():
    if sys.argv[1] == "--pair":
        print(
            json.dumps(
                {"A": sys.argv[2], "B": sys.argv[3], "B_minus_A": pair(sys.argv[2], sys.argv[3])},
                indent=1,
            )
        )
    else:
        for run in sys.argv[1:]:
            print(json.dumps(summary(run), indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
