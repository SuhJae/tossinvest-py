"""L5 control plane (DESIGN §5): on-demand refresh, tunable/budget-clamped cadence,
and the glue that turns the cross-resource invalidation rules + the prioritized work
queue into one coherent control system.

The key realization (DESIGN §5.5): refresh, cadence, dynamic rate, and invalidation
are **not four features** — they are one control loop writing to / reading from two
objects that already exist in §4: the single-writer prioritized **work queue** and the
shared **RateLimiterRegistry**. This module owns the *control* vocabulary the
``StateHandle`` exposes; the *mechanism* (the pump, the driver, the dirty set) lives in
``runtime.py`` / ``core/``.

What lives here:

* :class:`RefreshTarget` — the variant set ``All | Orders | Order(id) | Holdings |
  BuyingPower | Sellable(sym) | Prices(syms) | Orderbook(sym)`` with a canonical
  :attr:`RefreshTarget.coalesce_key` so two refreshes of the same target *attach* to
  one in-flight fetch. (It also exposes the flag-shaped accessors the pump's
  ``_do_refresh`` reads: ``orders`` / ``holdings`` / ``order_id`` / ``symbols``.)
* :class:`RefreshLeg` / :class:`RefreshOutcome` — the fold-time result of a refresh.
* :class:`CadenceHint` — a per-lease freshness preference (fastest hint wins per lane).
* :class:`AppliedConfig` — the *as-applied* (budget-clamped) cadence, returned by
  ``reconfigure`` so the UI can render "updating every 200 ms (rate-limited)".
* :func:`clamp_floor` — the §5.2 safeguard: no UI setting may exceed the budget.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum

from tossinvest.model.newtype import OrderId
from tossinvest.state.core.schedule import Cadence as Cadence  # re-exported
from tossinvest.state.core.schedule import SchedulerConfig

__all__ = [
    "RefreshTarget",
    "RefreshLeg",
    "RefreshOutcome",
    "CadenceHint",
    "Lane",
    "Cadence",
    "AppliedConfig",
    "apply_clamp",
    "clamp_floor",
    "HARD_MIN",
    "MIN_AVAIL",
    "DEFAULT_HEADROOM",
]

# DESIGN §5.2: the hard floor below which no lane may poll (~50ms), and the minimum
# available budget the clamp denominator is floored to so it can never wedge at /0.
HARD_MIN = 0.05
MIN_AVAIL = 0.5
DEFAULT_HEADROOM = 0.5


# ── refresh targets (the variant set) ─────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RefreshTarget:
    """What an on-demand :meth:`StateHandle.refresh` should pull (DESIGN §5.1).

    Construct via the variant classmethods (``RefreshTarget.orders()``,
    ``RefreshTarget.order(id)``, ``RefreshTarget.prices([...])``, …). The instance is
    frozen & hashable, and :attr:`coalesce_key` gives the canonical identity two
    refreshes coalesce on: a ``refresh(Orders)`` issued while a sweep for the same
    target is in flight *attaches* to it (all callers' futures fire on the one result),
    so there is never a double-fetch.

    The flag-shaped accessors (``orders`` / ``holdings`` / ``order_id`` / ``symbols`` /
    ``buying_power`` / ``sellable`` / ``orderbook``) are what the pump's ``_do_refresh``
    reads to decide which legs to run.
    """

    orders: bool = False
    holdings: bool = False
    buying_power: bool = False
    order_id: OrderId | None = None
    sellable: str | None = None
    orderbook: str | None = None
    symbols: tuple[str, ...] = ()

    # ── variant constructors ──
    @classmethod
    def all(cls) -> RefreshTarget:
        """Everything that has projection state: an OPEN sweep + holdings."""
        return cls(orders=True, holdings=True)

    @classmethod
    def open_orders(cls) -> RefreshTarget:
        """Orders only (an OPEN sweep)."""
        return cls(orders=True)

    @classmethod
    def just_holdings(cls) -> RefreshTarget:
        """Holdings only."""
        return cls(holdings=True)

    @classmethod
    def just_buying_power(cls) -> RefreshTarget:
        """Buying power only."""
        return cls(buying_power=True)

    @classmethod
    def order(cls, order_id: OrderId | str) -> RefreshTarget:
        """A single order by id."""
        return cls(order_id=OrderId(str(order_id)))

    @classmethod
    def sellable_for(cls, symbol: str) -> RefreshTarget:
        """Sellable quantity for a symbol."""
        return cls(sellable=symbol)

    @classmethod
    def prices(cls, symbols: list[str]) -> RefreshTarget:
        """Prices for the given symbols (one batched poll)."""
        return cls(symbols=tuple(symbols))

    @classmethod
    def orderbook_for(cls, symbol: str) -> RefreshTarget:
        """The order book for a symbol."""
        return cls(orderbook=symbol)

    # ── coalescing identity ──
    @property
    def coalesce_key(self) -> tuple[object, ...]:
        """The canonical identity two refreshes coalesce on (DESIGN §5.1).

        Targets with the *same* key attach to one in-flight fetch. Symbol-batched
        targets (prices) key on the SORTED symbol tuple so ``[A, B]`` and ``[B, A]``
        coalesce.
        """
        return (
            self.orders,
            self.holdings,
            self.buying_power,
            str(self.order_id) if self.order_id is not None else None,
            self.sellable,
            self.orderbook,
            tuple(sorted(self.symbols)),
        )

    def __hash__(self) -> int:
        return hash(self.coalesce_key)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, RefreshTarget):
            return NotImplemented
        return self.coalesce_key == other.coalesce_key


# ── refresh outcome (fold-time result) ────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RefreshLeg:
    """One network leg a refresh performed (or coalesced onto)."""

    kind: str
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class RefreshOutcome:
    """The fold-time result of a :meth:`StateHandle.refresh` (DESIGN §5.1).

    Honest contract: ``seq`` is the snapshot generation the refreshed data folded
    into (NOT an HTTP-return marker). ``admitted_after`` surfaces any rate-limit
    wait the governor imposed before the call was admitted. ``coalesced`` is ``True``
    when this caller attached to an already-in-flight fetch instead of issuing its own.
    """

    seq: int
    admitted_after: float = 0.0
    coalesced: bool = False
    legs: tuple[RefreshLeg, ...] = ()


# ── cadence hints + lanes ──────────────────────────────────────────────────────


class Lane(Enum):
    """A schedulable lane whose floor/cadence can be tuned and clamped."""

    ORDERS = "ORDERS"
    HOLDINGS = "HOLDINGS"
    PRICES = "PRICES"


@dataclass(frozen=True, slots=True)
class CadenceHint:
    """A per-lease freshness preference (DESIGN §5.2).

    A foreground chart wants a fast floor; a background watchlist tolerates a slow one.
    Multiple hints on one lane combine by :meth:`fastest` — *the fastest hint wins*
    (the smallest requested floor). Hints COMPOSE into the §4.6 tiers via the clamp,
    they never bypass them.
    """

    floor: float = 0.0

    @classmethod
    def foreground(cls) -> CadenceHint:
        """A snappy floor for a view the user is actively staring at."""
        return cls(floor=HARD_MIN)

    @classmethod
    def background(cls) -> CadenceHint:
        """A relaxed floor for a watchlist nobody is staring at."""
        return cls(floor=2.0)

    @staticmethod
    def fastest(hints: list[CadenceHint]) -> float:
        """The winning floor across hints (the minimum requested floor)."""
        floors = [h.floor for h in hints if h.floor > 0.0]
        return min(floors) if floors else 0.0


# ── the as-applied (clamped) config ────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class AppliedConfig:
    """The *as-applied*, budget-clamped cadence returned by ``reconfigure`` (§5.2).

    ``requested`` is what the UI asked for; ``config`` is what was actually installed
    after the clamp. ``clamped`` lists the lanes whose floor the budget had to raise,
    so the UI can render "updating every 200 ms (rate-limited)" honestly.
    """

    config: SchedulerConfig
    requested: SchedulerConfig
    applied_floors: dict[Lane, float] = field(default_factory=dict)
    clamped: tuple[Lane, ...] = ()

    @property
    def was_clamped(self) -> bool:
        """``True`` if any lane's requested floor was raised to fit the budget."""
        return bool(self.clamped)


# ── the §5.2 safeguard: clamp a requested floor to the budget ───────────────────


def clamp_floor(
    requested_floor: float,
    *,
    items_in_group: int,
    effective_tps: float,
    other_lane_demand: float = 0.0,
    headroom: float = DEFAULT_HEADROOM,
) -> float:
    """Clamp a requested poll *floor* (seconds) up to a budget-feasible value (§5.2).

    No UI setting may exceed the limit: a lane's effective floor is computed from its
    group's dynamic ``effective_tps`` and the in-flight item count::

        min_interval = items_in_group / max(effective_tps - other_lane_demand - headroom, MIN_AVAIL)
        applied_floor = max(requested_floor, min_interval, HARD_MIN)

    so a ``requested_floor=50ms`` on ``ORDER_HISTORY=5`` with N items relaxes to a
    feasible value; the aggregate demanded rate across all lanes in the group stays
    within budget. The denominator is floored at ``MIN_AVAIL`` so a saturated budget
    can never wedge the math at division-by-zero.
    """
    items = max(items_in_group, 1)
    avail = max(effective_tps - other_lane_demand - headroom, MIN_AVAIL)
    min_interval = items / avail
    return max(requested_floor, min_interval, HARD_MIN)


def apply_clamp(
    requested: SchedulerConfig,
    *,
    effective_tps_order: float,
    open_items: int,
    order_floor_hint: float = 0.0,
) -> AppliedConfig:
    """Clamp the order lane's requested ``hot`` floor against the ORDER_HISTORY budget.

    Only the order lane spends the ``ORDER_HISTORY`` budget (sweeps + per-id drop
    fetches), so it is the lane the §5.2 safeguard protects. ``order_floor_hint`` folds
    in the fastest live :class:`CadenceHint` (smaller wins). The holdings/prices lanes
    spend their own groups' budgets and are passed through unclamped here.
    """
    requested_floor = requested.hot
    if order_floor_hint > 0.0:
        requested_floor = min(requested_floor, order_floor_hint)

    applied = clamp_floor(
        requested_floor,
        items_in_group=open_items,
        effective_tps=effective_tps_order,
    )

    clamped: tuple[Lane, ...] = ()
    new_hot = requested.hot
    # Compare against what the user actually asked for (requested.hot or the hint).
    target = requested.hot if order_floor_hint <= 0.0 else min(requested.hot, order_floor_hint)
    if applied > target + 1e-9:
        clamped = (Lane.ORDERS,)
        new_hot = applied
    else:
        new_hot = applied

    cfg = replace(requested, hot=new_hot)
    return AppliedConfig(
        config=cfg,
        requested=requested,
        applied_floors={Lane.ORDERS: new_hot},
        clamped=clamped,
    )
