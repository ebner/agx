"""Independently validate a dataset file against world.json with qwen3.8:27b (make_dataset.check):
every planted fact stated with correct details, no contradictions with facts true at that date.
Writes the per-scene result into the dataset ("validated" + "validation") and prints a summary.
Usage: validate_dataset.py dataset_claude.json [--only S01,S02]
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from benchio import read_json, write_json
from make_dataset import check

HERE = os.path.dirname(os.path.abspath(__file__))
path = os.path.join(HERE, sys.argv[1])
world = read_json(os.path.join(HERE, "world.json"))
scenes = {s["id"]: s for s in world["scenes"]}
ds = read_json(path)
only = set(sys.argv[sys.argv.index("--only") + 1].split(",")) if "--only" in sys.argv else None
for sid, s in sorted(ds["sessions"].items()):
    if only and sid not in only:
        continue
    res = check(world, scenes[sid], s["messages"])
    missing = [f["id"] for f in res["facts"] if not f["stated"]] + [
        f for f in scenes[sid]["facts"] if f not in {x["id"] for x in res["facts"]}
    ]
    contra = [{"fact": c["fact_id"], "why": c["explanation"]} for c in res["contradictions"]]
    s["validated"] = not missing and not contra
    s["validation"] = {"missing": missing, "contradictions": contra}
    print(sid, "OK" if s["validated"] else f"FAIL missing={missing} contra={contra}", flush=True)
    write_json(path, ds, ensure_ascii=False, indent=1)
print(
    "validated",
    sum(1 for s in ds["sessions"].values() if s.get("validated")),
    "/",
    len(ds["sessions"]),
)
