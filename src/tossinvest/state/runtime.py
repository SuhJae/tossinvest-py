"""L4 asyncio runtime: the single-writer pump, the public ``StateHandle``, the
subscriber/broadcast bridges, and the demand leases.

The whole stateful layer is driven by exactly ONE asyncio task (the *pump*). Under
a single event loop the single-writer guarantee is FREE: the pump is the sole
mutator of the :class:`StateDriver`, snapshots are immutable references captured
into a local, and there are no locks on the projection.

Data flow (DESIGN §4.3):

* the pump loops: ``due = driver.poll(now)`` → perform each :class:`WorkItem` via
  the UNCHANGED :class:`AccountClient` (through the shared rate registry) →
  ``driver.ingest(result)`` → for each :class:`DomainEvent`: ``seq += 1``,
  PUBLISH the snapshot (set the immutable reference) BEFORE notifying subscribers;
* a *select-like* wait via :func:`asyncio.wait` (``FIRST_COMPLETED``) over the
  command queue, the cadence sleep, and the cancel signal;
* network I/O never blocks the writer: each :class:`WorkItem` / mutation is run on
  a detached child task that funnels its result back as a :class:`_Command`, so the
  driver still has exactly one writer.

Optimistic create: ``driver.submit(local_id, intent)`` paints the provisional row
*immediately* (before the network call); the create runs in the background and
``driver.ingest(SubmitResult(...))`` rekeys/fails the row on return.

Leases are async context managers with an explicit :meth:`close`; ``__del__`` only
emits a leak *warning* — never the primary release.
"""

from __future__ import annotations

import asyncio
import warnings
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from types import TracebackType
from typing import TYPE_CHECKING

from tossinvest.model.enums import Currency, LifecycleGroup
from tossinvest.model.newtype import OrderId
from tossinvest.rate.groups import RateLimitGroup
from tossinvest.state.control import (
    AppliedConfig,
    CadenceHint,
    RefreshLeg,
    RefreshOutcome,
    RefreshTarget,
    apply_clamp,
)
from tossinvest.state.core.driver import (
    BuyingPowerResult,
    HoldingsResult,
    OpResult,
    OrderbookResult,
    PriceResult,
    Priority,
    SellableResult,
    StateDriver,
    SubmitResult,
    SweepResult,
    WorkItem,
    WorkKind,
    WorkResult,
)
from tossinvest.state.core.event import (
    DomainEvent,
    OptimisticIntent,
    Sequenced,
)
from tossinvest.state.core.invalidate import (
    BuyingPower,
    Holdings,
    InvalidationRules,
    Resource,
    Sellable,
)
from tossinvest.state.core.schedule import SchedulerConfig
from tossinvest.state.core.view import Local, LocalId, ProjectedState

if TYPE_CHECKING:
    from tossinvest.client.client import AccountClient
    from tossinvest.model.order import OrderCreateRequest, OrderModifyRequest

__all__ = [
    "StateHandle",
    "SchedulerConfig",
    "Subscription",
    "SubmitToken",
    "OrdersLease",
    "PricesLease",
    "HoldingsLease",
    "BuyingPowerLease",
    "SellableLease",
    "RefreshTarget",
    "RefreshOutcome",
    "AppliedConfig",
    "CadenceHint",
]


# F6R-1: after an op's terminal get_order fails transiently on an UNTRACKED id, the op
# keeps its order-lane demand lease until either the order surfaces in the snapshot (a
# sustained sweep minted the row, after which open_server_ids() self-sustains the lane)
# or this bounded budget elapses. The budget bounds the held demand so a permanently
# unobservable id (e.g. a typo'd external id with a down endpoint) cannot pin the lane
# awake forever; it comfortably spans several order-history sweep deadlines.
_OP_BACKSTOP_TICKS = 40
_OP_BACKSTOP_INTERVAL = 0.05


# ── internal commands (everything funnels back to the single-writer pump) ─────


@dataclass(frozen=True, slots=True)
class _Submit:
    local_id: LocalId
    intent: OptimisticIntent
    req: OrderCreateRequest


@dataclass(frozen=True, slots=True)
class _Modify:
    server_id: OrderId
    req: OrderModifyRequest


@dataclass(frozen=True, slots=True)
class _Cancel:
    server_id: OrderId


@dataclass(frozen=True, slots=True)
class _Seed:
    orders: list[object]  # list[Order]


@dataclass(frozen=True, slots=True)
class _Refresh:
    target: RefreshTarget
    reply: asyncio.Future[RefreshOutcome]
    requested_at: float


@dataclass(frozen=True, slots=True)
class _IngestResult:
    """A completed work result fed back from a detached I/O task."""

    result: WorkResult


@dataclass(frozen=True, slots=True)
class _Reconfigure:
    """Install a new (already-clamped) scheduler config ON the pump (F8).

    ``reconfigure()`` computes the :class:`AppliedConfig` from a consistent
    immutable-snapshot read and returns it synchronously, but the driver mutation is
    applied here on the single-writer pump. The pump re-clamps on its next plan, so
    any TOCTOU between the caller's clamp and the pump's apply is self-correcting.
    """

    config: SchedulerConfig


@dataclass(frozen=True, slots=True)
class _SetRules:
    """Swap the cross-resource invalidation rule table ON the pump (F8)."""

    rules: InvalidationRules


@dataclass(frozen=True, slots=True)
class _Wake:
    """Recompute cadence now (a demand change / off-path apply happened)."""


@dataclass(frozen=True, slots=True)
class _DirtyFetchFailed:
    """A dirty-invalidation refetch terminated WITHOUT a successful result.

    Carries the resource(s) whose ``_inflight_dirty`` reservation must be released so
    the next poll can re-arm them (DESIGN §5.4 — otherwise a transient failure wedges
    the resource permanently). ``remark`` re-marks them dirty for an immediate retry.
    """

    resources: tuple[Resource, ...]
    remark: bool = True


@dataclass(slots=True)
class _RefreshGroup:
    """One in-flight refresh's coalescing group (DESIGN §5.1).

    Late callers ATTACH to the waiter list only while the group is *open*. Once
    :meth:`_do_refresh`'s I/O completes it ``seal``s the group: a subsequent refresh
    for the same target then starts a FRESH fetch instead of silently riding a fetch
    that already finished its I/O (closing the F5 attach-after-I/O-done window).
    ``_settle_refresh`` fans out to exactly the waiter list it owns.
    """

    waiters: list[asyncio.Future[RefreshOutcome]]
    sealed: bool = False


@dataclass(frozen=True, slots=True)
class _RefreshFence:
    """An ordering fence: when this drains, all prior ingests have been folded.

    Resolves the refresh ``reply`` future with a fold-time :class:`RefreshOutcome`
    (``seq == snapshot.generation``).
    """

    reply: asyncio.Future[RefreshOutcome]
    admitted_after: float
    coalesced: bool
    legs: tuple[RefreshLeg, ...]


_Command = (
    _Submit
    | _Modify
    | _Cancel
    | _Seed
    | _Refresh
    | _IngestResult
    | _Wake
    | _RefreshFence
    | _DirtyFetchFailed
    | _Reconfigure
    | _SetRules
)


# ── public: subscription / token / leases ─────────────────────────────────────


class Subscription:
    """A runtime-free callback registration. Call :meth:`unsubscribe` to drop it."""

    __slots__ = ("_registry", "_cb", "_active")

    def __init__(
        self,
        registry: list[Callable[[Sequenced[DomainEvent]], None]],
        cb: Callable[[Sequenced[DomainEvent]], None],
    ) -> None:
        self._registry = registry
        self._cb = cb
        self._active = True

    def unsubscribe(self) -> None:
        """Remove the callback (idempotent)."""
        if self._active:
            self._active = False
            try:
                self._registry.remove(self._cb)
            except ValueError:
                pass

    def __enter__(self) -> Subscription:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.unsubscribe()


@dataclass(slots=True)
class SubmitToken:
    """Tracks an optimistically-submitted order through to its resolution.

    ``key`` is the (initially :class:`Local`) order key the provisional row was
    inserted under. :meth:`resolved` completes with the server id on confirm or
    raises on reject; for cancel/modify it resolves with the original server id.
    """

    key: object  # OrderKey
    local_id: LocalId | None
    _future: asyncio.Future[OrderId]

    async def resolved(self) -> OrderId:
        """Await the server id (confirm) — raises ``RuntimeError`` on reject."""
        return await self._future

    def done(self) -> bool:
        """``True`` once the row has confirmed or been rejected."""
        return self._future.done()


class OrdersLease:
    """A demand lease keeping the order lane awake (async context manager).

    ``async with handle.watch_orders() as lease: ...``. The lease ref-counts order
    demand in the driver and relaxes on :meth:`close`. ``__del__`` emits a leak
    *warning* only — it is never the primary release.
    """

    __slots__ = ("_handle", "_closed", "_hint")

    def __init__(self, handle: StateHandle, hint: CadenceHint | None = None) -> None:
        self._handle = handle
        self._closed = False
        self._hint = hint
        handle._driver.lease_orders()
        if hint is not None:
            handle._shared.order_hints[id(self)] = hint
        handle._wake()

    async def __aenter__(self) -> OrdersLease:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Release the demand (idempotent)."""
        if not self._closed:
            self._closed = True
            self._handle._driver.release_orders()
            self._handle._shared.order_hints.pop(id(self), None)
            self._handle._wake()

    def __del__(self) -> None:  # pragma: no cover - GC timing
        if not self._closed:
            warnings.warn(
                "OrdersLease was garbage-collected without close(); "
                "use 'async with handle.watch_orders()' or call await lease.close()",
                ResourceWarning,
                stacklevel=2,
            )


class PricesLease:
    """A demand lease keeping a set of symbols priced (async context manager).

    N leases coalesce into ONE batched prices poll (the driver counts demand per
    symbol). Relax on :meth:`close`; ``__del__`` only warns.
    """

    __slots__ = ("_handle", "_symbols", "_closed", "_hint")

    def __init__(
        self, handle: StateHandle, symbols: list[str], hint: CadenceHint | None = None
    ) -> None:
        self._handle = handle
        self._symbols = list(symbols)
        self._closed = False
        self._hint = hint
        handle._driver.lease_prices(self._symbols)
        if hint is not None:
            handle._shared.price_hints[id(self)] = hint
        handle._wake()

    @property
    def symbols(self) -> list[str]:
        """The leased symbols."""
        return list(self._symbols)

    async def __aenter__(self) -> PricesLease:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Release the per-symbol demand (idempotent)."""
        if not self._closed:
            self._closed = True
            self._handle._driver.release_prices(self._symbols)
            self._handle._shared.price_hints.pop(id(self), None)
            self._handle._wake()

    def __del__(self) -> None:  # pragma: no cover - GC timing
        if not self._closed:
            warnings.warn(
                "PricesLease was garbage-collected without close(); "
                "use 'async with handle.watch_prices([...])' or call await lease.close()",
                ResourceWarning,
                stacklevel=2,
            )


class HoldingsLease:
    """A demand lease keeping the holdings overview fresh (async context manager).

    Without an open holdings lease the §5.4 invalidation-on-fill for ``Holdings`` is
    demand-gated OFF (it stays marked-but-parked at zero cost). Opening this lease
    arms the gate so a fill triggers a holdings refetch; relax on :meth:`close`.
    """

    __slots__ = ("_handle", "_closed")

    def __init__(self, handle: StateHandle) -> None:
        self._handle = handle
        self._closed = False
        handle._driver.lease_holdings()
        handle._wake()

    async def __aenter__(self) -> HoldingsLease:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Release the demand (idempotent)."""
        if not self._closed:
            self._closed = True
            self._handle._driver.release_holdings()
            self._handle._wake()

    def __del__(self) -> None:  # pragma: no cover - GC timing
        if not self._closed:
            warnings.warn(
                "HoldingsLease was garbage-collected without close(); "
                "use 'async with handle.watch_holdings()' or call await lease.close()",
                ResourceWarning,
                stacklevel=2,
            )


class BuyingPowerLease:
    """A demand lease keeping cash buying-power fresh (async context manager).

    Arms the §5.4 ``BuyingPower`` invalidation gate (parked at zero cost otherwise).
    """

    __slots__ = ("_handle", "_closed")

    def __init__(self, handle: StateHandle) -> None:
        self._handle = handle
        self._closed = False
        handle._driver.lease_buying_power()
        handle._wake()

    async def __aenter__(self) -> BuyingPowerLease:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Release the demand (idempotent)."""
        if not self._closed:
            self._closed = True
            self._handle._driver.release_buying_power()
            self._handle._wake()

    def __del__(self) -> None:  # pragma: no cover - GC timing
        if not self._closed:
            warnings.warn(
                "BuyingPowerLease was garbage-collected without close(); "
                "use 'async with handle.watch_buying_power()' or call await lease.close()",
                ResourceWarning,
                stacklevel=2,
            )


class SellableLease:
    """A demand lease keeping a symbol's sellable quantity fresh (context manager).

    Arms the §5.4 ``Sellable(symbol)`` invalidation gate for the leased symbol.
    """

    __slots__ = ("_handle", "_symbol", "_closed")

    def __init__(self, handle: StateHandle, symbol: str) -> None:
        self._handle = handle
        self._symbol = symbol
        self._closed = False
        handle._driver.lease_sellable(symbol)
        handle._wake()

    @property
    def symbol(self) -> str:
        """The leased symbol."""
        return self._symbol

    async def __aenter__(self) -> SellableLease:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Release the per-symbol demand (idempotent)."""
        if not self._closed:
            self._closed = True
            self._handle._driver.release_sellable(self._symbol)
            self._handle._wake()

    def __del__(self) -> None:  # pragma: no cover - GC timing
        if not self._closed:
            warnings.warn(
                "SellableLease was garbage-collected without close(); "
                "use 'async with handle.watch_sellable(sym)' or call await lease.close()",
                ResourceWarning,
                stacklevel=2,
            )


# ── per-subscriber async bridges ──────────────────────────────────────────────


class _EventStream:
    """A bounded per-subscriber bridge for the event broadcast.

    On overflow it drops the oldest and marks itself *lagged*; the consumer can
    recover full consistency by re-reading :meth:`StateHandle.snapshot` (``seq ==
    generation``).
    """

    __slots__ = ("_queue", "_lagged", "_closed")

    def __init__(self, maxsize: int = 256) -> None:
        self._queue: asyncio.Queue[Sequenced[DomainEvent]] = asyncio.Queue(maxsize)
        self._lagged = False
        self._closed = False

    def push(self, item: Sequenced[DomainEvent]) -> None:
        if self._closed:
            return
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            # drop the oldest, mark lagged, keep the newest
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self._lagged = True
            try:
                self._queue.put_nowait(item)
            except asyncio.QueueFull:  # pragma: no cover
                pass

    def close(self) -> None:
        self._closed = True

    @property
    def lagged(self) -> bool:
        """``True`` if any event was dropped since construction."""
        return self._lagged

    async def __aiter__(self) -> AsyncIterator[Sequenced[DomainEvent]]:
        while True:
            if self._closed and self._queue.empty():
                return
            item = await self._queue.get()
            yield item


class _SnapshotStream:
    """A latest-value-coalescing bridge for the snapshot watch stream.

    Only the most recent :class:`ProjectedState` is retained; a slow consumer
    simply skips intermediate snapshots (terminal-latched state makes this safe).
    """

    __slots__ = ("_event", "_latest", "_closed")

    def __init__(self, initial: ProjectedState) -> None:
        self._event = asyncio.Event()
        self._latest = initial
        self._closed = False
        self._event.set()

    def push(self, state: ProjectedState) -> None:
        if self._closed:
            return
        self._latest = state
        self._event.set()

    def close(self) -> None:
        self._closed = True
        self._event.set()

    async def __aiter__(self) -> AsyncIterator[ProjectedState]:
        while True:
            await self._event.wait()
            self._event.clear()
            if self._closed:
                return
            yield self._latest


# ── the handle ────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class _Shared:
    """The pump's shared context (one per handle, captured by the pump task)."""

    driver: StateDriver
    account: AccountClient
    commands: asyncio.Queue[_Command]
    cancel: asyncio.Event
    # the loop the pump runs on (captured at spawn) — used by the F8 same-loop guard
    # so a future thread-backed pump cannot be reconfigured from a foreign loop.
    loop: asyncio.AbstractEventLoop | None = None
    subscribers: list[Callable[[Sequenced[DomainEvent]], None]] = field(
        default_factory=list
    )
    event_streams: list[_EventStream] = field(default_factory=list)
    snapshot_streams: list[_SnapshotStream] = field(default_factory=list)
    children: set[asyncio.Task[None]] = field(default_factory=set)
    seq: int = 0
    local_seq: int = 1
    # pending optimistic resolutions keyed by local id / server id
    submit_futures: dict[LocalId, asyncio.Future[OrderId]] = field(default_factory=dict)
    # in-flight refresh coalescing (DESIGN §5.1): a refresh for a target whose group
    # is still OPEN (I/O not yet complete) ATTACHES — all waiters fire on the one
    # result. A sealed group (I/O done) no longer accepts attachers.
    inflight_refresh: dict[object, _RefreshGroup] = field(default_factory=dict)
    # live per-lane cadence hints (fastest wins), keyed by lease identity (id()).
    order_hints: dict[int, CadenceHint] = field(default_factory=dict)
    price_hints: dict[int, CadenceHint] = field(default_factory=dict)


class StateHandle:
    """The public, FROZEN handle to the stateful layer (DESIGN §4.5/§5.6).

    Spawn one with :meth:`spawn`; it owns exactly one background pump task. Use it
    as an async context manager so the pump is cleanly stopped::

        async with await StateHandle.spawn(account) as handle:
            snap = handle.snapshot()
    """

    __slots__ = ("_shared", "_driver", "_task", "_clock")

    def __init__(self, shared: _Shared, clock: Callable[[], float]) -> None:
        self._shared = shared
        self._driver = shared.driver
        self._clock = clock
        self._task: asyncio.Task[None] | None = None

    # ── lifecycle ──────────────────────────────────────────────────────────
    @classmethod
    async def spawn(
        cls,
        account: AccountClient,
        config: SchedulerConfig | None = None,
        *,
        clock: Callable[[], float] | None = None,
        rng: Callable[[], float] | None = None,
    ) -> StateHandle:
        """Spawn the reconciler on an account-scoped client (one background task).

        ``clock`` / ``rng`` are injected for tests (production defaults are
        :func:`time.monotonic` and :func:`random.random`).
        """
        import random
        import time

        clk = clock or time.monotonic
        rg = rng or random.random
        driver = StateDriver(
            config=config or SchedulerConfig(),
            clock=clk,
            rng=rg,
        )
        shared = _Shared(
            driver=driver,
            account=account,
            commands=asyncio.Queue(),
            cancel=asyncio.Event(),
            loop=asyncio.get_running_loop(),
        )
        handle = cls(shared, clk)
        handle._task = asyncio.create_task(handle._pump(), name="tossinvest-state-pump")
        return handle

    async def __aenter__(self) -> StateHandle:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.shutdown()

    async def shutdown(self) -> None:
        """Stop the pump, emit :class:`Stopped`, and join the task (no leak)."""
        self._shared.cancel.set()
        if self._task is not None:
            try:
                await self._task
            except asyncio.CancelledError:  # pragma: no cover - defensive
                pass
            self._task = None
        # Cancel + join every straggler child I/O task. A cancelled task's ``finally``
        # may itself spawn a new child (e.g. _do_refresh -> _settle_refresh), so drain
        # in a loop until the set is empty rather than snapshotting once (which would
        # orphan the late spawn and leak it on ``await fence``).
        while self._shared.children:
            children = list(self._shared.children)
            for t in children:
                t.cancel()
            for t in children:
                try:
                    await t
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            self._shared.children -= set(children)
        # Fail-fast every outstanding future so no awaiter hangs forever (F3): the
        # pump and the resolvers (_settle_refresh / _post_ingest) are gone, so a
        # pending refresh()/SubmitToken.resolved() would otherwise deadlock its caller.
        # set_exception (not cancel) so awaiters get a clear RuntimeError, BEFORE we
        # clear the registries.
        err = RuntimeError("state handle shut down")
        for fut in self._shared.submit_futures.values():
            if not fut.done():
                fut.set_exception(err)
        self._shared.submit_futures.clear()
        for group in self._shared.inflight_refresh.values():
            for w in group.waiters:
                if not w.done():
                    w.set_exception(err)
        self._shared.inflight_refresh.clear()
        # Drain any unhandled command whose reply future is still pending (a _Refresh
        # or _RefreshFence left in the queue at cancel) and fail those too.
        while True:
            try:
                cmd = self._shared.commands.get_nowait()
            except asyncio.QueueEmpty:
                break
            reply = getattr(cmd, "reply", None)
            if reply is not None and not reply.done():
                reply.set_exception(err)
        # close subscriber bridges
        for es in self._shared.event_streams:
            es.close()
        for ss in self._shared.snapshot_streams:
            ss.close()

    async def aclose(self) -> None:
        """Alias for :meth:`shutdown` (symmetry with ``TossClient.aclose``)."""
        await self.shutdown()

    # ── wait-free reads ─────────────────────────────────────────────────────
    def snapshot(self) -> ProjectedState:
        """The current immutable state (wait-free; capture into a local)."""
        return self._driver.snapshot()

    # ── subscriptions / streams ──────────────────────────────────────────────
    def subscribe(
        self, callback: Callable[[Sequenced[DomainEvent]], None]
    ) -> Subscription:
        """Register a runtime-free callback fired for each sequenced event."""
        self._shared.subscribers.append(callback)
        return Subscription(self._shared.subscribers, callback)

    def events(self) -> _EventStream:
        """A bounded broadcast stream (drop-and-mark-lagged on overflow)."""
        stream = _EventStream()
        self._shared.event_streams.append(stream)
        return stream

    def watch(self) -> _SnapshotStream:
        """A latest-snapshot stream (coalesces to the newest state)."""
        stream = _SnapshotStream(self.snapshot())
        self._shared.snapshot_streams.append(stream)
        return stream

    # ── demand leases ─────────────────────────────────────────────────────────
    def watch_orders(self) -> OrdersLease:
        """Lease the order lane awake; relax via the returned context manager."""
        return OrdersLease(self)

    def watch_prices(self, symbols: list[str]) -> PricesLease:
        """Lease prices for ``symbols``; N leases coalesce to one batched poll."""
        return PricesLease(self, symbols)

    def watch_orders_with(self, hint: CadenceHint) -> OrdersLease:
        """Lease the order lane awake with a cadence ``hint`` (DESIGN §5.2)."""
        return OrdersLease(self, hint=hint)

    def watch_prices_with(self, symbols: list[str], hint: CadenceHint) -> PricesLease:
        """Lease prices with a cadence ``hint`` (fastest hint wins per lane)."""
        return PricesLease(self, symbols, hint=hint)

    def watch_holdings(self) -> HoldingsLease:
        """Lease the holdings overview fresh; arms §5.4 holdings invalidation-on-fill."""
        return HoldingsLease(self)

    def watch_buying_power(self) -> BuyingPowerLease:
        """Lease cash buying-power fresh; arms §5.4 buying-power invalidation."""
        return BuyingPowerLease(self)

    def watch_sellable(self, symbol: str) -> SellableLease:
        """Lease a symbol's sellable quantity fresh; arms §5.4 sellable invalidation."""
        return SellableLease(self, symbol)

    # ── mutations (optimistic) ─────────────────────────────────────────────────
    async def create_order(self, req: OrderCreateRequest) -> SubmitToken:
        """Submit a create optimistically: a provisional row appears immediately."""
        local_id = LocalId(self._shared.local_seq)
        self._shared.local_seq += 1
        intent = _intent_of(req)
        fut: asyncio.Future[OrderId] = asyncio.get_running_loop().create_future()
        self._shared.submit_futures[local_id] = fut
        await self._shared.commands.put(_Submit(local_id=local_id, intent=intent, req=req))
        return SubmitToken(key=Local(local_id), local_id=local_id, _future=fut)

    async def modify_order(
        self, order_id: OrderId | str, req: OrderModifyRequest
    ) -> SubmitToken:
        """Submit a modify optimistically (an in-flight ``Closing`` hint)."""
        sid = OrderId(order_id)
        fut: asyncio.Future[OrderId] = asyncio.get_running_loop().create_future()
        if not fut.done():
            fut.set_result(sid)
        await self._shared.commands.put(_Modify(server_id=sid, req=req))
        from tossinvest.state.core.view import Server

        return SubmitToken(key=Server(sid), local_id=None, _future=fut)

    async def cancel_order(self, order_id: OrderId | str) -> SubmitToken:
        """Submit a cancel optimistically (an in-flight ``Closing`` hint)."""
        sid = OrderId(order_id)
        fut: asyncio.Future[OrderId] = asyncio.get_running_loop().create_future()
        if not fut.done():
            fut.set_result(sid)
        await self._shared.commands.put(_Cancel(server_id=sid))
        from tossinvest.state.core.view import Server

        return SubmitToken(key=Server(sid), local_id=None, _future=fut)

    def seed_orders(self, orders: list[object]) -> None:
        """Feed a one-shot order list in with no extra network call."""
        self._shared.commands.put_nowait(_Seed(orders=list(orders)))

    # ── L5 control plane (DESIGN §5) ──────────────────────────────────────────
    async def refresh(self, target: RefreshTarget) -> RefreshOutcome:
        """Force an immediate refresh (DESIGN §5.1).

        Drops a ``RefreshNow`` command, edge-wakes the pump, injects an URGENT
        (priority-0) work item, and resolves at FOLD-TIME (the returned
        :class:`RefreshOutcome` carries the ``seq`` the data folded into, NOT the
        HTTP-return). A refresh for a target already in flight coalesces: it attaches
        to the one fetch and both futures fire on the single result.
        """
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[RefreshOutcome] = loop.create_future()
        await self._shared.commands.put(
            _Refresh(target=target, reply=fut, requested_at=self._clock())
        )
        return await fut

    def reconfigure(self, config: SchedulerConfig) -> AppliedConfig:
        """Apply a new scheduler config, budget-clamped (DESIGN §5.2).

        The requested per-lane floors COMPOSE into the §4.6 tiers but may never exceed
        the budget: the order lane's floor is clamped against the live
        ``ORDER_HISTORY`` effective TPS and the in-flight OPEN-order count. Returns the
        *as-applied* :class:`AppliedConfig` so the UI can render the clamp honestly.

        FROZEN synchronous signature (CONTRACTS): the clamp is computed here from a
        consistent immutable-snapshot read (open-order count + effective TPS) and
        returned synchronously, but the actual driver mutation is routed through a pump
        command so it lands ON the single writer (F8). The pump re-clamps on its next
        plan, so any TOCTOU between this clamp and the apply is self-correcting.
        """
        self._assert_owns_loop("reconfigure")
        applied = self._compute_applied(config)
        # Route the mutation through the single writer instead of touching driver
        # internals from the caller context (F8). _Wake follows so the pump re-plans.
        self._shared.commands.put_nowait(_Reconfigure(config=applied.config))
        self._wake()
        return applied

    def with_invalidation_rules(self, rules: InvalidationRules) -> StateHandle:
        """Override the cross-resource invalidation table (DESIGN §5.4); returns self.

        FROZEN signature (CONTRACTS — returns ``self``). The rule swap is applied ON the
        pump via a command (F8) rather than mutating ``driver.dirty`` from the caller.
        """
        self._assert_owns_loop("with_invalidation_rules")
        self._shared.commands.put_nowait(_SetRules(rules=rules))
        return self

    def _assert_owns_loop(self, op: str) -> None:
        """Cheap same-event-loop guard (F8).

        Under one event loop the pump-routed mutations are race-free; a foreign-loop
        caller (e.g. a future thread-backed pump) would not be, so fail fast.
        """
        loop = self._shared.loop
        if loop is None:
            return
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is not None and current is not loop:
            raise RuntimeError(
                f"{op}() must be called from the event loop that owns the pump"
            )

    def _compute_applied(self, config: SchedulerConfig) -> AppliedConfig:
        """Clamp ``config`` against the live ORDER_HISTORY budget + open-item count.

        F8-1: when called synchronously from ``reconfigure()`` (off the pump) this is
        race-free ONLY because the caller and the pump share one event loop — the read
        does not await, so no other task (including the pump) can interleave, and
        ``_assert_owns_loop`` fails fast on a foreign loop. A thread-backed pump would
        have to route this clamp computation through the pump too (the mutation already
        is).
        """
        eff = self._shared.account.client.rate_limiters.effective_tps(
            RateLimitGroup.ORDER_HISTORY
        )
        open_items = len(self._driver.open_server_ids())
        hint = self._order_floor_hint()
        return apply_clamp(
            config,
            effective_tps_order=eff,
            open_items=open_items,
            order_floor_hint=hint,
        )

    def _order_floor_hint(self) -> float:
        """The fastest live order-lane cadence hint (0.0 = none)."""
        hints = self._shared.order_hints
        if not hints:
            return 0.0
        return CadenceHint.fastest(list(hints.values()))

    # ── internal: wake the pump (demand changed / off-path apply) ─────────────
    def _wake(self) -> None:
        try:
            self._shared.commands.put_nowait(_Wake())
        except asyncio.QueueFull:  # pragma: no cover - unbounded queue
            pass

    # ── the pump (the single writer) ───────────────────────────────────────────
    async def _pump(self) -> None:
        sh = self._shared
        # Prime the scheduler so the first deadline is armed. Arm via the scheduler
        # directly (NOT poll) so the priming does not consume the dirty drain — the
        # first loop iteration must be the one to dispatch any seeded invalidation.
        self._driver.scheduler.plan(self._driver.snapshot(), self._driver._min_interval)
        while True:
            now = self._clock()
            # Rate safeguard (DESIGN §5.2 clamp): never sweep faster than the
            # order-history budget allows. The clamp folds in the fastest live order
            # cadence hint and the in-flight item count, reserving the §5.5 headroom
            # for per-id drop fetches so the sweep never starves under throttle.
            applied = self._compute_applied(self._driver.config)
            self._driver.set_min_interval(applied.config.hot)

            due = self._driver.poll(now)
            self._dispatch_work(due.work_items)

            sleep_for = max(0.0, due.deadline - self._clock())
            cancel_wait = asyncio.ensure_future(sh.cancel.wait())
            cmd_wait = asyncio.ensure_future(sh.commands.get())
            sleep_wait = asyncio.ensure_future(asyncio.sleep(sleep_for))
            done, pending = await asyncio.wait(
                {cancel_wait, cmd_wait, sleep_wait},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            # drain a delivered command (so it is not lost when cancelled)
            if cmd_wait in done:
                cmd = cmd_wait.result()
                self._handle_command(cmd)
                # Greedily fold any commands already queued before re-polling, so a
                # burst (e.g. a 10-fill flurry) coalesces into ONE dirty drain on the
                # next poll instead of one fetch per fill (DESIGN §5.4 coalesce).
                while True:
                    try:
                        self._handle_command(sh.commands.get_nowait())
                    except asyncio.QueueEmpty:
                        break
            else:
                # if get() was cancelled but had already dequeued, requeue is N/A
                with _suppress_cancelled():
                    await cmd_wait

            if cancel_wait in done:
                self._publish(self._driver.stop())
                break
            # else: sleep fired (or a command handled) → loop re-polls/sweeps

    # ── command handling ─────────────────────────────────────────────────────
    def _handle_command(self, cmd: _Command) -> None:  # noqa: C901
        if isinstance(cmd, _IngestResult):
            self._publish(self._driver.ingest(cmd.result))
            self._post_ingest(cmd.result)
            # F7: after a sweep folds, the driver has computed (on the pump) which ids
            # dropped out. Dispatch a per-id terminal-capture GET_ORDER for each —
            # drop-from-sweep is the SOLE terminal-fetch trigger (status=CLOSED 400s).
            if isinstance(cmd.result, SweepResult):
                drops = self._driver.take_sweep_drops()
                if drops:
                    self._dispatch_work(
                        [
                            WorkItem(
                                WorkKind.GET_ORDER,
                                Priority.OP_RESOLUTION,
                                order_id=sid,
                            )
                            for sid in drops
                        ]
                    )
        elif isinstance(cmd, _Submit):
            # Optimistic row NOW, then fire the create.
            self._publish(self._driver.submit(cmd.local_id, cmd.intent))
            self._spawn(self._do_create(cmd))
        elif isinstance(cmd, _Modify):
            self._publish(self._driver.modify(cmd.server_id))
            # F6R-1: take an order-lane demand lease for the duration of the op so the
            # F6 demand-gated OPEN sweep keeps running while the op is in flight. If the
            # op targets an UNTRACKED id (no row, no watch_orders lease) and the single
            # get_order in _do_op fails transiently, this lease keeps the sweep alive so
            # the order is eventually listed, minted, and reconciled to terminal. The
            # lease/release run on the pump-owned demand counter (single writer).
            self._driver.lease_orders()
            self._spawn(self._do_op(cmd.server_id, "modify", cmd.req))
        elif isinstance(cmd, _Cancel):
            self._publish(self._driver.cancel(cmd.server_id))
            # F6R-1: see _Modify above — hold order-lane demand for the op window.
            self._driver.lease_orders()
            self._spawn(self._do_op(cmd.server_id, "cancel", None))
        elif isinstance(cmd, _Seed):
            from tossinvest.model.order import Order

            orders = [o for o in cmd.orders if isinstance(o, Order)]
            self._publish(self._driver.ingest(SweepResult(open_orders=orders)))
            # A seed is a one-shot feed with NO extra network (CONTRACTS): discard any
            # drop ids the ingest computed so they neither fire a terminal fetch nor
            # leak into the next real sweep's take_sweep_drops().
            self._driver.take_sweep_drops()
        elif isinstance(cmd, _Refresh):
            self._admit_refresh(cmd)
        elif isinstance(cmd, _RefreshFence):
            if not cmd.reply.done():
                gen = self._driver.snapshot().generation
                cmd.reply.set_result(
                    RefreshOutcome(
                        seq=gen,
                        admitted_after=cmd.admitted_after,
                        coalesced=cmd.coalesced,
                        legs=cmd.legs,
                    )
                )
        elif isinstance(cmd, _DirtyFetchFailed):
            # A dirty refetch failed transiently: release its inflight reservation so
            # the next poll can re-arm it (DESIGN §5.4 — never wedge it permanently).
            self._driver.clear_inflight_dirty(set(cmd.resources), remark=cmd.remark)
        elif isinstance(cmd, _Reconfigure):
            # F8: apply the (already-clamped) config ON the pump. The pump re-clamps it
            # on its very next plan against the live budget, so a stale clamp self-heals.
            self._driver.config = cmd.config
            self._driver.scheduler.config = cmd.config
        elif isinstance(cmd, _SetRules):
            # F8: swap the invalidation rule table ON the pump (single writer).
            self._driver.dirty.set_rules(cmd.rules)
        elif isinstance(cmd, _Wake):
            pass  # the loop re-polls from the fresh state

    def _dispatch_work(self, items: list[WorkItem]) -> None:
        """Admit work highest-priority-first within the group budget (DESIGN §5.5).

        Order user-refresh/post-mutation kicks → op-resolution → dirty invalidation →
        the periodic OPEN sweep → market data via an ``asyncio.PriorityQueue`` keyed on
        ``(priority, seq, work)`` (the seq tie-break keeps the payload non-comparable).
        """
        if not items:
            return
        pq: asyncio.PriorityQueue[tuple[int, int, WorkItem]] = asyncio.PriorityQueue()
        for i, item in enumerate(items):
            pq.put_nowait((item.priority.value, i, item))
        while not pq.empty():
            _prio, _seq, item = pq.get_nowait()
            self._spawn(self._do_work(item))

    # ── detached I/O tasks (results funnel back as commands) ────────────────────
    async def _do_work(self, item: WorkItem) -> None:  # noqa: C901
        sh = self._shared
        acct = sh.account
        # Dirty-tier fetches reserve their resource in the driver's _inflight_dirty
        # until a successful result folds (DESIGN §5.4). On a transient failure we must
        # release that reservation, else the resource wedges dirty-but-never-fetched.
        dirty_resource = _dirty_resource_for(item)
        succeeded = False
        try:
            if item.kind == WorkKind.OPEN_SWEEP:
                # F7: the sweep I/O only FETCHES the open page and funnels it back as a
                # SweepResult. The DRIVER computes the drop diff against its OWN
                # authoritative post-ingest state (on the pump, inside ingest); the pump
                # then dispatches the per-id terminal-capture fetches from
                # _handle_command. No drop classification happens off the pump here.
                page = await acct.get_orders(filter=LifecycleGroup.OPEN)
                await sh.commands.put(_IngestResult(SweepResult(open_orders=page.orders)))
            elif item.kind == WorkKind.GET_ORDER and item.order_id is not None:
                o = await acct.get_order(item.order_id)
                await sh.commands.put(_IngestResult(OpResult(order=o)))
            elif item.kind == WorkKind.HOLDINGS:
                h = await acct.holdings()
                await sh.commands.put(_IngestResult(HoldingsResult(holdings=h)))
                succeeded = True
            elif item.kind == WorkKind.BUYING_POWER:
                bp = await acct.buying_power(Currency.KRW)
                await sh.commands.put(_IngestResult(BuyingPowerResult(buying_power=bp)))
                succeeded = True
            elif item.kind == WorkKind.SELLABLE and item.symbols:
                sym = item.symbols[0]
                sq = await acct.sellable_quantity(sym)
                await sh.commands.put(
                    _IngestResult(SellableResult(symbol=sym, sellable=sq))
                )
                succeeded = True
            elif item.kind == WorkKind.PRICES and item.symbols:
                prices = await acct.client.prices(list(item.symbols))
                await sh.commands.put(_IngestResult(PriceResult(prices=prices)))
            elif item.kind == WorkKind.ORDERBOOK and item.symbols:
                ob = await acct.client.orderbook(item.symbols[0])
                await sh.commands.put(
                    _IngestResult(OrderbookResult(symbol=item.symbols[0], orderbook=ob))
                )
        except Exception:  # noqa: BLE001 - transient network; retry next tick
            pass
        finally:
            # A dirty-tier fetch that did not queue a successful result (raised, or was
            # cancelled mid-flight) must release its inflight reservation so the next
            # poll can re-arm it — otherwise it wedges dirty-but-never-fetched.
            if dirty_resource is not None and not succeeded:
                with _suppress_cancelled():
                    await sh.commands.put(
                        _DirtyFetchFailed(resources=(dirty_resource,))
                    )

    async def _do_create(self, cmd: _Submit) -> None:
        sh = self._shared
        try:
            resp = await sh.account.create_order(cmd.req)
            await sh.commands.put(
                _IngestResult(
                    SubmitResult(
                        local_id=cmd.local_id,
                        server_id=OrderId(str(resp.order_id)),
                        error=None,
                    )
                )
            )
        except Exception as exc:  # noqa: BLE001
            await sh.commands.put(
                _IngestResult(
                    SubmitResult(local_id=cmd.local_id, server_id=None, error=str(exc))
                )
            )

    async def _do_op(
        self, server_id: OrderId, kind: str, req: OrderModifyRequest | None
    ) -> None:
        sh = self._shared
        # F6R-1: _handle_command took one order-lane lease per op. We hold it across the
        # op so the F6 demand-gated OPEN sweep keeps running, and release it exactly once
        # here. Releasing too early would re-park the lane for an UNTRACKED id (no row,
        # no watch_orders lease => zero demand), silently losing the order after a
        # transient get_order failure — the very gap F6R-1 closes.
        released = False
        try:
            if kind == "cancel":
                await sh.account.cancel_order(server_id)
            elif req is not None:
                await sh.account.modify_order(server_id, req)
            # Poll the ORIGINAL id to watch CANCELED vs revert vs fill-wins-race.
            o = await sh.account.get_order(server_id)
            await sh.commands.put(_IngestResult(OpResult(order=o)))
        except Exception:  # noqa: BLE001
            # The op's terminal poll failed transiently. The lease alone is not enough
            # if this task resolves faster than one sweep deadline (the lane would park
            # before any sweep mints the row), so KEEP the lease until either the order
            # surfaces in the snapshot (a sustained sweep listed + minted it, after which
            # open_server_ids() self-sustains the lane to terminal) or a bounded budget
            # elapses. This is the demand-gated sweep backstop made reliable for the
            # untracked-id window; the snapshot read is a wait-free immutable reference.
            from tossinvest.state.core.view import Server

            key = Server(server_id)
            for _ in range(_OP_BACKSTOP_TICKS):
                snap = self._driver.snapshot()
                if key in snap.orders or server_id in snap._server_index:
                    break
                await asyncio.sleep(_OP_BACKSTOP_INTERVAL)
        finally:
            # Release exactly once even if the task is cancelled mid-flight at shutdown
            # (mirrors the _DirtyFetchFailed dirty-release finally in _do_work).
            if not released:
                released = True
                with _suppress_cancelled():
                    self._driver.release_orders()
                    self._wake()

    def _admit_refresh(self, cmd: _Refresh) -> None:
        """Admit a refresh on the pump (single writer → race-free coalescing).

        A target whose group is still OPEN ATTACHES (DESIGN §5.1): the new caller's
        future joins the in-flight list and fires on the one fetch's result — no
        double-fetch. If the only group for this target has already SEALED (its I/O
        finished but it is still settling its fold-time fence), a late attacher would
        otherwise ride a fetch that no longer reflects its request (the F5 window), so
        we install a FRESH group and dispatch a new fetch instead.
        """
        sh = self._shared
        key = cmd.target.coalesce_key
        group = sh.inflight_refresh.get(key)
        if group is not None and not group.sealed:
            # Coalesce: attach to the in-flight fetch (its fence fires us too).
            group.waiters.append(cmd.reply)
            return
        # No open group: start a fresh fetch. _do_refresh / _settle_refresh own the
        # group object directly (not by re-reading the dict), so a sealed group still
        # awaiting its fence can coexist with this new open one under the same key.
        new_group = _RefreshGroup(waiters=[cmd.reply])
        sh.inflight_refresh[key] = new_group
        self._spawn(self._do_refresh(cmd, new_group))

    async def _do_refresh(self, cmd: _Refresh, group: _RefreshGroup) -> None:
        sh = self._shared
        acct = sh.account
        t = cmd.target
        legs: list[RefreshLeg] = []
        try:
            if t.order_id is not None:
                o = await acct.get_order(t.order_id)
                await sh.commands.put(_IngestResult(OpResult(order=o)))
                legs.append(RefreshLeg(kind="order", detail=str(t.order_id)))
            if t.orders:
                page = await acct.get_orders(filter=LifecycleGroup.OPEN)
                await sh.commands.put(_IngestResult(SweepResult(open_orders=page.orders)))
                legs.append(RefreshLeg(kind="orders"))
            if t.holdings:
                h = await acct.holdings()
                await sh.commands.put(_IngestResult(HoldingsResult(holdings=h)))
                legs.append(RefreshLeg(kind="holdings"))
            if t.buying_power:
                bp = await acct.buying_power(Currency.KRW)
                await sh.commands.put(_IngestResult(BuyingPowerResult(buying_power=bp)))
                legs.append(RefreshLeg(kind="buying_power"))
            if t.sellable is not None:
                sq = await acct.sellable_quantity(t.sellable)
                await sh.commands.put(
                    _IngestResult(SellableResult(symbol=t.sellable, sellable=sq))
                )
                legs.append(RefreshLeg(kind="sellable", detail=t.sellable))
            if t.symbols:
                prices = await acct.client.prices(list(t.symbols))
                await sh.commands.put(_IngestResult(PriceResult(prices=prices)))
                legs.append(RefreshLeg(kind="prices", detail=",".join(t.symbols)))
            if t.orderbook is not None:
                ob = await acct.client.orderbook(t.orderbook)
                await sh.commands.put(
                    _IngestResult(OrderbookResult(symbol=t.orderbook, orderbook=ob))
                )
                legs.append(RefreshLeg(kind="orderbook", detail=t.orderbook))
        except Exception:  # noqa: BLE001
            pass
        finally:
            # SEAL the group the instant the I/O is known complete (DESIGN §5.1 / F5):
            # a refresh for the same target admitted from here on starts a FRESH fetch
            # rather than attaching to one whose I/O has already finished. Then resolve
            # at fold-time: enqueue a fence behind the queued ingests (FIFO), so when it
            # folds the reported generation already includes this refresh.
            group.sealed = True
            admitted_after = max(0.0, self._clock() - cmd.requested_at)
            self._spawn(
                self._settle_refresh(cmd.target, group, tuple(legs), admitted_after)
            )

    async def _settle_refresh(
        self,
        target: RefreshTarget,
        group: _RefreshGroup,
        legs: tuple[RefreshLeg, ...],
        admitted_after: float,
    ) -> None:
        sh = self._shared
        key = target.coalesce_key
        loop = asyncio.get_running_loop()
        fence: asyncio.Future[RefreshOutcome] = loop.create_future()
        # The first (originating) caller's outcome is not coalesced; attached callers
        # learn they coalesced. The fence resolves at fold-time with the generation.
        await sh.commands.put(
            _RefreshFence(reply=fence, admitted_after=admitted_after, coalesced=False, legs=legs)
        )
        outcome = await fence
        # Clear the key ONLY if this group still occupies it (a fresh group admitted
        # after we sealed must not be evicted), and fan the result out to exactly the
        # waiters THIS group owns (the originator gets coalesced=False, the rest True).
        if sh.inflight_refresh.get(key) is group:
            del sh.inflight_refresh[key]
        for i, w in enumerate(group.waiters):
            if not w.done():
                w.set_result(
                    outcome if i == 0 else replace(outcome, coalesced=True)
                )

    # ── publish: assign seq, set the immutable ref, THEN notify ────────────────
    def _publish(self, events: list[DomainEvent]) -> None:
        """Sequence and broadcast the published events of ONE driver step.

        The events are already folded; the driver exposes the final immutable
        snapshot. Every event in the batch is anchored to that snapshot's
        ``generation`` (DESIGN §4.4): generation-advancing facts carry their own
        post-fold generation, and the *derived* delta-stream facts (``FillAdded`` /
        ``OrderFinalized``, whose standalone fold is a no-op) ride the generation of
        the sibling ``OrderObserved`` they were minted alongside. A lagged consumer
        re-pulling :meth:`snapshot` therefore lands at exactly ``seq``.
        """
        if not events:
            return
        sh = self._shared
        snapshot = self._driver.snapshot()  # already-folded immutable ref
        seq = snapshot.generation
        sh.seq = max(sh.seq, seq)
        for e in events:
            sequenced: Sequenced[DomainEvent] = Sequenced(seq=seq, event=e)
            # PUBLISH the snapshot to watch streams BEFORE notifying subscribers.
            for ss in sh.snapshot_streams:
                ss.push(snapshot)
            for es in sh.event_streams:
                es.push(sequenced)
            for cb in list(sh.subscribers):
                try:
                    cb(sequenced)
                except Exception:  # noqa: BLE001 - a bad subscriber must not kill the pump
                    pass

    def _post_ingest(self, result: WorkResult) -> None:
        """Resolve optimistic futures once a SubmitResult has been folded in.

        Post-mutation auto-kick (DESIGN §5.1): the instant a create response lands and
        confirms a server id, urgently re-poll that order so the user sees the latest
        right after they acted; the confirm already pushed the lane to ``Hot``.
        """
        sh = self._shared
        if isinstance(result, SubmitResult):
            fut = sh.submit_futures.pop(result.local_id, None)
            if fut is not None and not fut.done():
                if result.server_id is not None:
                    fut.set_result(result.server_id)
                else:
                    fut.set_exception(
                        RuntimeError(result.error or "submit failed")
                    )
            if result.server_id is not None:
                self._kick_order(result.server_id)

    def _kick_order(self, order_id: OrderId) -> None:
        """Urgently re-poll a single order (priority-0 work) after a mutation."""
        self._spawn(self._do_kick(order_id))

    async def _do_kick(self, order_id: OrderId) -> None:
        sh = self._shared
        try:
            o = await sh.account.get_order(order_id)
            await sh.commands.put(_IngestResult(OpResult(order=o)))
        except Exception:  # noqa: BLE001
            # transient; the demand-gated sweep backstop catches it — a just-confirmed
            # kicked order sits in open_server_ids(), which keeps the order lane awake.
            pass

    # ── child task bookkeeping (keep strong refs) ──────────────────────────────
    def _spawn(self, coro) -> None:  # type: ignore[no-untyped-def]
        task: asyncio.Task[None] = asyncio.create_task(coro)
        self._shared.children.add(task)
        task.add_done_callback(self._shared.children.discard)


class _suppress_cancelled:
    """Context manager that swallows :class:`asyncio.CancelledError` on exit."""

    def __enter__(self) -> None:
        return None

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        return exc_type is not None and issubclass(exc_type, asyncio.CancelledError)


def _dirty_resource_for(item: WorkItem) -> Resource | None:
    """The dirty-invalidation resource a work item reserves (None for non-dirty work).

    Only ``DIRTY_INVALIDATION``-priority holdings/buying-power/sellable fetches hold a
    ``_inflight_dirty`` reservation; the periodic/lease-driven price + sweep work does
    not, so it returns None and never emits a :class:`_DirtyFetchFailed`.
    """
    from tossinvest.state.core.driver import Priority

    if item.priority is not Priority.DIRTY_INVALIDATION:
        return None
    if item.kind == WorkKind.HOLDINGS:
        return Holdings()
    if item.kind == WorkKind.BUYING_POWER:
        return BuyingPower()
    if item.kind == WorkKind.SELLABLE and item.symbols:
        return Sellable(symbol=item.symbols[0])
    return None


def _intent_of(req: OrderCreateRequest) -> OptimisticIntent:
    """Derive the provisional shape shown before the server confirms."""
    from tossinvest.model.order import OrderCreateAmountBased

    body = req.body
    if isinstance(body, OrderCreateAmountBased):
        return OptimisticIntent(
            symbol=str(body.symbol),
            side=body.side,
            quantity="0",
            price=None,
            currency=Currency.USD,
        )
    return OptimisticIntent(
        symbol=str(body.symbol),
        side=body.side,
        quantity=str(body.quantity),
        price=str(body.price) if body.price is not None else None,
        currency=Currency.KRW,
    )
