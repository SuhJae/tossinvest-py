"""The sync step-function that ties reconcile + project + schedule + invalidate.

``StateDriver`` is the runtime-agnostic engine the asyncio pump drives. It holds:

* the current immutable :class:`ProjectedState` (single writer — the pump),
* the :class:`Scheduler` (cadence/deadlines),
* the lease/demand counts (price symbols + holdings),
* the :class:`DirtySet` (cross-resource invalidation pressure).

Two methods form the step loop:

* :meth:`poll` ``(now) -> Due`` — what work to do and when the next deadline is.
* :meth:`ingest` ``(work_result) -> list[DomainEvent]`` — fold a completed work
  item's payload back in via ``reconcile`` (the SAME funnel for sweeps, seeds,
  refreshes, and op results), returning the events applied.

No asyncio, no httpx: the pump performs the actual I/O and feeds results back.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

from tossinvest.model.account import (
    BuyingPowerResponse,
    HoldingsOverview,
    SellableQuantityResponse,
)
from tossinvest.model.market_data import Orderbook, PriceResponse
from tossinvest.model.newtype import OrderId
from tossinvest.model.order import Order
from tossinvest.state.core import reconcile as rc
from tossinvest.state.core.event import DomainEvent, OptimisticIntent
from tossinvest.state.core.invalidate import (
    BuyingPower,
    DirtySet,
    Holdings,
    InvalidationRules,
    Prices,
    Resource,
    Sellable,
)
from tossinvest.state.core.schedule import Cadence, Scheduler, SchedulerConfig
from tossinvest.state.core.view import LocalId, ProjectedState

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "Priority",
    "WorkKind",
    "WorkItem",
    "Due",
    "WorkResult",
    "SweepResult",
    "DropsResult",
    "ObservedResult",
    "HoldingsResult",
    "BuyingPowerResult",
    "SellableResult",
    "PriceResult",
    "OrderbookResult",
    "SubmitResult",
    "OpResult",
    "StateDriver",
]


class Priority(Enum):
    """Drain order within a group's budget (DESIGN §5.5). Lower drains first."""

    USER_REFRESH = 0
    OP_RESOLUTION = 1
    DIRTY_INVALIDATION = 2
    OPEN_SWEEP = 3
    MARKET_DATA = 4


class WorkKind(Enum):
    """The kind of network work the pump should perform."""

    OPEN_SWEEP = "OPEN_SWEEP"
    GET_ORDER = "GET_ORDER"
    HOLDINGS = "HOLDINGS"
    BUYING_POWER = "BUYING_POWER"
    SELLABLE = "SELLABLE"
    PRICES = "PRICES"
    ORDERBOOK = "ORDERBOOK"


@dataclass(frozen=True, slots=True)
class WorkItem:
    """A unit of network work for the pump to perform (1:1 with an api call)."""

    kind: WorkKind
    priority: Priority
    order_id: OrderId | None = None
    symbols: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Due:
    """What :meth:`StateDriver.poll` returns: work to do now + the next deadline."""

    work_items: list[WorkItem]
    deadline: float


# ── work results fed back into ingest() ───────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SweepResult:
    """The result of an OPEN sweep: the full open page."""

    open_orders: list[Order]


@dataclass(frozen=True, slots=True)
class DropsResult:
    """Terminal-fetch results for ids that dropped out of the sweep."""

    orders: list[Order]


@dataclass(frozen=True, slots=True)
class ObservedResult:
    """A single observed order (a ``get_order`` / op poll)."""

    order: Order


@dataclass(frozen=True, slots=True)
class HoldingsResult:
    """A fresh holdings overview."""

    holdings: HoldingsOverview


@dataclass(frozen=True, slots=True)
class BuyingPowerResult:
    """A fresh cash buying-power figure."""

    buying_power: BuyingPowerResponse


@dataclass(frozen=True, slots=True)
class SellableResult:
    """A fresh sellable quantity for a symbol."""

    symbol: str
    sellable: SellableQuantityResponse


@dataclass(frozen=True, slots=True)
class PriceResult:
    """Fresh prices for one or more symbols."""

    prices: list[PriceResponse]


@dataclass(frozen=True, slots=True)
class OrderbookResult:
    """A fresh order book."""

    symbol: str
    orderbook: Orderbook


@dataclass(frozen=True, slots=True)
class SubmitResult:
    """The result of an optimistic create's network call."""

    local_id: LocalId
    server_id: OrderId | None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class OpResult:
    """The result of a cancel/modify poll — just an observed original order."""

    order: Order


WorkResult = (
    SweepResult
    | DropsResult
    | ObservedResult
    | HoldingsResult
    | BuyingPowerResult
    | SellableResult
    | PriceResult
    | OrderbookResult
    | SubmitResult
    | OpResult
)


@dataclass(slots=True)
class StateDriver:
    """The sync step-function engine. The pump is its sole writer."""

    config: SchedulerConfig = field(default_factory=SchedulerConfig)
    clock: Callable[[], float] = field(default=lambda: 0.0)
    rng: Callable[[], float] = field(default=lambda: 0.0)
    rules: InvalidationRules | None = None
    state: ProjectedState = field(default_factory=ProjectedState)
    scheduler: Scheduler = field(init=False)
    dirty: DirtySet = field(init=False)
    # demand / lease counts (a count, so N coalesce to one batched poll)
    _price_demand: dict[str, int] = field(default_factory=dict)
    _holdings_demand: int = 0
    _buying_power_demand: int = 0
    _sellable_demand: dict[str, int] = field(default_factory=dict)
    _orders_demand: int = 0
    _min_interval: float = 0.0
    # resources with an outstanding dirty-refetch (so a re-mark mid-fetch coalesces
    # onto the in-flight call instead of spawning a second one — DESIGN §5.4).
    _inflight_dirty: set[Resource] = field(default_factory=set)
    # drop-from-sweep follow-up ids computed ON the pump during the last sweep ingest
    # (F7). The pump reads these via :meth:`take_sweep_drops` immediately after
    # ``ingest`` so the per-id terminal-capture fetches are dispatched by the pump and
    # the drop classification is never computed off the single-writer task.
    _pending_sweep_drops: set[OrderId] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.scheduler = Scheduler(config=self.config, clock=self.clock, rng=self.rng)
        self.dirty = DirtySet(rules=self.rules)

    # ── leases / demand ───────────────────────────────────────────────────

    def lease_prices(self, symbols: list[str]) -> None:
        for s in symbols:
            self._price_demand[s] = self._price_demand.get(s, 0) + 1

    def release_prices(self, symbols: list[str]) -> None:
        for s in symbols:
            c = self._price_demand.get(s, 0) - 1
            if c <= 0:
                self._price_demand.pop(s, None)
            else:
                self._price_demand[s] = c

    def lease_holdings(self) -> None:
        self._holdings_demand += 1
        # Seed an initial fetch so the lease holder sees holdings promptly.
        self.dirty.mark_resource(Holdings())

    def release_holdings(self) -> None:
        self._holdings_demand = max(0, self._holdings_demand - 1)

    def lease_orders(self) -> None:
        self._orders_demand += 1

    def release_orders(self) -> None:
        self._orders_demand = max(0, self._orders_demand - 1)

    def lease_buying_power(self) -> None:
        self._buying_power_demand += 1
        self.dirty.mark_resource(BuyingPower())

    def release_buying_power(self) -> None:
        self._buying_power_demand = max(0, self._buying_power_demand - 1)

    def lease_sellable(self, symbol: str) -> None:
        self._sellable_demand[symbol] = self._sellable_demand.get(symbol, 0) + 1
        # Seed an initial fetch so the lease holder sees the quantity promptly.
        self.dirty.mark_resource(Sellable(symbol=symbol))

    def release_sellable(self, symbol: str) -> None:
        c = self._sellable_demand.get(symbol, 0) - 1
        if c <= 0:
            self._sellable_demand.pop(symbol, None)
        else:
            self._sellable_demand[symbol] = c

    def _leased(self) -> set[Resource]:
        """The set of resources currently under a live lease (for demand-gating)."""
        out: set[Resource] = set()
        if self._holdings_demand > 0:
            out.add(Holdings())
        if self._buying_power_demand > 0:
            out.add(BuyingPower())
        for sym in self._sellable_demand:
            out.add(Sellable(symbol=sym))
        for sym in self._price_demand:
            out.add(Prices(symbol=sym))
        return out

    def set_min_interval(self, min_interval: float) -> None:
        """Set the rate-budget floor the scheduler must respect."""
        self._min_interval = max(0.0, min_interval)

    def clear_inflight_dirty(self, resources: set[Resource], *, remark: bool) -> None:
        """Release a dirty-refetch's inflight reservation on terminal completion.

        ``poll`` moves a drained dirty resource OUT of the :class:`DirtySet` and INTO
        ``_inflight_dirty`` so a mid-fetch re-mark coalesces onto the one call. The
        ONLY places that clear ``_inflight_dirty`` on SUCCESS are :meth:`ingest`'s
        holdings/buying-power/sellable arms — so a transient fetch FAILURE (which
        queues no result) would otherwise wedge the resource in ``_inflight_dirty``
        forever, subtracting it out of every future ``leased_available`` and never
        re-fetching it (DESIGN §5.4 deadlock). The pump calls this from the failure
        path to re-arm the resource. With ``remark`` the resource is also re-marked
        dirty for an immediate retry on the next eligible poll; otherwise a still-live
        lease simply re-drains it when it next goes stale.
        """
        self._inflight_dirty -= resources
        if remark:
            for r in resources:
                self.dirty.mark_resource(r)

    # ── poll: what to do now ──────────────────────────────────────────────

    def _order_lane_demand(self) -> bool:
        """``True`` when the order lane has demand and must keep sweeping (F6).

        Order-lane DEMAND (DESIGN §4.6 Idle/Stopped) is either:

        * ``_orders_demand > 0`` — a ``watch_orders`` lease is held (the explicit
          request to discover externally-created orders), OR
        * at least one tracked, non-terminal, confirmed order exists
          (``state.open_server_ids()`` non-empty) — our own created/seeded working
          orders that we MUST follow to a terminal state for eventual-correctness.

        When neither holds the order lane PARKS: no OPEN sweep is emitted, so an idle
        handle (no orders, no lease) does zero order-lane network. Subscribers ALONE
        do NOT force the sweep — a `watch_orders` lease expresses that demand.
        """
        return self._orders_demand > 0 or bool(self.state.open_server_ids())

    def poll(self, now: float) -> Due:
        """Return the work due at ``now`` plus the next deadline.

        Always (re)plans the cadence. Work is emitted highest-priority-first:
        dirty invalidation (demand-gated) -> the periodic OPEN sweep when its
        deadline has elapsed AND the order lane has demand (F6) -> market data
        (prices) for leased symbols.
        """
        # Was the *previously-planned* deadline reached? (Check before re-planning,
        # so the first armed deadline can actually fire.)
        due_now = self.scheduler.is_due(now)
        deadline = self.scheduler.plan(self.state, self._min_interval)
        work: list[WorkItem] = []

        # Tier 2: dirty invalidation, demand-gated + coalesced. A resource with an
        # outstanding refetch is held back (its mark stays dirty) until the in-flight
        # call folds, so a 10-fill burst mid-fetch coalesces onto the ONE call.
        leased_available = self._leased() - self._inflight_dirty
        redeem = self.dirty.drain(leased_available)
        self._inflight_dirty |= redeem
        for r in redeem:
            if isinstance(r, Holdings):
                work.append(WorkItem(WorkKind.HOLDINGS, Priority.DIRTY_INVALIDATION))
            elif isinstance(r, BuyingPower):
                work.append(WorkItem(WorkKind.BUYING_POWER, Priority.DIRTY_INVALIDATION))
            elif isinstance(r, Sellable):
                work.append(
                    WorkItem(
                        WorkKind.SELLABLE,
                        Priority.DIRTY_INVALIDATION,
                        symbols=(r.symbol,),
                    )
                )

        if due_now and self.scheduler.tier != Cadence.STOPPED:
            # Tier 3: the periodic OPEN sweep (the eventually-correct backstop), but
            # ONLY when the order lane has demand (F6). With no lease and no tracked
            # working order the order lane parks — no sweep — so an idle handle truly
            # sleeps. Market data (Tier 4) stays gated solely on price leases.
            if self._order_lane_demand():
                work.append(WorkItem(WorkKind.OPEN_SWEEP, Priority.OPEN_SWEEP))
            # Tier 4: market data for leased symbols (batched into one poll).
            if self._price_demand:
                work.append(
                    WorkItem(
                        WorkKind.PRICES,
                        Priority.MARKET_DATA,
                        symbols=tuple(sorted(self._price_demand)),
                    )
                )

        work.sort(key=lambda w: w.priority.value)
        return Due(work_items=work, deadline=deadline)

    def open_server_ids(self) -> set[OrderId]:
        """The currently-open server ids (used for the §5.2 reconfigure clamp)."""
        return self.state.open_server_ids()

    def compute_drops(self, open_orders: list[Order]) -> set[OrderId]:
        """The ids that dropped out of this sweep page (pure helper).

        The pump no longer calls this off-task — the drop diff is computed inside
        :meth:`ingest` on the single-writer pump and surfaced via
        :meth:`take_sweep_drops` (F7). Retained as a pure read helper for replay tests.

        CONTRACT-NOTE (N2): off-pump / live use is FORBIDDEN — wiring this back into a
        non-pump call regresses F7 (it would diff against state another task may be
        mutating). The live drop path is ingest -> _pending_sweep_drops ->
        take_sweep_drops only.
        """
        return rc.compute_drops(self.state, open_orders)

    def take_sweep_drops(self) -> set[OrderId]:
        """Take + clear the drop ids the last sweep ingest computed ON the pump (F7).

        The OPEN-sweep I/O now only FETCHES the open page; the driver computes the
        drop diff against its OWN authoritative post-ingest state inside :meth:`ingest`
        (single-writer discipline — no shared-state read happens off the pump). The
        pump calls this immediately after ``ingest`` to learn which dropped ids need a
        per-id terminal-capture ``get_order``. Drop-from-sweep stays the SOLE
        terminal-fetch trigger; terminal remains a monotone latch.
        """
        drops = self._pending_sweep_drops
        self._pending_sweep_drops = set()
        return drops

    # ── ingest: fold a work result back in ────────────────────────────────

    def ingest(self, result: WorkResult) -> list[DomainEvent]:  # noqa: C901
        """Reconcile a completed work item into events and fold them in.

        Returns the events that were applied (the same the pump publishes to
        subscribers). Marks cross-resource invalidation as a side effect.

        For an OPEN :class:`SweepResult` the drop diff is computed HERE — on the pump,
        against the authoritative post-ingest state (F7) — and stashed for the pump to
        dispatch as per-id terminal fetches via :meth:`take_sweep_drops`.
        """
        events: list[DomainEvent]
        if isinstance(result, SweepResult):
            events = rc.reconcile_sweep(self.state, result.open_orders)
            applied = self.apply_events(events)
            # Drop diff against our OWN authoritative state AFTER the sweep folded in
            # (the sweep observes present orders but never evicts absent ones, so a
            # dropped id is still in open_server_ids() until its terminal fetch lands).
            # Computing it here on the pump means two interleaved sweeps can never
            # misclassify against stale off-pump state.
            # N1: ASSIGN (not |=). One ingest folds exactly one sweep page, so the drops
            # of THIS page fully describe the pending set; union-accumulate bought
            # nothing and risked leaking a prior page's drops into the next
            # take_sweep_drops() if a caller ever skipped the take between ingests.
            self._pending_sweep_drops = rc.compute_drops(self.state, result.open_orders)
            return applied
        if isinstance(result, DropsResult):
            events = rc.reconcile_drops(self.state, result.orders)
        elif isinstance(result, (ObservedResult, OpResult)):
            events = rc.reconcile_observed(self.state, result.order)
        elif isinstance(result, HoldingsResult):
            self._inflight_dirty.discard(Holdings())
            events = rc.reconcile_holdings(result.holdings)
        elif isinstance(result, BuyingPowerResult):
            self._inflight_dirty.discard(BuyingPower())
            events = rc.reconcile_buying_power(result.buying_power)
        elif isinstance(result, SellableResult):
            self._inflight_dirty.discard(Sellable(symbol=result.symbol))
            events = rc.reconcile_sellable(result.symbol, result.sellable)
        elif isinstance(result, PriceResult):
            events = []
            for p in result.prices:
                events.extend(rc.reconcile_price(p))
        elif isinstance(result, OrderbookResult):
            events = rc.reconcile_orderbook(result.symbol, result.orderbook)
        elif isinstance(result, SubmitResult):
            events = rc.reconcile_submit_result(
                result.local_id, result.server_id, result.error
            )
        else:  # pragma: no cover - exhaustive
            events = []

        return self.apply_events(events)

    def submit(self, local_id: LocalId, intent: OptimisticIntent) -> list[DomainEvent]:
        """Place an optimistic provisional row (user create command)."""
        return self.apply_events(rc.reconcile_submit(local_id, intent))

    def cancel(self, server_id: OrderId) -> list[DomainEvent]:
        """Record an in-flight cancel (user cancel command)."""
        return self.apply_events(rc.reconcile_cancel(server_id))

    def modify(self, server_id: OrderId) -> list[DomainEvent]:
        """Record an in-flight modify (user modify command)."""
        return self.apply_events(rc.reconcile_modify(server_id))

    def stop(self) -> list[DomainEvent]:
        """Stop the reconciler (final snapshot)."""
        from tossinvest.state.core.event import Stopped

        return self.apply_events([Stopped()])

    def apply_events(self, events: list[DomainEvent]) -> list[DomainEvent]:
        """Fold a list of events into the state, marking invalidation; the dirty
        side effect uses the events as causes.

        Returns the events the runtime should PUBLISH to subscribers / streams — a
        superset of the generation-advancing facts. ``FillAdded`` and
        ``OrderFinalized`` are *derived* notification facts whose standalone fold is a
        deliberate no-op (the snapshot already reflects them via the sibling
        ``OrderObserved``), yet DESIGN §4.4 designates them toast-worthy delta-stream
        facts that a snapshot diff destroys (filled 3->5 can't recover one fill of 2
        vs two of 1). They must therefore reach the delta stream / subscribers even
        though they do not advance the generation. Generation advancement (the
        ``seq``) is driven solely by the facts whose fold genuinely changed the state;
        the runtime ties the published derived facts' ``seq`` to the snapshot they
        were minted alongside, so a lagged consumer re-pulling the snapshot stays
        consistent (DESIGN §4.4).
        """
        from tossinvest.state.core.event import FillAdded, OrderFinalized

        published: list[DomainEvent] = []
        for e in events:
            before = self.state
            self.state = self.state.apply(e)
            advanced = self.state is not before
            # Invalidation pressure is keyed off the *causing* event. ``FillAdded`` and
            # ``OrderFinalized`` standalone folds are no-ops, but reconcile only mints
            # them on a GENUINE change — a duplicate/no-growth observation emits
            # neither — so they are always valid causes AND valid notifications.
            derived = isinstance(e, (FillAdded, OrderFinalized))
            if advanced or derived:
                self.dirty.mark(e)
                published.append(e)
        return published

    def snapshot(self) -> ProjectedState:
        """The current immutable state (wait-free read for the pump's consumers)."""
        return self.state
