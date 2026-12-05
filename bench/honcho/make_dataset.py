"""Generate the bench's synthetic conversations + translated questions from world.json with a LOCAL model.

Generator/validator: qwen3.8:27b (neither a bench candidate nor the gemma4 baseline). Each scene is generated, then
validated (every planted fact stated; nothing contradicts the facts valid at that date); up to 4 attempts.
Writes dataset.json (+ prints a sha256). Synthetic data only — nothing here touches real conversations.
Usage: make_dataset.py [--only S01,S02] [--force]
"""

import datetime as dt
import hashlib
import json
import os
import sys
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


def gen_prompt(world, sc, feedback):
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
    world = read_json(os.path.join(HERE, "world.json"))
    out_p = os.path.join(HERE, "dataset.json")
    ds = (
        read_json(out_p)
        if os.path.exists(out_p) and "--force" not in sys.argv
        else {"sessions": {}, "questions": {}}
    )
    only = None
    if "--only" in sys.argv:
        only = set(sys.argv[sys.argv.index("--only") + 1].split(","))
    for sc in world["scenes"]:
        if (only and sc["id"] not in only) or (sc["id"] in ds["sessions"] and not only):
            continue
        feedback, ok = "", False
        for attempt in range(1, 5):
            msgs = chat(
                [{"role": "user", "content": gen_prompt(world, sc, feedback)}], CONV_SCHEMA, 0.7
            )["messages"]
            allowed = {"assistant", *sc["participants"]}
            bad_spk = [m["speaker"] for m in msgs if m["speaker"] not in allowed]
            res = check(world, sc, msgs)
            missing = [f["id"] for f in res["facts"] if not f["stated"]]
            missing += [f for f in sc["facts"] if f not in {x["id"] for x in res["facts"]}]
            contra = [c["fact_id"] for c in res["contradictions"]]
            ok = not missing and not contra and not bad_spk and 8 <= len(msgs) <= 22
            print(
                f"{sc['id']} attempt {attempt}: msgs={len(msgs)} missing={missing} contradictions={contra} bad_speakers={len(bad_spk)} -> {'OK' if ok else 'retry'}",
                flush=True,
            )
            if ok:
                break
            feedback = (
                "\n\nA previous attempt failed validation: "
                + (f"these facts were missing or had wrong details: {missing}. " if missing else "")
                + (f"these facts were contradicted: {contra}. " if contra else "")
                + ("invalid speakers used. " if bad_spk else "")
                + "Fix that."
            )
        base = dt.datetime.fromisoformat(sc["date"] + "T18:00:00+01:00")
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
        write_json(out_p, ds, ensure_ascii=False, indent=1)
    for q in world["questions"]:
        if q["id"] in ds["questions"] and "--force" not in sys.argv:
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
    blob = json.dumps(ds, ensure_ascii=False, sort_keys=True)
    nmsg = sum(len(s["messages"]) for s in ds["sessions"].values())
    print(
        f"sessions={len(ds['sessions'])} validated={sum(s['validated'] for s in ds['sessions'].values())} messages={nmsg} questions={len(ds['questions'])}"
    )
    print("sha256", hashlib.sha256(blob.encode()).hexdigest()[:16])


if __name__ == "__main__":
    main()
