"""Record the hosted demo's starting conversations (agent/app/demo_seed.jsonl).

Runs each chosen thread through a running agent exactly as the cockpit's customer widget would
(follow-ups carry the AI's previous reply as the desk's message) and saves the records it stores.
Run it against a freshly started agent, so the mock numbers these tickets T00001, T00002, ... in order.

    python eval/record_demo_seed.py --agent https://trackaroo-agent.onrender.com
"""
import argparse
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parent.parent
RW, DEV = ROOT / "eval/real_world", ROOT / "dev/labelled"
# source thread, customer follow-ups, board lane set by the desk, minutes ago per turn (oldest first)
SEED = [
    (RW / "threads/R005.json", ["Rehne do, Tuesday wali booking cancel kar do. Aur 14 Dec ko gas top up ka jo "
                                "charge kiya tha woh refund karo, kaam hi nahi kiya."], None, [14, 2]),
    (RW / "threads/R018.json", [], None, [6]),
    (DEV / "threads/D038.json", [], None, [19]),
    (DEV / "threads/D032.json", [], None, [28]),
    (RW / "threads/R002.json", [], None, [41]),
    (DEV / "threads/D044.json", [], None, [57]),
    (RW / "threads/R017.json", [], "advisor", [82]),
    (DEV / "threads/D054.json", [], None, [106]),
    (DEV / "threads/D012.json", [], "resolved", [148]),
]


def follow_up(th, reply, text, n):
    """The widget's follow-up: the whole thread, the AI's reply as the desk's message, then the new text."""
    msgs = sorted(th["messages"], key=lambda m: m["ts"])
    last_c = [m for m in msgs if m["sender"] == "customer"][-1]
    prior = list(th["messages"])
    if reply:
        prior.append({"id": f"m{len(prior) + 1}", "channel": last_c["channel"], "sender": "dealer",
                      "phone": last_c["phone"], "ts": th["now"], "type": "text", "text": reply})
    start = max(datetime.fromisoformat(th["now"]), datetime.fromisoformat(msgs[-1]["ts"])) + timedelta(minutes=2)
    prior.append({"id": f"m{len(prior) + 1}", "channel": last_c["channel"], "sender": "customer",
                  "phone": last_c["phone"], "ts": start.isoformat(timespec="seconds"), "type": "text", "text": text})
    base = th["thread_id"].split("~")[0]
    return {**th, "thread_id": f"{base}~{n}", "now": (start + timedelta(minutes=1)).isoformat(timespec="seconds"),
            "messages": prior}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", required=True)
    ap.add_argument("--out", default=str(ROOT / "agent/app/demo_seed.jsonl"))
    ap.add_argument("--pause", type=float, default=20, help="seconds between turns: free tiers allow ~8k tokens/min")
    a = ap.parse_args()
    http = httpx.Client(base_url=a.agent.rstrip("/"), timeout=90)
    if http.get("/api/tickets").json().get("items"):
        sys.exit("the agent already has conversations: start it fresh so ticket numbers begin at T00001")
    out = []
    first = True
    for src, follows, lane, ages in SEED:
        th = json.loads(src.read_text(encoding="utf-8"))
        th = {**th, "thread_id": "DEMO-" + th["thread_id"]}
        for n in range(len(follows) + 1):
            if not first:
                time.sleep(a.pause)
            first = False
            http.post("/process", json=th).raise_for_status()
            rec = http.get("/api/tickets/" + quote(th["thread_id"], safe="")).json()
            rec["age_min"] = ages[n]
            if n == len(follows) and lane:
                rec["lane"] = lane
                if lane == "advisor":
                    rec["handover"] = {"by": "advisor"}
            out.append(rec)
            t, tr = rec["ticket"], rec["trace"]
            print(f"{t['thread_id']:<14} {t['intent']:<17} {t['booking']['status']:<17} {t['booking'].get('ticket_id')} "
                  f"esc={t['escalation']['reason']:<11} lead={t['sales_lead']['interest']:<11} nh={t['needs_human']} "
                  f"adv={tr.get('advisor')} by={(tr.get('llm') or {}).get('answered_by')}\n    reply: {tr.get('reply')}")
            if not (tr.get("llm") or {}).get("answered_by"):
                sys.exit(f"{t['thread_id']} fell back to rules (no model free). Nothing written: "
                         "restart the agent and run again later.")
            if n < len(follows):
                th = follow_up(th, tr.get("reply"), follows[n], n + 2)
    Path(a.out).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in out), encoding="utf-8")
    print(f"wrote {len(out)} records to {a.out}")


if __name__ == "__main__":
    main()
