"""Recent results for the cockpit: in memory, mirrored to a JSONL file (best effort)."""
import json
import threading
import time
from collections import OrderedDict


class Store:
    def __init__(self, path: str, keep: int = 1000):
        self.path, self.keep = path, keep
        self.items: "OrderedDict[str, dict]" = OrderedDict()
        self.lock = threading.Lock()
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                        self.items[rec["ticket"]["thread_id"]] = rec
                    except (ValueError, KeyError):
                        continue
            while len(self.items) > self.keep:
                self.items.popitem(last=False)
        except OSError:
            pass

    LANES = ("needs", "waiting", "advisor", "ai", "resolved")

    def held(self, thread_id):
        """The handover on the latest version of this conversation (ids "X", "X~2", ...), if a person has it."""
        b = str(thread_id).split("~")[0]
        with self.lock:
            return next((r["handover"] for r in reversed(self.items.values())
                         if str(r["ticket"]["thread_id"]).split("~")[0] == b), False)

    def _persist(self, rec):
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def add(self, thread, ticket, trace):
        held = self.held(ticket["thread_id"]) if "~" in str(ticket["thread_id"]) else False
        rec = {"at": time.time(), "thread": thread, "ticket": ticket, "trace": trace, "handover": held}
        with self.lock:
            self.items.pop(ticket["thread_id"], None)
            self.items[ticket["thread_id"]] = rec
            while len(self.items) > self.keep:
                self.items.popitem(last=False)
            self._persist(rec)

    def recent(self, limit=200):
        with self.lock:
            return list(reversed(list(self.items.values())))[:limit]

    def get(self, thread_id):
        return self.items.get(thread_id)

    def set_lane(self, thread_id, lane):
        """Where the desk put this conversation on the board. "advisor" hands it to a person (the AI stops
        acting and replying); "ai" gives it back to the AI. A new customer message clears the lane."""
        if lane is not None and lane not in self.LANES:
            raise ValueError(f"lane must be one of {self.LANES}")
        with self.lock:
            rec = self.items.get(thread_id)
            if not rec:
                return None
            rec["lane"] = lane
            if lane == "advisor" and not rec["handover"]:
                rec["handover"] = {"by": "advisor", "at": time.time()}
            elif lane == "ai":
                rec["handover"] = False
            self._persist(rec)
            return rec

    def handover(self, thread_id, by="advisor"):
        rec = self.items.get(thread_id)
        if rec:
            rec["handover"] = {"by": by, "at": time.time()}
            self._persist(rec)
        return rec

    def stats(self):
        recs = list(self.items.values())
        n = len(recs)
        if not n:
            return {"threads": 0}
        u = [r["ticket"]["usage"] for r in recs]
        lat = sorted(r["trace"].get("latency_ms", 0) for r in recs)
        return {
            "threads": n,
            "avg_llm_calls": sum(x["llm_calls"] for x in u) / n,
            "avg_tokens": sum(x["prompt_tokens"] + x["completion_tokens"] for x in u) / n,
            "latency_p50_ms": lat[n // 2],
            "latency_p95_ms": lat[min(n - 1, int(n * 0.95))],
            "escalations": sum(r["ticket"]["escalation"]["escalate"] for r in recs),
            "leads": sum(r["ticket"]["sales_lead"]["is_lead"] for r in recs),
            "booked": sum(r["ticket"]["booking"]["status"] == "booked" for r in recs),
            "needs_human": sum(r["ticket"]["needs_human"] for r in recs),
            "injections_blocked": sum(r["ticket"]["injection_detected"] for r in recs),
            "rate_limited": sum((r["trace"].get("llm") or {}).get("rate_limited", 0) for r in recs),
        }
