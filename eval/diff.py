"""Show every field where the agent disagrees with the labels, grouped by field.

Usage: python eval/diff.py --outputs eval/outputs --labels dev/labelled/labels [--field urgency]
"""
import argparse
import json
from collections import defaultdict
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from score import field_matches  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outputs", default="eval/outputs")
    ap.add_argument("--labels", default="dev/labelled/labels")
    ap.add_argument("--field")
    a = ap.parse_args()
    bad = defaultdict(list)
    abstains = []
    for f in sorted(Path(a.labels).glob("*.json")):
        lab = json.loads(f.read_text())
        tid, exp = lab["thread_id"], lab["expected"]
        p = Path(a.outputs) / f"{tid}.json"
        rec = json.loads(p.read_text()) if p.exists() else {}
        out = rec.get("output") or {}
        if not out or "intent" not in out:
            bad["ERROR"].append((tid, rec.get("error"), None, ""))
            continue
        if out.get("needs_human"):
            abstains.append((tid, lab.get("acceptable_abstain")))
        if out["intent"] != exp["intent"]:
            bad["intent"].append((tid, out["intent"], exp["intent"], lab.get("notes", "")))
        for k, ok in field_matches(out, exp).items():
            if not ok:
                g = lambda d: d.get(k) if "." not in k else d.get(k.split(".")[0], {}).get(k.split(".")[1])
                o, e = g(out), g(exp)
                if k == "booking":
                    o = {x: out["booking"][x] for x in ("status", "slot_id")}
                if k == "sales_lead":
                    o = {x: out["sales_lead"][x] for x in ("is_lead", "interest")}
                bad[k].append((tid, o, e, lab.get("notes", "")))
    for k, rows in sorted(bad.items(), key=lambda kv: -len(kv[1])):
        if a.field and k != a.field:
            continue
        print(f"\n=== {k}: {len(rows)} wrong")
        for tid, o, e, note in rows:
            print(f"  {tid}: got {json.dumps(o, ensure_ascii=False)}  want {json.dumps(e, ensure_ascii=False)}  | {note[:110]}")
    print(f"\nneeds_human on {len(abstains)} threads: "
          + ", ".join(f"{t}{'' if ok else ' (NOT acceptable)'}" for t, ok in abstains))


if __name__ == "__main__":
    main()
