"""Client for the dealership's mock tools: slow (1-3 s) and flaky (~15% HTTP 503).

Every call retries 503s, timeouts and connection errors with jittered backoff until
the thread's deadline. `create_ticket` always sends a deterministic Idempotency-Key,
so a retry after a failure that happened *after* the commit replays the same ticket
instead of creating a duplicate.
"""
import asyncio
import random
import time

import httpx


class ToolUnavailable(Exception):
    pass


class Tools:
    MAX_ATTEMPTS = 7

    def __init__(self, base_url: str, http: httpx.AsyncClient):
        self.base = base_url.rstrip("/")
        self.http = http

    async def _call(self, method, path, trace, deadline, *, params=None, json=None, headers=None):
        attempt = 0
        while True:
            attempt += 1
            remaining = deadline - time.monotonic()
            if remaining < 1.5:
                raise ToolUnavailable(f"{path}: out of time")
            t0 = time.monotonic()
            status, body, err = None, None, None
            try:
                r = await self.http.request(method, self.base + path, params=params, json=json,
                                            headers=headers, timeout=min(10.0, remaining - 0.5))
                status = r.status_code
                try:
                    body = r.json()
                except ValueError:
                    body = None
            except (httpx.TimeoutException, httpx.TransportError) as e:
                err = type(e).__name__
            trace.append({"tool": path.strip("/"), "params": params or json, "status": status or err,
                          "attempt": attempt, "ms": int((time.monotonic() - t0) * 1000)})
            if status is not None and status != 503 and status < 500:
                return status, body
            if attempt >= self.MAX_ATTEMPTS:
                raise ToolUnavailable(f"{path}: {status or err} after {attempt} attempts")
            await asyncio.sleep(min(0.25 * 2 ** (attempt - 1), 2.0) * (0.5 + random.random()))

    async def lookup(self, trace, deadline, **query):
        status, body = await self._call("GET", "/customer_lookup", trace, deadline, params=query)
        if status == 200 and isinstance(body, dict):
            return body
        return None  # 404 not found / 400

    async def slot(self, date: str, window: str, trace, deadline):
        """Returns (slot_dict | None, reason)."""
        status, body = await self._call("GET", "/slot_availability", trace, deadline,
                                        params={"date": date, "window": window})
        if status == 200 and isinstance(body, dict):
            return body, ("available" if body.get("available") else "full")
        reason = (body or {}).get("reason") if isinstance(body, dict) else None
        return None, reason or f"http_{status}"

    async def create_ticket(self, payload: dict, idem_key: str, trace, deadline):
        """Returns (status_code, body). 409 = slot full (nothing saved)."""
        return await self._call("POST", "/create_ticket", trace, deadline, json=payload,
                                headers={"Idempotency-Key": idem_key})
