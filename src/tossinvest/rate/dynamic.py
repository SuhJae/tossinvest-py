"""Dynamic, congestion-aware rate limiting per group (AIMD).

The documented TPS is a *ceiling*, not gospel: under heavy load the server may throttle
harder than the docs say. A per-group AIMD controller ratchets the effective rate *down*
on observed throttling (429 / timeouts / 5xx) and recovers it *up to — never beyond —*
the documented (peak-aware) baseline. Server ``X-RateLimit-*`` headers, when present, are
authoritative and set the rate directly; ``Retry-After`` parks the group until a deadline.

The control law (:func:`apply_feedback`) is a pure function of
``(state, feedback, ceiling, now)`` so it is exhaustively unit-testable without a clock
or network. Instants/durations are :func:`time.monotonic` floats (seconds).
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import time as wall_time

from tossinvest.rate.groups import RateLimitGroup, effective_tps, now_kst
from tossinvest.rate.limiter import GcraLimiter

_EPS = 1e-9


@dataclass(frozen=True)
class RateLimitHeaders:
    """Parsed ``X-RateLimit-*`` response headers (all optional)."""

    limit: int | None = None
    remaining: int | None = None
    reset: int | None = None

    @classmethod
    def parse(cls, headers: Mapping[str, str]) -> RateLimitHeaders:
        """Parse from a case-insensitive HTTP header mapping (e.g. ``httpx`` headers)."""

        def get_int(name: str) -> int | None:
            raw = headers.get(name)
            if raw is None:
                return None
            try:
                return int(str(raw).strip())
            except (TypeError, ValueError):
                return None

        return cls(
            limit=get_int("X-RateLimit-Limit"),
            remaining=get_int("X-RateLimit-Remaining"),
            reset=get_int("X-RateLimit-Reset"),
        )


def parse_retry_after(headers: Mapping[str, str]) -> float | None:
    """Parse a ``Retry-After`` header into seconds (delta-seconds form only)."""
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        secs = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return secs if secs >= 0.0 else None


# Feedback variants: a tagged union of request outcomes fed to the controller.


@dataclass(frozen=True)
class Success:
    """A successful (2xx) response."""

    headers: RateLimitHeaders = field(default_factory=RateLimitHeaders)


@dataclass(frozen=True)
class RateLimited:
    """A 429. ``retry_after`` (seconds) parks the group; the rate is also decreased."""

    retry_after: float | None = None
    headers: RateLimitHeaders = field(default_factory=RateLimitHeaders)


@dataclass(frozen=True)
class ServerError:
    """A 5xx server error (soft congestion signal)."""


@dataclass(frozen=True)
class Timeout:
    """A timeout (soft congestion signal)."""


Feedback = Success | RateLimited | ServerError | Timeout


@dataclass(frozen=True)
class AimdConfig:
    """AIMD tuning constants."""

    decrease_factor: float = 0.6
    soft_decrease_factor: float = 0.8
    increase_step: float = 0.5
    floor_tps: float = 1.0
    decrease_cooldown: float = 0.750
    increase_cooldown: float = 2.0
    rebuild_threshold: float = 0.01


@dataclass
class ControllerState:
    """Mutable controller state for one group."""

    effective_tps: float
    parked_until: float | None = None
    built_tps: float = 0.0
    last_hard_decrease: float | None = None
    last_soft_decrease: float | None = None
    last_increase: float | None = None

    def __post_init__(self) -> None:
        if not self.built_tps:
            self.built_tps = self.effective_tps


def _cooled_down(last: float | None, now: float, cooldown: float) -> bool:
    if last is None:
        return True
    return now - last >= cooldown


def _clamp(v: float, lo: float, hi: float) -> float:
    return min(max(v, lo), max(hi, lo))


def apply_feedback(
    state: ControllerState,
    feedback: Feedback,
    ceiling: float,
    now: float,
    cfg: AimdConfig,
) -> float | None:
    """The pure AIMD control law.

    Mutates ``state`` for ``feedback`` given the current ``ceiling`` (the peak-aware
    documented baseline) and ``now`` (monotonic seconds), and **always** updates
    ``state.effective_tps`` to the clamped result. Returns the new TPS if the effective
    rate changed, else ``None``.

    Invariants: the result is always within ``[cfg.floor_tps, ceiling]``; ``Retry-After``
    always updates ``parked_until``; hard (429) and soft (timeout/5xx) decreases have
    independent cooldowns; an authoritative ``X-RateLimit-Limit`` is adopted *instead of*
    (not in addition to) the AIMD decrease; and a peak-window ceiling drop applies on any
    feedback, including success.
    """
    floor = cfg.floor_tps
    before = state.effective_tps
    target = before

    if isinstance(feedback, Success):
        if feedback.headers.limit is not None:
            target = float(feedback.headers.limit)
        elif _cooled_down(state.last_increase, now, cfg.increase_cooldown):
            target = before + cfg.increase_step
            state.last_increase = now
    elif isinstance(feedback, RateLimited):
        if feedback.retry_after is not None:
            state.parked_until = now + feedback.retry_after
        if feedback.headers.limit is not None:
            # Authoritative server capacity: adopt directly, do NOT also AIMD-decrease.
            target = min(float(feedback.headers.limit), before)
        elif _cooled_down(state.last_hard_decrease, now, cfg.decrease_cooldown):
            target = before * cfg.decrease_factor
            state.last_hard_decrease = now
    else:
        # ServerError | Timeout — soft congestion signal.
        if _cooled_down(state.last_soft_decrease, now, cfg.decrease_cooldown):
            target = before * cfg.soft_decrease_factor
            state.last_soft_decrease = now

    new = _clamp(target, floor, ceiling)
    state.effective_tps = new
    if abs(new - before) > _EPS:
        return new
    return None


class DynamicLimiter:
    """A per-group limiter whose GCRA quota is swapped at runtime by the AIMD controller."""

    def __init__(self, group: RateLimitGroup, cfg: AimdConfig | None = None) -> None:
        self.group = group
        self.cfg = cfg or AimdConfig()
        tps = float(group.base_tps)
        self._limiter = GcraLimiter(tps)
        self._state = ControllerState(effective_tps=tps)

    # --- proactive shaping -------------------------------------------------

    async def until_ready(self) -> None:
        """Await a permit. Enforces the peak-window ceiling before awaiting."""
        self._enforce_ceiling(now_kst())
        await self._limiter.until_ready()

    def check(self) -> bool:
        """Try to acquire a permit without waiting."""
        return self._limiter.check()

    # --- introspection -----------------------------------------------------

    def effective_tps(self) -> float:
        """The current effective rate."""
        return self._state.effective_tps

    def parked_until(self) -> float | None:
        """The park deadline (monotonic seconds), if currently parked."""
        until = self._state.parked_until
        if until is not None and until > time.monotonic():
            return until
        return None

    # --- feedback ----------------------------------------------------------

    def record(self, feedback: Feedback, now: float, now_kst_time: wall_time) -> None:
        """Feed an outcome to the controller, rebuilding the bucket on significant drift."""
        ceiling = float(effective_tps(self.group, now_kst_time))
        apply_feedback(self._state, feedback, ceiling, now, self.cfg)
        eff = self._state.effective_tps
        old_built = self._state.built_tps
        if abs(eff - old_built) > max(old_built, 1.0) * self.cfg.rebuild_threshold:
            self._state.built_tps = eff
            is_decrease = eff < old_built
            self._install(eff, is_decrease)

    # --- internals ---------------------------------------------------------

    def _enforce_ceiling(self, now_kst_time: wall_time) -> None:
        ceiling = float(effective_tps(self.group, now_kst_time))
        if self._state.effective_tps > ceiling:
            self._state.effective_tps = ceiling
            self._state.built_tps = ceiling
            self._install(ceiling, True)  # a ceiling clamp is always a decrease

    def _install(self, tps: float, is_decrease: bool) -> None:
        self._limiter = GcraLimiter(tps, drain=is_decrease)
