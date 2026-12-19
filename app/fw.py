"""Async Fireworks HTTP client: retries, server/wall time, cost.

Security: NEVER logs headers, the API key, or auth material.
Exceptions carry only status code + a truncated response body. httpx debug
logging must stay off (we never enable it).
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field

import httpx

from . import config


class FwError(Exception):
    """Fireworks call failed after retries. Message is sanitized: no headers, no key."""

    def __init__(self, status: int | None, detail: str):
        self.status = status
        self.detail = detail[:500]
        super().__init__(f"fireworks {status or 'network'}: {self.detail}")


class FwRetryable400(Exception):
    """HTTP 400 carrying 'packed branch span' — caller must bisect the batch."""

    def __init__(self, detail: str):
        self.detail = detail[:500]
        super().__init__(f"question-size 400: {self.detail}")


@dataclass
class FwUsage:
    """Accumulated usage + timings across however many requests one logical call took."""
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    server_s: float = 0.0
    wall_s: float = 0.0
    requests: int = 0
    errors: list = field(default_factory=list)

    def add_response(self, usage: dict, server_s: float | None, wall_s: float) -> None:
        self.requests += 1
        self.input_tokens += usage.get("input_tokens", usage.get("prompt_tokens", 0)) or 0
        cached = usage.get("cached_input_tokens") or (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        self.cached_input_tokens += cached or 0
        self.output_tokens += usage.get("output_tokens", usage.get("completion_tokens", 0)) or 0
        self.server_s += server_s or 0.0
        self.wall_s += wall_s

    def cost(self, model: str) -> float:
        p = config.PRICES.get(model)
        if not p or p[0] is None:
            return 0.0
        inp, cached, out = p
        uncached = max(0, self.input_tokens - self.cached_input_tokens)
        return (uncached * inp + self.cached_input_tokens * cached + self.output_tokens * out) / 1e6


class FwClient:
    def __init__(self, api_key: str | None = None, timeout: float = 300.0, keepalive_expiry: float = 5.0):
        """`keepalive_expiry` (M8): how long an idle connection is kept open. httpx's
        default is 5 s; the app's shared client sets it much longer so a connection
        held by the keep-warm loop is still there when a real call arrives."""
        self._key = api_key or config.fireworks_api_key()
        if not self._key:
            raise FwError(None, "no FIREWORKS_API_KEY configured (replay mode)")
        self._client = httpx.AsyncClient(
            base_url=config.API_BASE,
            headers={"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"},
            timeout=timeout,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20,
                                keepalive_expiry=keepalive_expiry),
        )

    async def warm(self) -> None:
        """M8: keep the connection open (TCP + TLS) with a request that can't bill:
        HEAD to the API root — no model, no tokens. Its own 5 s timeout so a stuck
        HEAD can't hold a connection for the client's full 300 s. Raises on network
        failure; callers treat a failed warm-up as harmless."""
        await self._client.head("/", timeout=5.0)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "FwClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def post(
        self,
        path: str,
        payload: dict,
        headers: dict | None = None,
        retries: int = 4,
        usage: FwUsage | None = None,
    ) -> dict:
        """POST JSON. Retries 429/5xx with backoff. Returns parsed body.

        Raises FwError on final failure, or FwRetryable400 on the question-size
        400 so callers can bisect. Never raises or logs anything containing
        request headers.
        """
        usage = usage if usage is not None else FwUsage()
        data = json.dumps(payload).encode()
        last_detail = ""
        for attempt in range(retries + 1):
            t0 = time.time()
            try:
                r = await self._client.post(path, content=data, headers=headers or {})
            except httpx.HTTPError as e:
                # e has no headers/key content; still keep it terse
                last_detail = type(e).__name__
                if attempt < retries:
                    await asyncio.sleep(_backoff(attempt))
                    continue
                usage.errors.append(f"network:{type(e).__name__}")
                raise FwError(None, last_detail) from None
            wall = time.time() - t0
            st = r.headers.get("fireworks-server-processing-time")
            server_s = float(st) if st else None  # header is in SECONDS
            if r.status_code == 200:
                body = r.json()
                usage.add_response(body.get("usage") or {}, server_s, wall)
                return body
            detail = r.text[:500]
            if r.status_code == 400 and "packed branch span" in detail:
                # not retryable as-is: the caller must split the batch
                usage.errors.append("400:packed-branch-span")
                raise FwRetryable400(detail) from None
            if r.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                ra = r.headers.get("Retry-After")
                await asyncio.sleep(int(ra) if ra and ra.isdigit() else _backoff(attempt))
                continue
            usage.errors.append(f"{r.status_code}")
            raise FwError(r.status_code, detail) from None
        raise FwError(None, last_detail)  # unreachable


    async def stream_chat(self, payload: dict, headers: dict | None = None, retries: int = 2,
                          usage: FwUsage | None = None, timing: dict | None = None):
        """Stream /chat/completions (SSE). Yields ("content" | "reasoning", text) deltas.

        `timing` (caller-owned dict) gets: ttft_s (first token of any kind), ttft_content_s
        (first visible content token), wall_s, finish_reason. Retries 429/5xx only before
        the first byte; once text has been sent to the user a failure is raised as-is.
        """
        usage = usage if usage is not None else FwUsage()
        timing = timing if timing is not None else {}
        data = json.dumps({**payload, "stream": True, "stream_options": {"include_usage": True}}).encode()
        for attempt in range(retries + 1):
            t0 = time.time()
            try:
                async with self._client.stream("POST", "/chat/completions", content=data,
                                               headers=headers or {}) as r:
                    if r.status_code != 200:
                        detail = (await r.aread()).decode("utf-8", "replace")[:500]
                        if r.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                            ra = r.headers.get("Retry-After")
                            wait = min(30, int(ra)) if ra and ra.isdigit() else _backoff(attempt)
                            await asyncio.sleep(wait)
                            continue
                        usage.errors.append(f"{r.status_code}")
                        raise FwError(r.status_code, detail)
                    st = r.headers.get("fireworks-server-processing-time")
                    final_usage: dict = {}
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        chunk = line[5:].strip()
                        if chunk == "[DONE]":
                            break
                        try:
                            ev = json.loads(chunk)
                        except ValueError:
                            continue
                        if ev.get("error"):
                            # an error frame inside an HTTP 200 stream (review M5b #10)
                            usage.errors.append("stream_error")
                            raise FwError(None, str(ev["error"])[:300])
                        if ev.get("usage"):
                            final_usage = ev["usage"]
                        for ch in ev.get("choices") or []:
                            delta = ch.get("delta") or {}
                            if ch.get("finish_reason"):
                                timing["finish_reason"] = ch["finish_reason"]
                            for kind, key in (("reasoning", "reasoning_content"), ("content", "content")):
                                text = delta.get(key)
                                if text:
                                    now = time.time() - t0
                                    timing.setdefault("ttft_s", round(now, 3))
                                    if kind == "content":
                                        timing.setdefault("ttft_content_s", round(now, 3))
                                    yield kind, text
                    timing["wall_s"] = round(time.time() - t0, 3)
                    usage.add_response(final_usage, float(st) if st else None, time.time() - t0)
                    return
            except httpx.HTTPError as e:
                if attempt < retries and "ttft_s" not in timing:
                    await asyncio.sleep(_backoff(attempt))
                    continue
                usage.errors.append(f"network:{type(e).__name__}")
                raise FwError(None, type(e).__name__) from None


def _backoff(attempt: int) -> float:
    return 2.0 * (attempt + 1)
