"""Provider-agnostic chat client (OpenAI-compatible) with rate-limit handling.

- A sliding-window limiter per model keeps us under its requests/min and tokens/min (counting
  the tokens each reply really used), so we usually wait a little instead of getting a 429.
- Each thread goes to the model in LLM_CHAIN that can answer soonest, preferring an earlier
  (more accurate) one when it is free within PREFER_EARLIER_S of that.
- On 429 we honour Retry-After and back off. If the wait would not fit, or the model fails
  for any other reason (auth, billing, 5xx, timeout, bad JSON), we pick again among the
  others. Each model gets a share of the remaining time so the others can still answer.
  If every model fails, the pipeline falls back to rules.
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
    def __init__(self, msg, wait=None):
        super().__init__(msg)
        self.wait = wait  # seconds until this model should have capacity again, if known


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
        self.events = deque()  # [timestamp, tokens]; tokens are corrected to actual usage after the reply
        self.lock = asyncio.Lock()

    def _prune(self, now):
        while self.events and now - self.events[0][0] >= 60:
            self.events.popleft()

    @staticmethod
    def settle(ev, tokens: int):
        """Replace the estimate with what the request really used (0 if the provider refused it)."""
        if ev is not None:
            ev[1] = max(0, int(tokens))

    def _wait(self, now, tokens) -> float:
        """Seconds until a request of this size fits: until enough old requests leave the window."""
        self._prune(now)
        n, used = len(self.events), sum(t for _, t in self.events)
        if (not self.rpm or n < self.rpm) and (not self.tpm or used + tokens <= self.tpm or not n):
            return 0.0
        for k, (ts, t) in enumerate(self.events, 1):  # oldest first
            n, used = n - 1, used - t
            if (not self.rpm or n < self.rpm) and (not self.tpm or used + tokens <= self.tpm or not n):
                return 60 - (now - ts) + 0.05
        return 60.05

    def wait_estimate(self, tokens: int) -> float:
        """Seconds until a request of this size would fit (0 if it fits now)."""
        if not self.rpm and not self.tpm:
            return 0.0
        return self._wait(time.monotonic(), tokens)

    async def acquire(self, tokens: int, deadline: float):
        """Wait for capacity, or raise RateLimited if there is none before the deadline."""
        if not self.rpm and not self.tpm:
            return None
        async with self.lock:
            while True:
                now = time.monotonic()
                wait = self._wait(now, tokens)
                if wait <= 0:
                    ev = [now, tokens]
                    self.events.append(ev)
                    return ev
                if now + wait > deadline:
                    raise RateLimited(f"client-side limiter: {wait:.0f}s until capacity, past the deadline", wait)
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
        self.busy_until = {}  # label -> monotonic time a 429 told us to come back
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
        """Ask the model that can answer soonest, preferring an earlier (more accurate) model in the
        chain when it is free within PREFER_EARLIER_S of that. If it fails, pick again among the
        rest. A model that refused auth/billing is skipped for COOLDOWN_S unless nothing else is left."""
        last = None
        est = (len(system) + len(user)) // 4 + 700
        hard_failed, rounds = set(), 0
        while rounds < 8:
            rounds += 1
            now = time.monotonic()
            left = deadline - now
            if left < 4:
                break
            open_ = [(i, ep) for i, ep in enumerate(self.endpoints) if ep.label not in hard_failed]
            warm = [(i, ep) for i, ep in open_ if self.cooldown.get(ep.label, 0) <= now]
            # only models that free up in time to answer within this thread's budget
            cands = [c for c in ((i, ep, self._ready_in(ep, est)) for i, ep in (warm or open_)) if c[2] <= left - 8]
            if not cands:
                break
            soonest = min(w for _, _, w in cands)
            i, ep, wait = next(c for c in cands if c[2] <= soonest + self.PREFER_EARLIER_S)
            others = len(cands) > 1
            # with other models still to try, keep just under half the time for them
            share = wait + max(min(left - wait, 20.0), (left - wait) * 0.55) if others else left
            hold = self.busy_until.get(ep.label, 0) - time.monotonic()
            if hold > 0:  # a 429 told us when to come back (the rate window waits for itself)
                await asyncio.sleep(hold)
            try:
                out = await self._complete(ep, system, user, usage, min(deadline, now + share))
            except LLMError as e:
                last = self._failed(ep, e, usage)
                if isinstance(e, RateLimited) and e.wait is not None:
                    self.busy_until[ep.label] = time.monotonic() + e.wait
                else:
                    hard_failed.add(ep.label)  # not a rate limit: do not come back to it in this thread
                continue
            return self._answered(ep, usage, out)
        raise last or LLMError("no LLM endpoint could answer in time")

    def _ready_in(self, ep, tokens):
        """Seconds until this model should accept a request: its own rate window, or a 429's Retry-After."""
        return max(0.0, self.limiters[ep.label].wait_estimate(tokens), self.busy_until.get(ep.label, 0) - time.monotonic())

    def _failed(self, ep, e, usage):
        if isinstance(e, Unusable):
            self.cooldown[ep.label] = time.monotonic() + self.COOLDOWN_S
        usage.attempts.append({"model": ep.label, "status": f"failover: {str(e)[:120]}", "ms": 0})
        return e

    def _answered(self, ep, usage, out):
        usage.answered_by = ep.label
        self.stats["answered_by"][ep.label] = self.stats["answered_by"].get(ep.label, 0) + 1
        if ep is not self.endpoints[0]:
            self.stats["fallback_used"] += 1
        return out

    # After a 401/402/403 (bad key, billing), skip that model for this long before trying again.
    COOLDOWN_S = 300.0
    # Wait for an earlier model in the chain if it frees up within this many seconds of the soonest
    # one: the chain is ordered by measured accuracy, so a short wait buys a better answer.
    PREFER_EARLIER_S = 40.0
    # A 429 asking us to wait longer than this is handed back to the model choice instead of slept out.
    SHORT_429_WAIT_S = 2.0

    async def _complete(self, ep, system, user, usage: Usage, deadline: float) -> dict:
        model = ep.label
        url = ep.base_url + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if ep.api_key:
            headers["Authorization"] = "Bearer " + ep.api_key
        est_tokens = (len(system) + len(user)) // 4 + 700  # ~4 chars/token, plus the answer
        transient = rl = 0
        json_retry = False
        ev = None  # this request's entry in the rate window
        limiter = self.limiters[ep.label]
        while True:
            remaining = deadline - time.monotonic()
            if remaining < 4:
                raise LLMError("thread time budget exhausted before LLM answered")
            body = self._body(ep, system, user)
            if ev is None:  # a retry after a 5xx or timeout reuses the entry; nothing new was used
                ev = await limiter.acquire(est_tokens, deadline)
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
                u = (data.get("usage") or {}) if isinstance(data, dict) else {}
                usage.add(u)
                if u.get("total_tokens") or u.get("prompt_tokens"):
                    limiter.settle(ev, u.get("total_tokens") or (u.get("prompt_tokens") or 0) + (u.get("completion_tokens") or 0))
                ev = None  # tokens were spent: another attempt needs its own entry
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
                limiter.settle(ev, 0)  # refused, so it used nothing
                ev = None
                rl += 1
                usage.rate_limited += 1
                self.stats["rate_limited"] += 1
                wait = _retry_after(r) or min(2 ** rl, 20)
                # A longer wait goes back to complete_json, which may find a model that is free now.
                if rl > 4 or wait > self.SHORT_429_WAIT_S or time.monotonic() + wait > deadline - 6:
                    raise RateLimited(f"429 from {model}, retry in {wait:.0f}s", wait)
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
