"""Anti-risk-control pacing, randomized jitter, and rate-limit circuit-breaker helpers."""
from __future__ import annotations

import asyncio
import contextlib
import random
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

# HTTP statuses and agent-wechat error codes indicating auth loss, rate limiting,
# or WeChat risk-control / account restriction where batch loops must abort immediately.
RISK_OR_RATE_LIMIT_STATUSES: frozenset[int] = frozenset({401, 403, 429})
RISK_OR_RATE_LIMIT_CODES: frozenset[str] = frozenset({
    "account_banned",
    "account_restricted",
    "auth_required",
    "forbidden",
    "login_required",
    "not_authenticated",
    "rate_limited",
    "risk_control",
    "session_expired",
    "too_many_requests",
    "unauthenticated",
})

_PACE_SCALE_OVERRIDE: float | None = None


def get_pacing_scale(wx: Any = None) -> float:
    """Return effective pacing multiplier (1.0 in production; overridable in tests)."""
    if _PACE_SCALE_OVERRIDE is not None:
        return max(0.0, float(_PACE_SCALE_OVERRIDE))
    if wx is not None:
        scale = getattr(wx, "_pacing_scale", None)
        if scale is not None:
            return max(0.0, float(scale))
    return 1.0


def set_pacing_scale(scale: float | None) -> None:
    """Set or clear the process-wide pacing multiplier (primarily for unit tests)."""
    global _PACE_SCALE_OVERRIDE
    _PACE_SCALE_OVERRIDE = None if scale is None else max(0.0, float(scale))


@contextlib.contextmanager
def pacing_scale(scale: float) -> Iterator[None]:
    """Temporarily override pacing scale within a `with` block."""
    prev = _PACE_SCALE_OVERRIDE
    set_pacing_scale(scale)
    try:
        yield
    finally:
        set_pacing_scale(prev)


def jittered_delay(min_s: float, max_s: float, *, scale: float | None = None, wx: Any = None) -> float:
    """Return a randomized human-like delay in `[min_s, max_s]` scaled by the active pacing scale."""
    lo = max(0.0, float(min_s))
    hi = max(lo, float(max_s))
    mult = get_pacing_scale(wx) if scale is None else max(0.0, float(scale))
    if mult <= 0.0 or hi <= 0.0:
        return 0.0
    return random.uniform(lo, hi) * mult


async def pace_sleep(min_s: float, max_s: float, *, scale: float | None = None, wx: Any = None) -> float:
    """Sleep for a randomized duration in `[min_s, max_s]` and return the actual seconds slept."""
    delay = jittered_delay(min_s, max_s, scale=scale, wx=wx)
    if delay > 0.0:
        await asyncio.sleep(delay)
    return delay


def is_risk_or_rate_limit_error(exc: BaseException) -> bool:
    """Return True if `exc` indicates WeChat rate-limiting, auth loss, or risk restriction."""
    status = getattr(exc, "status", None)
    if isinstance(status, int) and status in RISK_OR_RATE_LIMIT_STATUSES:
        return True
    code = str(getattr(exc, "code", "") or "").strip().lower()
    if code in RISK_OR_RATE_LIMIT_CODES:
        return True
    return False


class AsyncPacer:
    """Concurrency limiter with randomized minimum inter-start spacing.

    The first operation runs immediately with zero delay; subsequent operations in a burst
    are smoothly staggered by a random interval drawn from `[min_interval, max_interval]`.
    """

    def __init__(self, min_interval: float, max_interval: float, *, concurrency: int = 1) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self.max_interval = max(self.min_interval, float(max_interval))
        self._sem = asyncio.Semaphore(max(1, int(concurrency)))
        self._lock = asyncio.Lock()
        self._next_allowed = 0.0

    def reset(self) -> None:
        self._next_allowed = 0.0

    @contextlib.asynccontextmanager
    async def slot(self, *, scale: float | None = None, wx: Any = None) -> AsyncIterator[float]:
        """Acquire a concurrency slot after enforcing the randomized inter-start interval."""
        async with self._sem:
            wait = 0.0
            async with self._lock:
                now = time.monotonic()
                gap = jittered_delay(self.min_interval, self.max_interval, scale=scale, wx=wx)
                if gap <= 0.0:
                    self._next_allowed = now
                else:
                    if now < self._next_allowed:
                        wait = self._next_allowed - now
                    self._next_allowed = max(now, self._next_allowed) + gap
            if wait > 0.0:
                await asyncio.sleep(wait)
            yield wait
