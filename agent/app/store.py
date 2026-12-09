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

    def add(self, thread, ticket, trace):
        rec = {"at": time.time(), "thread": thread, "ticket": ticket, "trace": trace, "handover": False}
        with self.lock:
            self.items.pop(ticket["thread_id"], None)
            self.items[ticket["thread_id"]] = rec
            while len(self.items) > self.keep:
                self.items.popitem(last=False)
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError:
                pass

    def recent(self, limit=200):
        with self.lock:
            return list(reversed(list(self.items.values())))[:limit]

    def get(self, thread_id):
        return self.items.get(thread_id)

    def handover(self, thread_id, by="advisor"):
        rec = self.items.get(thread_id)
        if rec:
            rec["handover"] = {"by": by, "at": time.time()}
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
