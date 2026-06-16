"""Adaptive polling cadence (DESIGN §4.6) — pure, Clock-driven.

The scheduler decides *how often* the order lane may want to poll, never *how
many tokens* it gets (that's the rate layer's job). It is a pure function of the
tracked-order set plus a few configurable intervals, with an AIMD-flavoured
interval (decay toward the ceiling on quiet sweeps, snap to the floor on
activity) and a jitter seam to decorrelate processes.

Determinism: the monotonic clock is an injected ``Clock`` callable
(``() -> float``) and jitter comes from an injected ``rng`` callable
(``() -> float`` in ``[0, 1)``), so tests drive both.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

from tossinvest.state.core.view import (
    Closing,
    ProjectedState,
    SubmittingPending,
    Working,
)

__all__ = [
    "Cadence",
    "SchedulerConfig",
    "Clock",
    "Rng",
    "tier_for",
    "Scheduler",
]

Clock = Callable[[], float]
"""A monotonic clock, in seconds (e.g. ``time.monotonic``)."""

Rng = Callable[[], float]
"""A uniform random source in ``[0, 1)`` (e.g. ``random.random``)."""


class Cadence(Enum):
    """The polling tier the order lane is in."""

    HOT = "HOT"
    WORKING = "WORKING"
    IDLE = "IDLE"
    STOPPED = "STOPPED"


@dataclass(frozen=True, slots=True)
class SchedulerConfig:
    """Per-lane intervals (seconds). Defaults match DESIGN §4.6.

    * ``hot`` — an op is in flight or a ``PARTIAL_FILLED`` exists (~300-500ms).
    * ``working`` — at least one OPEN order, none mid-op (~1-2s).
    * ``idle`` — no tracked orders but subscribers exist (order lane near-suspended).
    * ``jitter_ratio`` — fraction of the interval to randomly add (decorrelation).
    * ``aimd_increase`` / ``aimd_decrease`` — additive/multiplicative steps used by
      the AIMD interval seam (interval *grows* additively toward ``idle`` on quiet
      ticks, *snaps* multiplicatively toward the tier floor on activity).
    """

    hot: float = 0.4
    working: float = 1.0
    idle: float = 5.0
    jitter_ratio: float = 0.1
    aimd_increase: float = 0.25
    aimd_decrease: float = 0.5

    def base_for(self, tier: Cadence) -> float:
        """The base (pre-jitter) interval for a tier in seconds."""
        if tier == Cadence.HOT:
            return self.hot
        if tier == Cadence.WORKING:
            return self.working
        return self.idle  # IDLE / STOPPED both park at the slow base


def tier_for(state: ProjectedState) -> Cadence:
    """Classify the current cadence tier from the tracked-order set.

    ``Hot`` when any order is optimistic/unconfirmed or mid-op (``Closing``) or
    partially filled; ``Working`` when any order is working; else ``Idle``.
    ``Stopped`` once the reconciler has stopped.
    """
    if state.stopped:
        return Cadence.STOPPED
    hot = False
    working = False
    for v in state.orders.values():
        lc = v.lifecycle
        if v.optimistic or isinstance(lc, (SubmittingPending, Closing)):
            return Cadence.HOT
        if isinstance(lc, Working):
            working = True
            # A partial fill is still Working but should poll Hot.
            if v.has_fills():
                hot = True
    if hot:
        return Cadence.HOT
    if working:
        return Cadence.WORKING
    return Cadence.IDLE


@dataclass(slots=True)
class Scheduler:
    """Stateful (but pure-step) cadence planner.

    Holds the current AIMD interval and the next deadline. Everything is driven
    by the injected ``clock`` / ``rng``; no time is read from the environment.
    """

    config: SchedulerConfig = field(default_factory=SchedulerConfig)
    clock: Clock = field(default=lambda: 0.0)
    rng: Rng = field(default=lambda: 0.0)
    _interval: float = 0.0
    _deadline: float = 0.0
    _tier: Cadence = Cadence.IDLE
    _armed: bool = False

    def _jitter(self, interval: float) -> float:
        return interval * (1.0 + self.config.jitter_ratio * self.rng())

    def plan(self, state: ProjectedState, min_interval: float = 0.0) -> float:
        """Recompute the next deadline from the current state.

        AIMD: on a tier *speed-up* (e.g. into Hot), snap the interval down toward
        the new tier base (multiplicative decrease); on the same/slower tier, let
        the interval drift additively up toward the tier base. The result is
        clamped to ``[tier_base, idle]`` and floored at ``min_interval`` (the rate
        safeguard — never sweep faster than the budget allows). Returns the
        absolute monotonic deadline.
        """
        tier = tier_for(state)
        base = self.config.base_for(tier)

        if tier == Cadence.STOPPED:
            self._tier = tier
            self._armed = False
            self._deadline = self.clock()
            return self._deadline

        speeding_up = base < self._interval or not self._armed
        if speeding_up:
            # multiplicative decrease toward the (faster) tier base
            target = max(base, self._interval * self.config.aimd_decrease)
            self._interval = max(base, target) if self._interval else base
            self._interval = base if not self._armed else max(base, target)
        else:
            # additive increase, capped at the idle ceiling
            self._interval = min(self.config.idle, self._interval + self.config.aimd_increase)
        self._interval = max(self._interval, base)
        self._interval = max(self._interval, min_interval)

        self._tier = tier
        self._armed = True
        self._deadline = self.clock() + self._jitter(self._interval)
        return self._deadline

    @property
    def interval(self) -> float:
        """The current (pre-jitter) interval in seconds."""
        return self._interval

    @property
    def deadline(self) -> float:
        """The current absolute monotonic deadline."""
        return self._deadline

    @property
    def tier(self) -> Cadence:
        """The current tier."""
        return self._tier

    def is_due(self, now: float) -> bool:
        """``True`` if ``now`` has reached the current deadline."""
        return self._armed and now >= self._deadline
