"""L4 asyncio runtime tests: spawn the pump against a fake AccountClient.

No network: a fake account client returns canned model objects. The scheduler is
configured fast so sweeps tick quickly under real time.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from tossinvest.model.enums import LifecycleGroup, OrderStatus
from tossinvest.model.market_data import PriceResponse
from tossinvest.model.newtype import OrderId
from tossinvest.model.order import (
    Order,
    OrderCreateRequest,
    OrderResponse,
    PaginatedOrderResponse,
)
from tossinvest.model.scalar import Dec
from tossinvest.rate import RateLimiterRegistry
from tossinvest.state.core.view import Local, Server
from tossinvest.state.runtime import RefreshTarget, SchedulerConfig, StateHandle

_KST = timezone(timedelta(hours=9))
_TS = datetime(2026, 3, 28, 9, 30, tzinfo=_KST)


def _order(id_: str, status: OrderStatus, qty: str = "10", filled: str = "0") -> Order:
    return Order.model_validate(
        {
            "orderId": id_,
            "symbol": "005930",
            "side": "BUY",
            "orderType": "LIMIT",
            "timeInForce": "DAY",
            "status": status.value,
            "price": "70000",
            "quantity": qty,
            "currency": "KRW",
            "orderedAt": _TS.isoformat(),
            "execution": {"filledQuantity": filled},
        }
    )


def _price(symbol: str, last: str) -> PriceResponse:
    return PriceResponse.model_validate(
        {"symbol": symbol, "lastPrice": last, "currency": "KRW", "timestamp": None}
    )


class _FakeClient:
    """Stands in for ``TossClient`` (only what the pump touches)."""

    def __init__(self) -> None:
        self.rate_limiters = RateLimiterRegistry()
        self.price_calls: list[list[str]] = []

    async def prices(self, symbols: list[str]) -> list[PriceResponse]:
        self.price_calls.append(list(symbols))
        return [_price(s, "70100") for s in symbols]

    async def orderbook(self, symbol: str):  # pragma: no cover - not exercised
        raise NotImplementedError


class _FakeAccount:
    """Stands in for ``AccountClient`` (only what the pump touches)."""

    def __init__(self) -> None:
        self.client = _FakeClient()
        self._open: list[Order] = []
        self._by_id: dict[str, Order] = {}
        self.create_resp: OrderResponse | None = None
        self.holdings_calls = 0
        self.sweep_calls = 0
        self.get_order_calls: list[str] = []

    # ── orders ──
    async def get_orders(
        self, filter: LifecycleGroup = LifecycleGroup.OPEN, **kw
    ) -> PaginatedOrderResponse:
        self.sweep_calls += 1
        return PaginatedOrderResponse.model_validate(
            {
                "orders": [o.model_dump(by_alias=True, mode="json") for o in self._open],
                "hasNext": False,
                "nextCursor": None,
            }
        )

    async def get_order(self, order_id) -> Order:
        self.get_order_calls.append(str(order_id))
        return self._by_id[str(order_id)]

    async def create_order(self, req: OrderCreateRequest) -> OrderResponse:
        assert self.create_resp is not None
        return self.create_resp

    async def cancel_order(self, order_id):  # pragma: no cover - not core path here
        from tossinvest.model.order import OrderOperationResponse

        return OrderOperationResponse.model_validate({"orderId": "OP-1"})

    async def holdings(self, symbol: str | None = None):
        self.holdings_calls += 1
        raise NotImplementedError  # not exercised in these tests


_FAST = SchedulerConfig(hot=0.02, working=0.02, idle=0.02, jitter_ratio=0.0)
# Slow config so the periodic sweep never fires during a unit test.
_SLOW = SchedulerConfig(hot=50.0, working=50.0, idle=50.0, jitter_ratio=0.0)


async def _wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def test_open_sweep_populates_working_orders():
    acct = _FakeAccount()
    acct._open = [_order("A", OrderStatus.PENDING)]

    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        # F6: the OPEN sweep is demand-gated — a watch_orders lease expresses the
        # demand to discover externally-created orders, which resumes the sweep.
        async with h.watch_orders():
            ok = await _wait_for(lambda: len(h.snapshot().orders) == 1)
            assert ok
            snap = h.snapshot()
            view = next(iter(snap.orders.values()))
            assert view.symbol == "005930"
            assert view.is_working()


async def test_refresh_pulls_open_orders():
    acct = _FakeAccount()
    acct._open = [_order("A", OrderStatus.PENDING)]
    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        outcome = await h.refresh(RefreshTarget.open_orders())
        assert outcome.seq >= 1
        assert len(h.snapshot().orders) == 1


async def test_optimistic_create_then_confirm_rekeys():
    acct = _FakeAccount()
    acct.create_resp = OrderResponse.model_validate(
        {"orderId": "SVR-1", "clientOrderId": None}
    )
    from tossinvest.state.core.event import OrderConfirmed, OrderSubmitted

    saw_submitted: list[bool] = []
    saw_confirmed: list[bool] = []

    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        def _on_event(sq):
            if isinstance(sq.event, OrderSubmitted):
                saw_submitted.append(True)
            elif isinstance(sq.event, OrderConfirmed):
                saw_confirmed.append(True)

        h.subscribe(_on_event)

        req = OrderCreateRequest.limit("005930", "BUY", 10, Dec("70000"))
        token = await h.create_order(req)
        assert isinstance(token.key, Local)

        # The provisional row is emitted immediately as an OrderSubmitted fact.
        ok = await _wait_for(lambda: bool(saw_submitted))
        assert ok

        # Then it rekeys to the server id on confirm.
        sid = await asyncio.wait_for(token.resolved(), timeout=3.0)
        assert str(sid) == "SVR-1"
        ok = await _wait_for(lambda: bool(saw_confirmed))
        assert ok
        ok = await _wait_for(
            lambda: any(
                isinstance(k, Server) and str(k.order_id) == "SVR-1"
                for k in h.snapshot().orders
            )
        )
        assert ok
        # No lingering Local row.
        assert not any(isinstance(k, Local) for k in h.snapshot().orders)


async def test_price_lease_drives_batched_poll_and_relaxes():
    acct = _FakeAccount()
    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        lease = h.watch_prices(["005930", "000660"])
        ok = await _wait_for(lambda: "005930" in h.snapshot().prices)
        assert ok
        # one batched poll covers both symbols
        assert acct.client.price_calls
        assert sorted(acct.client.price_calls[0]) == ["000660", "005930"]

        before = len(acct.client.price_calls)
        await lease.close()
        # after relaxing, polls stop growing
        await asyncio.sleep(0.1)
        after = len(acct.client.price_calls)
        # allow at most the in-flight poll to land
        assert after - before <= 1


async def test_subscriber_receives_fill_and_finalized_deltas():
    """Regression (F1): FillAdded/OrderFinalized are delta-stream facts (DESIGN §4.4)
    that a snapshot diff destroys; they MUST reach subscribers, not just bump seq."""
    from tossinvest.state.core.driver import OpResult
    from tossinvest.state.core.event import FillAdded, OrderFinalized, Sequenced
    from tossinvest.state.runtime import _IngestResult

    acct = _FakeAccount()
    seen: list[Sequenced] = []

    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        h.subscribe(seen.append)

        # PENDING -> PARTIAL_FILLED (filled 3) -> FILLED (filled 10) via the pump.
        await h._shared.commands.put(
            _IngestResult(OpResult(order=_order("A", OrderStatus.PENDING)))
        )
        await h._shared.commands.put(
            _IngestResult(
                OpResult(order=_order("A", OrderStatus.PARTIAL_FILLED, filled="3"))
            )
        )
        await h._shared.commands.put(
            _IngestResult(
                OpResult(order=_order("A", OrderStatus.FILLED, filled="10"))
            )
        )

        def fills():
            return [s for s in seen if isinstance(s.event, FillAdded)]

        def finals():
            return [s for s in seen if isinstance(s.event, OrderFinalized)]

        ok = await _wait_for(lambda: len(fills()) >= 2 and len(finals()) >= 1)
        assert ok, [type(s.event).__name__ for s in seen]

        # Two distinct fills delivered as discrete deltas (3, then 7) — NOT collapsed.
        deltas = [s.event.delta for s in fills()]
        assert "3" in deltas and "7" in deltas
        # The finalize delta reached the subscriber too.
        final = finals()[0].event
        assert final.status == OrderStatus.FILLED
        # Every delivered event anchors to a real snapshot generation (DESIGN §4.4).
        for s in seen:
            assert s.seq >= 1


async def test_subscriber_gets_deltas_and_snapshot_is_latest():
    acct = _FakeAccount()
    acct._open = [_order("A", OrderStatus.PENDING)]
    seen: list[int] = []

    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        sub = h.subscribe(lambda sq: seen.append(sq.seq))
        # F6: hold a watch_orders lease so the demand-gated sweep runs and folds the
        # open order in (a subscriber alone does NOT force the sweep).
        async with h.watch_orders():
            ok = await _wait_for(lambda: len(seen) >= 1)
            assert ok
            # seq == snapshot.generation after the fold
            assert max(seen) == h.snapshot().generation
        sub.unsubscribe()


async def test_shutdown_emits_stopped_and_leaves_no_pending_task():
    acct = _FakeAccount()
    acct._open = [_order("A", OrderStatus.PENDING)]
    stopped: list[bool] = []

    # Capture the ambient task set BEFORE spawning the pump.
    before = asyncio.all_tasks()

    h = await StateHandle.spawn(acct, _FAST)  # type: ignore[arg-type]
    from tossinvest.state.core.event import Stopped

    h.subscribe(lambda sq: stopped.append(isinstance(sq.event, Stopped)))
    # F6: a watch_orders lease drives the demand-gated sweep so the order folds in.
    lease = h.watch_orders()
    await _wait_for(lambda: len(h.snapshot().orders) == 1)
    await lease.close()

    await h.shutdown()
    assert h.snapshot().stopped
    assert any(stopped)
    # the pump task is joined; no straggler children remain
    assert h._task is None
    assert not h._shared.children

    # Zero leaked tasks: nothing the pump created outlives shutdown. (The current
    # task — this coroutine — is the only addition vs. `before`.)
    current = asyncio.current_task()
    leaked = asyncio.all_tasks() - before - {current}
    leaked = {t for t in leaked if not t.done()}
    assert leaked == set(), f"leaked tasks after shutdown: {leaked!r}"


async def test_async_context_manager_shuts_down():
    acct = _FakeAccount()
    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        assert not h.snapshot().stopped
    assert h.snapshot().stopped


@pytest.mark.parametrize("n", [1])
async def test_watch_orders_lease(n: int):
    acct = _FakeAccount()
    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        async with h.watch_orders():
            await asyncio.sleep(0.05)
        # closing the lease must not crash the pump
        assert not h.snapshot().stopped


async def test_f6_idle_handle_does_no_sweeps_end_to_end():
    """F6: an idle handle (no orders, no watch_orders lease) issues ZERO OPEN sweeps
    even on a fast cadence — the order lane truly parks (DESIGN §4.6 Idle)."""
    acct = _FakeAccount()
    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        await asyncio.sleep(0.2)  # many cadence ticks at 20 ms
        assert acct.sweep_calls == 0
        assert not h.snapshot().orders


async def test_f6_lease_resumes_then_release_parks_end_to_end():
    """F6 (b)+(d): taking a watch_orders lease resumes the sweep; releasing the last
    lease (no tracked orders) parks it again — sweeps stop growing."""
    acct = _FakeAccount()
    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        lease = h.watch_orders()
        assert await _wait_for(lambda: acct.sweep_calls >= 2)
        await lease.close()
        await asyncio.sleep(0.05)  # let any in-flight sweep land
        settled = acct.sweep_calls
        await asyncio.sleep(0.15)  # several ticks with no demand
        # at most one in-flight sweep can have been outstanding at release time
        assert acct.sweep_calls - settled <= 1


async def test_f7_dropped_order_gets_terminal_capture_on_pump():
    """F7: a tracked working order that drops out of the OPEN sweep gets a per-id
    terminal GET_ORDER dispatched by the pump (drop diff computed on-pump)."""
    acct = _FakeAccount()
    acct._open = [_order("A", OrderStatus.PENDING)]
    acct._by_id["A"] = _order("A", OrderStatus.FILLED, filled="10")
    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        async with h.watch_orders():
            # First sweep observes A open.
            assert await _wait_for(lambda: len(h.snapshot().orders) == 1)
            # A drops out of the open page: the next sweep no longer lists it.
            acct._open = []
            # The pump computes the drop on-task and fires a terminal GET_ORDER for A.
            assert await _wait_for(lambda: "A" in acct.get_order_calls)
            assert await _wait_for(
                lambda: h.snapshot().closed_reason_of(Server(OrderId("A"))) is not None
            )
        from tossinvest.state.core.view import ClosedReason

        assert (
            h.snapshot().closed_reason_of(Server(OrderId("A")))
            == ClosedReason.FILLED
        )


async def test_shutdown_resolves_pending_refresh_future():
    """Regression (F3): a refresh() awaited concurrently with shutdown() must
    resolve-or-raise (never hang) even with an in-flight gated fetch."""
    acct = _FakeAccount()
    acct._open = [_order("A", OrderStatus.PENDING)]
    gate = asyncio.Event()
    orig = acct.get_orders

    async def _gated(*a, **k):
        await gate.wait()  # never released → the fetch is wedged in-flight
        return await orig(*a, **k)

    acct.get_orders = _gated  # type: ignore[assignment]

    h = await StateHandle.spawn(acct, _SLOW)  # type: ignore[arg-type]
    refresh_task = asyncio.create_task(h.refresh(RefreshTarget.open_orders()))
    await asyncio.sleep(0.05)  # let the refresh be admitted + dispatched (gated)

    await h.shutdown()  # gate NEVER released

    # The refresh future must resolve-or-raise within the timeout, never hang.
    with pytest.raises(RuntimeError):
        await asyncio.wait_for(refresh_task, timeout=2.0)


async def test_shutdown_resolves_pending_submit_token():
    """Regression (F3): a SubmitToken.resolved() awaited across shutdown() with an
    in-flight gated create must resolve-or-raise, never hang the caller forever."""
    acct = _FakeAccount()
    gate = asyncio.Event()
    acct.create_resp = OrderResponse.model_validate(
        {"orderId": "SVR-1", "clientOrderId": None}
    )

    async def _gated_create(req):
        await gate.wait()  # never released → the create is wedged in-flight
        assert acct.create_resp is not None
        return acct.create_resp

    acct.create_order = _gated_create  # type: ignore[assignment]

    h = await StateHandle.spawn(acct, _SLOW)  # type: ignore[arg-type]
    from tossinvest.model.scalar import Dec

    req = OrderCreateRequest.limit("005930", "BUY", 10, Dec("70000"))
    token = await h.create_order(req)
    resolve_task = asyncio.create_task(token.resolved())
    await asyncio.sleep(0.05)  # let the create be dispatched (gated)

    await h.shutdown()  # gate NEVER released

    with pytest.raises(RuntimeError):
        await asyncio.wait_for(resolve_task, timeout=2.0)


async def test_f6r1_cancel_untracked_id_recovers_after_transient_get_order():
    """F6R-1: cancel_order on an id ABSENT from state with NO watch_orders lease must
    still reconcile to terminal even when the op's single get_order fails transiently.

    The op now holds an order-lane demand lease for its duration, so the F6
    demand-gated OPEN sweep keeps running: it lists the (externally-known) order,
    mints the Server-keyed row, then — when the order drops out of the open page —
    fires its terminal GET_ORDER. Without the lease the lane would park (no row, no
    lease => zero demand) and the order would silently vanish.
    """
    from tossinvest.state.core.view import ClosedReason

    acct = _FakeAccount()
    # "X" is externally known: it appears in the OPEN page but was never tracked by us
    # (no create/seed, no watch_orders lease, no prior observation).
    acct._open = [_order("X", OrderStatus.PENDING)]
    acct._by_id["X"] = _order("X", OrderStatus.CANCELED, filled="0")

    fail_once = {"n": 1}

    async def _cancel(order_id):
        from tossinvest.model.order import OrderOperationResponse

        return OrderOperationResponse.model_validate({"orderId": "OP-X"})

    async def _get_order(order_id):
        acct.get_order_calls.append(str(order_id))
        if fail_once["n"] > 0:
            fail_once["n"] -= 1
            raise RuntimeError("transient get_order failure")
        return acct._by_id[str(order_id)]

    acct.cancel_order = _cancel  # type: ignore[assignment]
    acct.get_order = _get_order  # type: ignore[assignment]

    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        # Cancel an id we have NEVER seen and hold no lease for. The op's terminal
        # get_order raises (transient); the op-held order-lane lease keeps the sweep
        # alive so the sweep lists "X" and mints the row.
        await h.cancel_order("X")
        assert await _wait_for(lambda: Server(OrderId("X")) in h.snapshot().orders)
        # The order then drops out of the open page → terminal capture get_order, which
        # now succeeds → the order reaches its true terminal state in the snapshot.
        acct._open = []
        assert await _wait_for(
            lambda: h.snapshot().closed_reason_of(Server(OrderId("X"))) is not None
        )
        assert (
            h.snapshot().closed_reason_of(Server(OrderId("X")))
            == ClosedReason.CANCELED
        )
        # The first get_order really did fail (proving the recovery path was exercised).
        assert len(acct.get_order_calls) >= 2


async def test_f6r1_op_lease_parks_lane_after_op_resolves():
    """F6R-1: the per-op order-lane lease must be RELEASED exactly once when the op
    resolves, so a handle with no other demand parks the order lane again (no leak)."""
    acct = _FakeAccount()
    acct._open = [_order("Y", OrderStatus.PENDING)]
    acct._by_id["Y"] = _order("Y", OrderStatus.CANCELED, filled="0")

    async def _cancel(order_id):
        from tossinvest.model.order import OrderOperationResponse

        return OrderOperationResponse.model_validate({"orderId": "OP-Y"})

    acct.cancel_order = _cancel  # type: ignore[assignment]

    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        await h.cancel_order("Y")
        # The op's lease keeps the lane awake long enough to observe + terminalize Y.
        assert await _wait_for(
            lambda: h.snapshot().closed_reason_of(Server(OrderId("Y"))) is not None
        )
        # Once Y is terminal it leaves open_server_ids(); with the op lease released and
        # no watch_orders lease, the order lane parks: sweeps stop growing.
        await asyncio.sleep(0.05)  # let any in-flight sweep land
        settled = acct.sweep_calls
        await asyncio.sleep(0.15)  # several cadence ticks with no demand
        assert acct.sweep_calls - settled <= 1
        # The op lease was released exactly once (demand back to zero).
        assert h._driver._orders_demand == 0
