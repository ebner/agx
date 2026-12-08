"""Independently validate a dataset file against its world with qwen3.8:27b (make_dataset.check):
every planted fact stated with correct details, no contradictions with facts true at that date.
Filler scenes (long world) are only checked for contradictions with their background facts.
Writes the per-scene result into the dataset ("validated" + "validation") and prints a summary.
Usage: validate_dataset.py dataset_claude.json [--only S01,S02]
       validate_dataset.py --world world_long.json --dataset results/dataset_long.json
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from benchio import read_json, write_json
from make_dataset import check

HERE = os.path.dirname(os.path.abspath(__file__))
ap = argparse.ArgumentParser(description="validate a generated dataset against its world")
ap.add_argument(
    "dataset_pos", nargs="?", metavar="dataset", help="dataset file (same as --dataset)"
)
ap.add_argument("--dataset", help="dataset file (relative to this directory or absolute)")
ap.add_argument(
    "--world", default="world.json", help="world file (relative to this directory or absolute)"
)
ap.add_argument("--only", default="", help="comma list of scene ids")
a = ap.parse_args()
if not (a.dataset or a.dataset_pos):
    ap.error("a dataset file is required")
path = os.path.join(HERE, a.dataset or a.dataset_pos)
world = read_json(os.path.join(HERE, a.world))
scenes = {s["id"]: s for s in world["scenes"]}
ds = read_json(path)
only = set(a.only.split(",")) if a.only else None
for sid, s in sorted(ds["sessions"].items()):
    if only and sid not in only:
        continue
    res = check(world, scenes[sid], s["messages"]) or {"facts": [], "contradictions": []}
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
