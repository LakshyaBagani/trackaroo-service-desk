"""Record the hosted demo's starting conversations (agent/app/demo_seed.jsonl).

Runs each chosen thread through a running agent exactly as the cockpit's customer widget would
(follow-ups carry the AI's previous reply as the desk's message) and saves the records it stores.
Run it against a freshly started agent, so the mock numbers these tickets T00001, T00002, ... in order.

    python eval/record_demo_seed.py --agent https://trackaroo-agent.onrender.com

With a local agent and its own local mock, --mock lets it outlast a spent daily quota: when no model
is free it waits for the soonest one, puts the mock back as it was before that turn and tries again,
so every saved answer comes from a model and the ticket numbers stay contiguous.

    python eval/record_demo_seed.py --agent http://127.0.0.1:8002 --mock http://127.0.0.1:8096 --pause 30
"""
import argparse
import json
import re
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


def restore_mock(mock: httpx.Client, done: list[dict]):
    """Put a local mock back exactly where it was before the failed turn: reset it, then file the
    tickets recorded so far again, in order, with their slots. Ticket numbers stay contiguous."""
    mock.post("/admin/reset").raise_for_status()
    for r in done:
        t = r["ticket"]
        body = {"thread_id": t["thread_id"], "customer_id": t["customer_id"], "intent": t["intent"],
                "slot_id": t["booking"].get("slot_id"), "summary": r["trace"].get("summary") or "",
                "escalate": t["escalation"]["escalate"]}
        for _ in range(10):  # the mock fails ~15% of calls; the same key makes a retry safe
            resp = mock.post("/create_ticket", json=body, headers={"Idempotency-Key": f"trackaroo-{t['thread_id']}"})
            if resp.status_code == 200:
                assert resp.json()["ticket_id"] == t["booking"]["ticket_id"], (resp.json(), t["booking"])
                break
            time.sleep(0.5)
        else:
            sys.exit(f"could not restore {t['thread_id']} in the mock")


def wait_hint(tr) -> float:
    """Seconds until the soonest model frees up, from the 429s in the trace."""
    secs = [int(x) for a in (tr.get("llm") or {}).get("attempts", []) for x in re.findall(r"retry in (\d+)s", str(a.get("status")))]
    return min(secs) if secs else 120


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", required=True)
    ap.add_argument("--out", default=str(ROOT / "agent/app/demo_seed.jsonl"))
    ap.add_argument("--pause", type=float, default=20, help="seconds between turns: free tiers allow ~8k tokens/min")
    ap.add_argument("--mock", help="the agent's mock, if local: when no model is free, wait, restore the mock and retry")
    ap.add_argument("--tries", type=int, default=15)
    ap.add_argument("--only", type=int, help="record just the first N seed conversations, e.g. to redo one model mistake; "
                                   "ticket numbers still start at T00001, so the records splice back in place")
    a = ap.parse_args()
    http = httpx.Client(base_url=a.agent.rstrip("/"), timeout=90)
    mock = httpx.Client(base_url=a.mock.rstrip("/"), timeout=30) if a.mock else None
    if http.get("/api/tickets").json().get("items"):
        sys.exit("the agent already has conversations: start it fresh so ticket numbers begin at T00001")
    out = []
    first = True
    seed = SEED[:a.only] if a.only else SEED
    for src, follows, lane, ages in seed:
        th = json.loads(src.read_text(encoding="utf-8"))
        th = {**th, "thread_id": "DEMO-" + th["thread_id"]}
        for n in range(len(follows) + 1):
            if not first:
                time.sleep(a.pause)
            first = False
            for attempt in range(a.tries):
                if attempt and mock:
                    restore_mock(mock, out)
                http.post("/process", json=th).raise_for_status()
                rec = http.get("/api/tickets/" + quote(th["thread_id"], safe="")).json()
                if (rec["trace"].get("llm") or {}).get("answered_by") or not mock:
                    break
                w = wait_hint(rec["trace"]) + 15
                print(f"{th['thread_id']}: no model free, waiting {w:.0f}s", flush=True)
                time.sleep(w)
            rec["age_min"] = ages[n]
            if n == len(follows) and lane:
                rec["lane"] = lane
                if lane == "advisor":
                    rec["handover"] = {"by": "advisor"}
            out.append(rec)
            t, tr = rec["ticket"], rec["trace"]
            print(f"{t['thread_id']:<14} {t['intent']:<17} {t['booking']['status']:<17} {t['booking'].get('ticket_id')} "
                  f"esc={t['escalation']['reason']:<11} lead={t['sales_lead']['interest']:<11} nh={t['needs_human']} "
                  f"adv={tr.get('advisor')} by={(tr.get('llm') or {}).get('answered_by')}\n    reply: {tr.get('reply')}", flush=True)
            if not (tr.get("llm") or {}).get("answered_by"):
                sys.exit(f"{t['thread_id']} fell back to rules (no model free). Nothing written: "
                         "restart the agent and run again later.")
            if n < len(follows):
                th = follow_up(th, tr.get("reply"), follows[n], n + 2)
    Path(a.out).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in out), encoding="utf-8")
    print(f"wrote {len(out)} records to {a.out}")


if __name__ == "__main__":
    main()
