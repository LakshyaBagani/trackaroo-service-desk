"""Provider-agnostic chat client (OpenAI-compatible) with rate-limit handling.

- A sliding-window limiter keeps us under the provider's requests/min and tokens/min,
  so we usually wait a little instead of getting a 429.
- On 429 we honour Retry-After and back off. If the wait would not fit, or the endpoint
  fails for any other reason (auth, billing, 5xx, timeout, bad JSON), we move to the next
  endpoint in LLM_CHAIN (e.g. a second free model, then a paid one). Each endpoint gets a
  share of the remaining time so the later ones can still answer. If every endpoint fails,
  the pipeline falls back to rules.
- Parameters a provider rejects (temperature on reasoning models, reasoning_effort on
  others, response_format on some free models) are dropped once and remembered.
"""
import asyncio
import json
import re
import time
from collections import deque

import httpx

from .config import Settings


class LLMError(Exception):
    pass


class RateLimited(LLMError):
    pass


class Unusable(LLMError):
    """Auth or billing refused (401/402/403): retrying soon will not help."""


class Usage:
    """Per-thread accounting that ends up in the ticket's `usage` field."""

    def __init__(self):
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.rate_limited = 0
        self.attempts = []  # for the cockpit trace
        self.answered_by = None  # "provider:model" of the endpoint that gave the answer

    def add(self, u: dict):
        self.calls += 1
        self.prompt_tokens += max(0, int(u.get("prompt_tokens") or 0))
        self.completion_tokens += max(0, int(u.get("completion_tokens") or 0))

    def add_unanswered(self):
        """A request that reached the provider but gave no usable answer (timeout, 5xx).
        It may still have consumed quota, so it counts as a call; its tokens are unknown."""
        self.calls += 1

    def as_dict(self):
        return {"llm_calls": self.calls, "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens}


class SlidingLimiter:
    """At most `rpm` requests and `tpm` tokens in any 60 s window (0 = unlimited)."""

    def __init__(self, rpm: int, tpm: int):
        self.rpm, self.tpm = rpm, tpm
        self.events = deque()  # (timestamp, tokens)
        self.lock = asyncio.Lock()

    def _prune(self, now):
        while self.events and now - self.events[0][0] >= 60:
            self.events.popleft()

    async def acquire(self, tokens: int, deadline: float, max_wait: float | None = None):
        """Wait for capacity. With max_wait, refuse (RateLimited) rather than wait longer than that,
        so the caller can move to another model instead of queueing."""
        if not self.rpm and not self.tpm:
            return
        async with self.lock:
            while True:
                now = time.monotonic()
                self._prune(now)
                used = sum(t for _, t in self.events)
                ok_r = not self.rpm or len(self.events) < self.rpm
                ok_t = not self.tpm or used + tokens <= self.tpm or not self.events
                if ok_r and ok_t:
                    self.events.append((now, tokens))
                    return
                wait = 60 - (now - self.events[0][0]) + 0.05
                if now + wait > deadline:
                    raise RateLimited("client-side limiter: no capacity before deadline")
                if max_wait is not None and wait > max_wait:
                    raise RateLimited(f"client-side limiter: {wait:.0f}s until capacity")
                await asyncio.sleep(wait)


def _retry_after(r: httpx.Response):
    h = r.headers
    for key in ("retry-after-ms",):
        if key in h:
            try:
                return float(h[key]) / 1000
            except ValueError:
                pass
    if "retry-after" in h:
        try:
            return float(h["retry-after"])
        except ValueError:
            pass
    m = re.search(r"try again in ([\d.]+)(ms|s)", r.text)
    if m:
        v = float(m.group(1))
        return v / 1000 if m.group(2) == "ms" else v
    return None


def parse_json_object(text: str):
    if not text:
        return None
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        v = json.loads(t)
        return v if isinstance(v, dict) else None
    except ValueError:
        pass
    i, j = t.find("{"), t.rfind("}")
    if i != -1 and j > i:
        try:
            v = json.loads(t[i:j + 1])
            return v if isinstance(v, dict) else None
        except ValueError:
            return None
    return None


class LLMClient:
    def __init__(self, s: Settings, http: httpx.AsyncClient):
        self.s = s
        self.http = http
        self.endpoints = list(s.chain)
        # per endpoint: its own rate window and its own memory of rejected parameters
        self.limiters = {ep.label: SlidingLimiter(ep.rpm, ep.tpm) for ep in self.endpoints}
        self.dropped = {ep.label: set() for ep in self.endpoints}
        self.cooldown = {}  # label -> monotonic time until which the endpoint is skipped
        self.sem = asyncio.Semaphore(max(1, s.max_concurrency))
        self.stats = {"calls": 0, "rate_limited": 0, "errors": 0, "fallback_used": 0,
                      "chain": [ep.label for ep in self.endpoints], "answered_by": {}}

    def _body(self, ep, system, user):
        body = {
            "model": ep.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_object"},
            "temperature": 0,
        }
        if ep.reasoning_effort:
            body["reasoning_effort"] = ep.reasoning_effort
        for p in self.dropped[ep.label]:
            body.pop(p, None)
        return body

    async def complete_json(self, system: str, user: str, usage: Usage, deadline: float) -> dict:
        last = None
        n = len(self.endpoints)
        for i, ep in enumerate(self.endpoints):
            now = time.monotonic()
            left = deadline - now
            if left < 4:
                break
            # The last endpoint may use all the time left. Earlier ones get just over half of it
            # (at least 20 s), so a hung or rate-limited provider still leaves room for the next.
            share = left if i == n - 1 else max(min(left, 20.0), left * 0.55)
            if i < n - 1 and self.cooldown.get(ep.label, 0) > now:
                continue  # refused auth/billing a moment ago: skip it for a while, keep the last one
            try:
                out = await self._complete(ep, system, user, usage, min(deadline, now + share), spill=i < n - 1)
            except LLMError as e:
                last = e
                if isinstance(e, Unusable):
                    self.cooldown[ep.label] = time.monotonic() + self.COOLDOWN_S
                usage.attempts.append({"model": ep.label, "status": f"failover: {str(e)[:120]}", "ms": 0})
                continue
            usage.answered_by = ep.label
            self.stats["answered_by"][ep.label] = self.stats["answered_by"].get(ep.label, 0) + 1
            if i:
                self.stats["fallback_used"] += 1
            return out
        raise last or LLMError("no LLM endpoint could answer in time")

    # With another model after this one, never wait longer than this for capacity: move on.
    SPILL_WAIT_S = 2.0
    # After a 401/402/403 (bad key, billing), skip that model for this long before trying again.
    COOLDOWN_S = 300.0

    async def _complete(self, ep, system, user, usage: Usage, deadline: float, spill: bool = False) -> dict:
        model = ep.label
        url = ep.base_url + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if ep.api_key:
            headers["Authorization"] = "Bearer " + ep.api_key
        est_tokens = (len(system) + len(user)) // 4 + 700  # ~4 chars/token, plus the answer
        transient = rl = 0
        json_retry = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining < 4:
                raise LLMError("thread time budget exhausted before LLM answered")
            body = self._body(ep, system, user)
            await self.limiters[ep.label].acquire(est_tokens, deadline, self.SPILL_WAIT_S if spill else None)
            t0 = time.monotonic()
            try:
                async with self.sem:
                    left = deadline - time.monotonic()  # queueing for the semaphore eats into the budget
                    if left < 4:
                        raise LLMError("thread time budget exhausted while queued for the LLM")
                    r = await self.http.post(url, json=body, headers=headers, timeout=min(60.0, left - 2))
            except (httpx.TimeoutException, httpx.TransportError) as e:
                if isinstance(e, httpx.TimeoutException) and not isinstance(e, httpx.ConnectTimeout):
                    usage.add_unanswered()
                transient += 1
                usage.attempts.append({"model": model, "status": type(e).__name__, "ms": int((time.monotonic() - t0) * 1000)})
                if transient >= 3:
                    raise LLMError(f"transport: {e}")
                await asyncio.sleep(min(2 ** transient, 8))
                continue
            ms = int((time.monotonic() - t0) * 1000)
            usage.attempts.append({"model": model, "status": r.status_code, "ms": ms})

            if r.status_code == 200:
                try:
                    data = r.json()
                except ValueError:
                    data = {}
                self.stats["calls"] += 1
                usage.add(data.get("usage") or {} if isinstance(data, dict) else {})
                if not isinstance(data, dict) or data.get("error") or not data.get("choices"):
                    # e.g. OpenRouter reports upstream errors inside a 200 body
                    transient += 1
                    if transient >= 3:
                        raise LLMError(f"provider returned an error body: {str(data)[:200]}")
                    await asyncio.sleep(min(2 ** transient, 8))
                    continue
                choice = data["choices"][0] if isinstance(data["choices"][0], dict) else {}
                content = (choice.get("message") or {}).get("content") or ""
                parsed = parse_json_object(content)
                if parsed is not None:
                    return parsed
                if not json_retry:  # one retry on malformed JSON
                    json_retry = True
                    continue
                raise LLMError("model did not return a JSON object")

            if r.status_code == 400:
                msg = r.text
                newly = [p for p in ("temperature", "reasoning_effort", "response_format")
                         if p in body and p in msg]
                if newly:
                    self.dropped[ep.label].update(newly)
                    continue
                self.stats["errors"] += 1
                raise LLMError(f"HTTP 400: {msg[:300]}")

            if r.status_code == 429:
                rl += 1
                usage.rate_limited += 1
                self.stats["rate_limited"] += 1
                wait = _retry_after(r) or min(2 ** rl, 20)
                if rl > 4 or time.monotonic() + wait > deadline - 6 or (spill and wait > self.SPILL_WAIT_S):
                    raise RateLimited(f"429 from {model}")
                await asyncio.sleep(wait)
                continue

            if r.status_code >= 500:
                usage.add_unanswered()
                transient += 1
                if transient >= 3:
                    self.stats["errors"] += 1
                    raise LLMError(f"HTTP {r.status_code}")
                await asyncio.sleep(min(2 ** transient, 8))
                continue

            self.stats["errors"] += 1
            if r.status_code in (401, 402, 403):
                raise Unusable(f"HTTP {r.status_code}: {r.text[:300]}")
            raise LLMError(f"HTTP {r.status_code}: {r.text[:300]}")
