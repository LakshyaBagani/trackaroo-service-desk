"""Record the hosted demo's starting conversations (agent/app/demo_seed.jsonl).

Runs each chosen thread through a running agent exactly as the cockpit's customer widget would
(follow-ups carry the AI's previous reply as the desk's message) and saves the records it stores.
Run it against a freshly started agent, so the mock numbers these tickets T00001, T00002, ... in order.

    python eval/record_demo_seed.py --agent https://trackaroo-agent.onrender.com

With a local agent and its own local mock, --mock lets it outlast a spent daily quota: when no model
is free it waits for the soonest one, puts the mock back as it was before that turn and tries again,
so every saved answer comes from a model and the ticket numbers stay contiguous.

    python eval/record_demo_seed.py --agent http://127.0.0.1:8002 --mock http://127.0.0.1:8096 --pause 30

Add --redo R017 to replace only that conversation in an existing seed.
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


def record_conversation(entry, http, mock, done, pause, tries):
    src, follows, lane, ages = entry
    thread = json.loads(src.read_text(encoding="utf-8"))
    thread["thread_id"] = "DEMO-" + thread["thread_id"]
    for turn in range(len(follows) + 1):
        if done:
            time.sleep(pause)
        for attempt in range(tries):
            if attempt and mock:
                restore_mock(mock, done)
            http.post("/process", json=thread).raise_for_status()
            rec = http.get("/api/tickets/" + quote(thread["thread_id"], safe="")).raise_for_status().json()
            trace = rec["trace"]
            model = (trace.get("llm") or {}).get("answered_by")
            if model or not mock:
                break
            wait = wait_hint(trace) + 15
            print(f"{thread['thread_id']}: no model free, waiting {wait:.0f}s", flush=True)
            time.sleep(wait)
        if not model:
            sys.exit(f"{thread['thread_id']} fell back to rules (no model free). Nothing written: "
                     "restart the agent and run again later.")
        rec["age_min"] = ages[turn]
        if turn == len(follows) and lane:
            rec["lane"] = lane
            if lane == "advisor":
                rec["handover"] = {"by": "advisor"}
        done.append(rec)
        ticket = rec["ticket"]
        print(f"{ticket['thread_id']:<14} {ticket['intent']:<17} {ticket['booking']['status']:<17} {ticket['booking'].get('ticket_id')} "
              f"esc={ticket['escalation']['reason']:<11} lead={ticket['sales_lead']['interest']:<11} nh={ticket['needs_human']} "
              f"adv={trace.get('advisor')} by={model}\n    reply: {trace.get('reply')}", flush=True)
        if turn < len(follows):
            thread = follow_up(thread, trace.get("reply"), follows[turn], turn + 2)


def conversation_rows(lines, src_id):
    base = "DEMO-" + src_id
    rows = [index for index, line in enumerate(lines) if line.strip()
            and json.loads(line)["ticket"]["thread_id"].partition("~")[0] == base]
    if not rows:
        raise ValueError(f"{base} is missing from the seed file")
    return rows


def splice(lines, rows, new_records):
    """Only serialize the replaced rows; leave all other bytes, including line endings, alone."""
    result = lines.copy()
    for index, new in zip(rows, new_records, strict=True):
        line = lines[index]
        old, fresh = json.loads(line)["ticket"], new["ticket"]
        if (old["thread_id"], old["booking"]["ticket_id"]) != (fresh["thread_id"], fresh["booking"]["ticket_id"]):
            raise ValueError(f"thread or ticket number changed for {old['thread_id']}; nothing written")
        ending = line[len(line.rstrip(b"\r\n")):]
        result[index] = json.dumps(new, ensure_ascii=False).encode("utf-8") + ending
    return b"".join(result)


def redo(path, src_id, entry, http, mock, pause, tries):
    lines = path.read_bytes().splitlines(keepends=True)
    rows = conversation_rows(lines, src_id)
    done = [json.loads(line) for line in lines[:rows[0]] if line.strip()]
    start = len(done)
    restore_mock(mock, done)
    count = mock.get("/admin/tickets").raise_for_status().json()["count"]
    expected = json.loads(lines[rows[0]])["ticket"]["booking"]["ticket_id"]
    if expected != f"T{count + 1:05d}":
        sys.exit(f"next mock ticket is T{count + 1:05d}, expected {expected}; nothing written")
    record_conversation(entry, http, mock, done, pause, tries)
    path.write_bytes(splice(lines, rows, done[start:]))
    print(f"replaced {len(rows)} record(s) for DEMO-{src_id} in {path}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", required=True)
    ap.add_argument("--out", default=str(ROOT / "agent/app/demo_seed.jsonl"))
    ap.add_argument("--pause", type=float, default=20, help="seconds between turns: free tiers allow ~8k tokens/min")
    ap.add_argument("--mock", help="the agent's mock, if local: when no model is free, wait, restore the mock and retry")
    ap.add_argument("--tries", type=int, default=15)
    scope = ap.add_mutually_exclusive_group()
    scope.add_argument("--only", type=int, help="record just the first N seed conversations, starting at T00001")
    scope.add_argument("--redo", metavar="SRC_ID", help="replace one conversation in the existing seed (requires --mock)")
    a = ap.parse_args()
    if a.tries < 1:
        ap.error("--tries must be at least 1")
    if a.redo:
        if not a.mock:
            ap.error("--redo requires --mock to restore ticket numbers and slots")
        entry = next((item for item in SEED if item[0].stem == a.redo), None)
        if entry is None:
            ap.error(f"{a.redo} is not in SEED")
    http = httpx.Client(base_url=a.agent.rstrip("/"), timeout=90)
    mock = httpx.Client(base_url=a.mock.rstrip("/"), timeout=30) if a.mock else None
    if http.get("/api/tickets").raise_for_status().json()["items"]:
        sys.exit("the agent already has conversations: start it fresh so ticket numbers begin at T00001")
    if a.redo:
        redo(Path(a.out), a.redo, entry, http, mock, a.pause, a.tries)
        return
    out = []
    for entry in SEED[:a.only] if a.only else SEED:
        record_conversation(entry, http, mock, out, a.pause, a.tries)
    Path(a.out).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in out), encoding="utf-8")
    print(f"wrote {len(out)} records to {a.out}")


if __name__ == "__main__":
    main()
