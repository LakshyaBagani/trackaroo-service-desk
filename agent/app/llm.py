"""Provider-agnostic chat client (OpenAI-compatible) with rate-limit handling.

- A sliding-window limiter keeps us under the provider's requests/min and tokens/min,
  so we usually wait a little instead of getting a 429.
- On 429 we honour Retry-After, back off, and switch to LLM_FALLBACK_MODEL if the
  primary model stays limited. If the wait would blow the thread's time budget we
  give up and the pipeline falls back to rules.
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


class Usage:
    """Per-thread accounting that ends up in the ticket's `usage` field."""

    def __init__(self):
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.rate_limited = 0
        self.attempts = []  # for the cockpit trace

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

    async def acquire(self, tokens: int, deadline: float):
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
        self.limiter = SlidingLimiter(s.rpm, s.tpm)
        self.sem = asyncio.Semaphore(max(1, s.max_concurrency))
        self.dropped = set()
        self.stats = {"calls": 0, "rate_limited": 0, "errors": 0, "fallback_used": 0}

    def _body(self, model, system, user):
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_object"},
            "temperature": 0,
        }
        if self.s.reasoning_effort:
            body["reasoning_effort"] = self.s.reasoning_effort
        for p in self.dropped:
            body.pop(p, None)
        return body

    async def complete_json(self, system: str, user: str, usage: Usage, deadline: float) -> dict:
        models = [self.s.model] + ([self.s.fallback_model] if self.s.fallback_model else [])
        last = None
        for i, model in enumerate(models):
            try:
                out = await self._complete(model, system, user, usage, deadline)
                if i:
                    self.stats["fallback_used"] += 1
                return out
            except RateLimited as e:
                last = e
                continue
        raise last or LLMError("no model")

    async def _complete(self, model, system, user, usage: Usage, deadline: float) -> dict:
        url = self.s.base_url + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.s.api_key:
            headers["Authorization"] = "Bearer " + self.s.api_key
        est_tokens = (len(system) + len(user)) // 3 + 800
        transient = rl = 0
        json_retry = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining < 4:
                raise LLMError("thread time budget exhausted before LLM answered")
            body = self._body(model, system, user)
            await self.limiter.acquire(est_tokens, deadline)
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
                         if p in body and p in msg and p not in self.dropped]
                if newly:
                    self.dropped.update(newly)
                    continue
                self.stats["errors"] += 1
                raise LLMError(f"HTTP 400: {msg[:300]}")

            if r.status_code == 429:
                rl += 1
                usage.rate_limited += 1
                self.stats["rate_limited"] += 1
                wait = _retry_after(r) or min(2 ** rl, 20)
                if rl > 4 or time.monotonic() + wait > deadline - 6:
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
            raise LLMError(f"HTTP {r.status_code}: {r.text[:300]}")
