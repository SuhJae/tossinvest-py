"""A hand-rolled GCRA async limiter and a per-group registry.

The limiter is a single-cell GCRA (Generic Cell Rate Algorithm): burst is fixed at 1
so a fresh build grants at most one immediate token. When the rate is ratcheted *down*
the bucket is rebuilt with its burst token already drained, so a decrease never leaks a
fresh burst at the worst moment (the burst-on-decrease fix ported from the Rust crate).
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from tossinvest.rate.groups import RateLimitGroup, effective_tps, now_kst

if TYPE_CHECKING:
    from tossinvest.rate.dynamic import DynamicLimiter


class GcraLimiter:
    """A single-cell GCRA limiter with burst = 1.

    ``check()`` admits at most one request per ``1/tps`` seconds. A freshly built
    limiter starts with one token available; building with ``drain=True`` consumes
    that token immediately so a rate decrease grants zero requests at the moment of
    backoff.
    """

    __slots__ = ("_period", "_tat")

    def __init__(self, tps: float, *, drain: bool = False) -> None:
        # Guard against zero / negative rates; mirrors the Rust `tps.max(0.1)`.
        tps = max(tps, 0.1)
        self._period = 1.0 / tps
        now = time.monotonic()
        # Theoretical arrival time of the next conforming cell. Seeding it to `now`
        # leaves exactly one token available (burst = 1).
        self._tat = now
        if drain:
            # Consume the single burst token so a decrease never leaks it.
            self._tat = now + self._period

    @property
    def tps(self) -> float:
        return 1.0 / self._period

    def check(self) -> bool:
        """Try to acquire a permit without waiting; ``True`` if one was available."""
        now = time.monotonic()
        if now >= self._tat:
            # Conforming: advance the TAT by one cell from the later of now / tat.
            self._tat = max(self._tat, now) + self._period
            return True
        return False

    def time_until_ready(self) -> float:
        """Seconds until the next permit becomes available (0.0 if ready now)."""
        now = time.monotonic()
        return max(0.0, self._tat - now)

    async def until_ready(self) -> None:
        """Await a permit, sleeping the GCRA delay until one is available."""
        while True:
            wait = self.time_until_ready()
            if wait <= 0.0:
                if self.check():
                    return
                # Lost a race to a concurrent waiter; recompute and retry.
                continue
            await asyncio.sleep(wait)


class RateLimiterRegistry:
    """One :class:`GcraLimiter` per :class:`RateLimitGroup`, seeded at base TPS.

    All callers share the same per-group bucket. ``set_rate`` swaps a group's bucket
    atomically (single event loop); a decrease drains the fresh burst token.
    """

    def __init__(self) -> None:
        self._limiters: dict[RateLimitGroup, GcraLimiter] = {
            group: GcraLimiter(float(group.base_tps)) for group in RateLimitGroup
        }
        self._dynamic: dict[RateLimitGroup, DynamicLimiter] = {}
        self._lock = asyncio.Lock()

    def dynamic(self, group: RateLimitGroup) -> DynamicLimiter:
        """The per-group AIMD :class:`DynamicLimiter`, created lazily on first use.

        The controller's effective rate is mirrored back onto this registry's static
        GCRA bucket via :meth:`set_rate` after each response, so static proactive
        shaping and the dynamic congestion-control feedback stay coupled.
        """
        dl = self._dynamic.get(group)
        if dl is None:
            from tossinvest.rate.dynamic import DynamicLimiter

            dl = DynamicLimiter(group)
            self._dynamic[group] = dl
        return dl

    async def acquire(self, group: RateLimitGroup) -> None:
        """Await a permit for ``group`` (proactive shaping before issuing a request).

        Enforces the peak-window ceiling before awaiting so the 09:00-09:10 KST drop
        takes effect on the first admission in the window even with no prior feedback.
        """
        self._enforce_ceiling(group)
        await self._limiters[group].until_ready()

    def check(self, group: RateLimitGroup) -> bool:
        """Try to acquire a permit for ``group`` without waiting."""
        return self._limiters[group].check()

    def effective_tps(self, group: RateLimitGroup) -> float:
        """The TPS the group's bucket currently reflects."""
        return self._limiters[group].tps

    def set_rate(self, group: RateLimitGroup, tps: float) -> None:
        """Swap ``group``'s bucket to ``tps``.

        A decrease (new rate strictly below the current rate) rebuilds with the burst
        token drained so it never leaks a fresh permit; an increase keeps its token.
        """
        current = self._limiters[group]
        is_decrease = tps < current.tps
        self._limiters[group] = GcraLimiter(tps, drain=is_decrease)

    def _enforce_ceiling(self, group: RateLimitGroup) -> None:
        """Clamp a group's bucket down to the current peak-aware ceiling if it exceeds it."""
        ceiling = float(effective_tps(group, now_kst()))
        if self._limiters[group].tps > ceiling:
            # A ceiling clamp is always a decrease → drain the burst.
            self._limiters[group] = GcraLimiter(ceiling, drain=True)
