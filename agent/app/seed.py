"""Demo conversations for the hosted cockpit, so a first visitor doesn't land on an empty inbox.

Every record in demo_seed.jsonl is a real output of this agent: the threads come from eval/real_world
(public complaints, paraphrased) and dev/labelled, and were run once through this agent with the same
free models and settings as the hosted one (eval/record_demo_seed.py). Nothing in them is edited except the demo-only fields
`age_min` (how long ago it looks) and `lane` (where the desk put it on the board).

Loaded only when DEMO_SEED=1 and the store is empty, so `docker compose` and graded runs never see
it. The mock forgets everything on restart, so each seeded ticket is filed in it again, in the same
order and *without a slot*: new chats then get the next ticket number instead of a duplicate one, and
no slot capacity is used up that a real booking might need.
"""
import asyncio
import json
import logging
import time
from pathlib import Path

import httpx

log = logging.getLogger("trackaroo.seed")
SEED_FILE = Path(__file__).with_name("demo_seed.jsonl")


def read(path: Path = SEED_FILE) -> list[dict]:
    try:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError) as e:
        log.warning("demo seed not loaded: %s", e)
        return []


def load_into(store, records: list[dict], now: float | None = None) -> int:
    """Put the seeded conversations in the store, dated a few minutes to a few hours ago."""
    if store.items or not records:
        return 0
    now = now or time.time()
    with store.lock:
        for r in records:
            rec = {k: v for k, v in r.items() if k != "age_min"}
            rec["at"] = now - float(r.get("age_min", 0)) * 60
            if isinstance(rec.get("handover"), dict):
                rec["handover"] = {**rec["handover"], "at": rec["at"] + 60}
            store.items[rec["ticket"]["thread_id"]] = rec
            store._persist(rec)
    return len(records)


async def sync_mock(http: httpx.AsyncClient, base: str, records: list[dict], wait_s: float = 60) -> list[str]:
    """File the seeded tickets in a fresh mock, oldest number first, without slots. Returns the ids given."""
    base = base.rstrip("/")
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:  # the mock starts alongside us; give it a moment
        try:
            if (await http.get(base + "/health", timeout=3)).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        await asyncio.sleep(1)
    tickets = sorted((r for r in records if r["ticket"]["booking"].get("ticket_id")),
                     key=lambda r: r["ticket"]["booking"]["ticket_id"])
    given = []
    for r in tickets:
        t = r["ticket"]
        body = {"thread_id": t["thread_id"], "customer_id": t["customer_id"], "intent": t["intent"], "slot_id": None,
                "summary": r["trace"].get("summary") or "", "escalate": t["escalation"]["escalate"]}
        for attempt in range(8):  # the mock fails ~15% of calls; the same key makes a retry safe
            try:
                resp = await http.post(base + "/create_ticket", json=body, timeout=10,
                                       headers={"Idempotency-Key": f"trackaroo-{t['thread_id']}"})
                if resp.status_code == 200:
                    given.append(resp.json().get("ticket_id"))
                    break
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.3 * (attempt + 1))
    want = [r["ticket"]["booking"]["ticket_id"] for r in tickets]
    if given != want:
        log.warning("demo seed: mock gave %s, seed has %s", given, want)
    return given
