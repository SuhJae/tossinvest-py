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

    # ── orders ──
    async def get_orders(
        self, filter: LifecycleGroup = LifecycleGroup.OPEN, **kw
    ) -> PaginatedOrderResponse:
        return PaginatedOrderResponse.model_validate(
            {
                "orders": [o.model_dump(by_alias=True, mode="json") for o in self._open],
                "hasNext": False,
                "nextCursor": None,
            }
        )

    async def get_order(self, order_id) -> Order:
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


async def test_subscriber_gets_deltas_and_snapshot_is_latest():
    acct = _FakeAccount()
    acct._open = [_order("A", OrderStatus.PENDING)]
    seen: list[int] = []

    async with await StateHandle.spawn(acct, _FAST) as h:  # type: ignore[arg-type]
        sub = h.subscribe(lambda sq: seen.append(sq.seq))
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
    await _wait_for(lambda: len(h.snapshot().orders) == 1)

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
