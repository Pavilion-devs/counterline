"""Spending limits for a public live demo. Off unless LIVE_DAILY_USD is set.

Every model call is metered at its real token cost, per UTC day: one total for the
whole site and one per visitor. The limits are checked when a review, a draft or a
preview STARTS; work that has started always finishes, so nobody gets half a review.
Each running job holds a small amount and only a few can run at once, so a burst of
requests can't slip past the check before their costs are known.

Visitors are told apart by network address, kept in memory for the day only. The
optional state file holds the date and the total, nothing else.
"""
from __future__ import annotations

import ipaddress
import json
import os
from contextlib import aclosing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .fw import FwUsage

HOLD_USD = 0.005         # held per running job until its real cost is in (a review averages $0.002)
MAX_RUNNING = 8          # jobs at once, across all visitors
DEFAULT_MAX_TOKENS = 4096

SITE_LIMIT = ("This demo has used its live budget for today. It resets at midnight UTC. "
              "The recorded samples still work, or run it on your own computer with your own key.")
VISITOR_LIMIT = ("You've reached today's live limit for one visitor. It resets at midnight UTC. "
                 "The recorded samples still work, or run it on your own computer with your own key.")
BUSY = "The demo is busy right now. Wait a few seconds and try again."


class LimitReached(Exception):
    """Carries a sentence that can be shown to the visitor as it is."""


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def visitor_of(client_host: str | None, forwarded_for: list[str]) -> str:
    """The visitor's address. A proxy APPENDS the address it saw, so only the last
    entry of the last X-Forwarded-For can be trusted, and only when the request came
    from a private address (the proxy), never from the open internet."""
    host = client_host or "unknown"
    try:
        behind_proxy = ipaddress.ip_address(host).is_private
    except ValueError:
        behind_proxy = False
    if behind_proxy and forwarded_for:
        return forwarded_for[-1].split(",")[-1].strip() or host
    return host


class Budget:
    def __init__(self, daily_usd: float | None = None, visitor_usd: float | None = None,
                 state_file: str | Path | None = None):
        self.daily_usd, self.visitor_usd = daily_usd, visitor_usd
        self._state = Path(state_file) if state_file else None
        self._day, self._spent = _today(), 0.0
        self._by_visitor: dict[str, float] = {}
        self._running: dict[str, int] = {}
        if self.enabled and self._state is not None:
            try:        # a restart must not hand out a fresh budget
                saved = json.loads(self._state.read_text())
                if saved["day"] == self._day:
                    self._spent = float(saved["spent_usd"])
            except (OSError, ValueError, KeyError, TypeError):
                pass

    @classmethod
    def from_env(cls) -> "Budget":
        # a typo in a limit stops the server from starting: never run without the limit someone asked for
        def num(name: str) -> float | None:
            return float(os.environ[name]) if os.environ.get(name, "").strip() else None
        return cls(num("LIVE_DAILY_USD"), num("LIVE_VISITOR_USD"), os.environ.get("LIVE_STATE_FILE") or None)

    @property
    def enabled(self) -> bool:
        return self.daily_usd is not None or self.visitor_usd is not None

    def _roll(self) -> None:
        if self._day != _today():
            self._day, self._spent = _today(), 0.0
            self._by_visitor.clear()

    def spent(self, visitor: str | None = None) -> float:
        self._roll()
        return self._spent if visitor is None else self._by_visitor.get(visitor, 0.0)

    def check(self, visitor: str) -> None:
        """Raise LimitReached if this visitor can't start anything right now."""
        if not self.enabled:
            return
        self._roll()
        running = sum(self._running.values())
        if self.daily_usd is not None and self._spent + running * HOLD_USD >= self.daily_usd:
            raise LimitReached(SITE_LIMIT)
        if self.visitor_usd is not None and (self._by_visitor.get(visitor, 0.0)
                                             + self._running.get(visitor, 0) * HOLD_USD) >= self.visitor_usd:
            raise LimitReached(VISITOR_LIMIT)
        if running >= MAX_RUNNING:
            raise LimitReached(BUSY)

    def charge(self, visitor: str, usd: float) -> None:
        if usd <= 0:
            return
        self._roll()
        self._spent += usd
        self._by_visitor[visitor] = self._by_visitor.get(visitor, 0.0) + usd
        if self._state is not None:
            try:
                tmp = self._state.with_suffix(".tmp")
                tmp.write_text(json.dumps({"day": self._day, "spent_usd": round(self._spent, 6)}))
                tmp.replace(self._state)
            except OSError:
                pass        # the in-memory limit still holds

    @contextmanager
    def job(self, visitor: str, fw):
        """Check the limits, then yield a client whose calls are charged to this visitor."""
        if not self.enabled:
            yield fw
            return
        self.check(visitor)
        self._running[visitor] = self._running.get(visitor, 0) + 1
        try:
            yield MeteredFw(fw, self, visitor)
        finally:
            self._running[visitor] -= 1
            if not self._running[visitor]:
                del self._running[visitor]


def _worst_case(payload: dict) -> float:
    """What a call could cost if it was cut off before its usage arrived."""
    price = config.PRICES.get(payload.get("model"))
    if not price:
        return 0.0
    return (len(json.dumps(payload)) / 4 * price[0] + payload.get("max_tokens", DEFAULT_MAX_TOKENS) * price[2]) / 1e6


def _add(total: FwUsage | None, part: FwUsage) -> None:
    if total is None:
        return
    for name in ("input_tokens", "cached_input_tokens", "output_tokens", "server_s", "wall_s", "requests"):
        setattr(total, name, getattr(total, name) + getattr(part, name))
    total.errors.extend(part.errors)


class MeteredFw:
    """The shared client plus a meter. Each call gets its own usage record, because
    calls that share one run at the same time."""

    def __init__(self, fw, budget: Budget, visitor: str):
        self._fw, self._budget, self._visitor = fw, budget, visitor

    def _settle(self, payload: dict, part: FwUsage, total: FwUsage | None, cut_off: bool) -> None:
        _add(total, part)
        cost = part.cost(payload.get("model"))
        self._budget.charge(self._visitor, _worst_case(payload) if cut_off and not part.requests else cost)

    async def post(self, path, payload, headers=None, retries=4, usage=None):
        part, cut_off = FwUsage(), True
        try:
            body = await self._fw.post(path, payload, headers=headers, retries=retries, usage=part)
            cut_off = False
            return body
        except Exception:       # refused or failed; a cancelled call isn't an Exception
            cut_off = False
            raise
        finally:
            self._settle(payload, part, usage, cut_off)

    async def stream_chat(self, payload, headers=None, retries=2, usage=None, timing=None):
        part, cut_off = FwUsage(), True
        try:
            async with aclosing(self._fw.stream_chat(payload, headers=headers, retries=retries,
                                                     usage=part, timing=timing)) as items:
                async for item in items:
                    yield item
            cut_off = False
        except Exception:
            cut_off = False
            raise
        finally:
            self._settle(payload, part, usage, cut_off)


BUDGET = Budget.from_env()
