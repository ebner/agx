"""Embedding comparison: hosted vs local embeddings on the synthetic family dataset (no Honcho; raw queries, no prefixes).

Corpus: every message of dataset_claude.json (one vector per message). Queries: every answerable question in
sv/en/de. Relevance (session level): a retrieved message is relevant if its conversation planted one of the
question's facts (world.json). Metrics: MRR@10 and Recall@5 over relevant conversations, paired bootstrap by
question vs the reference (local bge-m3 via host Ollama). Also: local vs hosted bge-m3 equivalence (cosine per text,
top-10 overlap). Prints aggregates only; vectors cached under results/step5/. Synthetic data only.
"""

import json
import os
import random
import sys
import time
import urllib.request

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # runs with python -I
from benchio import read_json, read_text, write_json

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "results", "step5")
KEY = read_text(
    os.path.expanduser(
        os.environ.get("BENCH_OPENROUTER_KEY_FILE", "~/.config/agx/openrouter-bakeoff.key")
    )
).strip()
OLLAMA = os.environ.get("BENCH_OLLAMA_URL", "http://127.0.0.1:11434")
_OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
MODELS = {  # name -> (endpoint, model id, dims used in Honcho)
    "bge-m3 local": ("ollama", "bge-m3", 1024),
    "bge-m3 hosted": ("openrouter", "baai/bge-m3", 1024),
    "pplx-embed-v1-4b": ("openrouter", "perplexity/pplx-embed-v1-4b", 1536),
    "pplx-embed-v1-0.6b": ("openrouter", "perplexity/pplx-embed-v1-0.6b", 1024),
    "text-embedding-3-small": ("openrouter", "openai/text-embedding-3-small", 1536),
    "text-embedding-3-large": ("openrouter", "openai/text-embedding-3-large", 1536),
    "qwen3-embedding-8b": ("openrouter", "qwen/qwen3-embedding-8b", 1536),
}


def embed(endpoint, model, texts):
    out, cost, t0 = [], 0.0, time.time()
    for i in range(0, len(texts), 64):
        chunk = texts[i : i + 64]
        if endpoint == "ollama":
            req = urllib.request.Request(
                OLLAMA + "/v1/embeddings",
                data=json.dumps(
                    {"model": model, "input": chunk, "encoding_format": "float"}
                ).encode(),
                headers={"Content-Type": "application/json"},
            )
            r = json.loads(_OP.open(req, timeout=600).read())
        else:
            req = urllib.request.Request(
                "https://openrouter.ai/api/v1/embeddings",
                data=json.dumps(
                    {"model": model, "input": chunk, "encoding_format": "float"}
                ).encode(),
                headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"},
            )
            r = json.loads(urllib.request.urlopen(req, timeout=600).read())
            cost += (r.get("usage") or {}).get("cost") or 0.0
        out += [d["embedding"] for d in sorted(r["data"], key=lambda d: d["index"])]
    return np.asarray(out, dtype=np.float32), cost, time.time() - t0


def norm(M, d):
    M = M[:, :d]
    return M / np.maximum(np.linalg.norm(M, axis=1, keepdims=True), 1e-12)


def main():
    os.makedirs(OUT, exist_ok=True)
    ds = read_json(os.path.join(HERE, "dataset_claude.json"))
    docs, doc_sess = [], []
    for sid, s in ds["sessions"].items():
        for m in s["messages"]:
            docs.append(m["text"])
            doc_sess.append(sid)
    doc_sess = np.array(doc_sess)
    fact_sessions = {}
    for sid, s in ds["sessions"].items():
        for f in s["facts"]:
            fact_sessions.setdefault(f, set()).add(sid)
    qs = [q for q in ds["questions"].values() if q["kind"] not in ("unanswerable", "private")]
    queries, qmeta = [], []
    for q in qs:
        rel = set().union(*[fact_sessions.get(f, set()) for f in q["facts"]])
        for lang in ("sv", "en", "de"):
            queries.append(q["text"][lang])
            qmeta.append((q["id"], lang, q["kind"], rel))
    res, vecs, info = {}, {}, {}
    for name, (ep, model, dims) in MODELS.items():
        cache = os.path.join(OUT, name.replace(" ", "_") + ".npz")
        if os.path.exists(cache):
            z = np.load(cache)
            D, Q = z["D"], z["Q"]
            info[name] = read_json(cache + ".json")
        else:
            D, c1, t1 = embed(ep, model, docs)
            Q, c2, t2 = embed(ep, model, queries)
            np.savez(cache, D=D, Q=Q)
            info[name] = {
                "native_dim": int(D.shape[1]),
                "usd": round(c1 + c2, 6),
                "docs_per_s": round(len(docs) / t1, 1),
                "query_ms": round(1000 * t2 / len(queries), 1),
            }
            write_json(cache + ".json", info[name])
        d = min(dims, D.shape[1])
        Dn, Qn = norm(D, d), norm(Q, d)
        vecs[name] = (Dn, Qn)
        S = Qn @ Dn.T
        rows = []
        for i, (qid, lang, kind, rel) in enumerate(qmeta):
            top = np.argsort(-S[i])[:10]
            hits = [doc_sess[t] in rel for t in top]
            rr = next((1 / (k + 1) for k, h in enumerate(hits) if h), 0.0)
            got = {doc_sess[t] for t in top[:5]} & rel
            rows.append((qid, lang, kind, rr, len(got) / max(1, min(len(rel), 5))))
        res[name] = rows
        info[name]["dims_used"] = d
    ref = res["bge-m3 local"]

    def boot(vals_by_q, reps=4000):
        qids = sorted(vals_by_q)
        rng = random.Random(5)
        bs = []
        for _ in range(reps):
            vs = [v for q in (rng.choice(qids) for _ in qids) for v in vals_by_q[q]]
            bs.append(sum(vs) / len(vs))
        bs.sort()
        allv = [v for q in qids for v in vals_by_q[q]]
        return (
            round(sum(allv) / len(allv), 3),
            round(bs[int(0.025 * reps)], 3),
            round(bs[int(0.975 * reps)], 3),
        )

    summary = {}
    for name, rows in res.items():
        byq, dq = {}, {}
        for r, rr in zip(rows, ref, strict=True):
            byq.setdefault(r[0], []).append(r[3])
            dq.setdefault(r[0], []).append(r[3] - rr[3])
        lang = {
            lang: round(float(np.mean([r[3] for r in rows if r[1] == lang])), 3)
            for lang in ("sv", "en", "de")
        }
        summary[name] = {
            **info[name],
            "mrr10": boot(byq),
            "r5": round(float(np.mean([r[4] for r in rows])), 3),
            "mrr_by_query_lang": lang,
            "d_mrr_vs_local_bge": boot(dq) if name != "bge-m3 local" else None,
        }
    # local vs hosted bge-m3 equivalence
    (Dl, Ql), (Dh, Qh) = vecs["bge-m3 local"], vecs["bge-m3 hosted"]
    cos = np.concatenate([(Dl * Dh).sum(1), (Ql * Qh).sum(1)])
    Sl, Sh = Ql @ Dl.T, Qh @ Dh.T
    overlap = np.mean(
        [
            len(set(np.argsort(-Sl[i])[:10]) & set(np.argsort(-Sh[i])[:10])) / 10
            for i in range(len(Ql))
        ]
    )
    summary["_bge_local_vs_hosted"] = {
        "cosine_min": round(float(cos.min()), 5),
        "cosine_mean": round(float(cos.mean()), 6),
        "top10_overlap": round(float(overlap), 3),
    }
    summary["_setup"] = {"docs": len(docs), "queries": len(queries), "questions": len(qs)}
    write_json(os.path.join(OUT, "summary.json"), summary, indent=1)
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
