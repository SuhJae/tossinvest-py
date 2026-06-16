"""L5 control-plane tests: on-demand refresh (fold-time + coalescing), the budget
clamp, cross-resource invalidation (coalesce + demand-gate), and the post-mutation
auto-kick. No network — a fake AccountClient + a deterministic TestClock.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from tossinvest.model.account import HoldingsOverview
from tossinvest.model.enums import LifecycleGroup, OrderStatus
from tossinvest.model.order import (
    Order,
    OrderCreateRequest,
    OrderResponse,
    PaginatedOrderResponse,
)
from tossinvest.model.scalar import Dec
from tossinvest.rate import RateLimiterRegistry
from tossinvest.state.control import (
    HARD_MIN,
    CadenceHint,
    Lane,
    RefreshTarget,
    apply_clamp,
    clamp_floor,
)
from tossinvest.state.core.invalidate import BuyingPower, DefaultRules, DirtySet, Holdings
from tossinvest.state.core.schedule import SchedulerConfig
from tossinvest.state.runtime import StateHandle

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


def _holdings() -> HoldingsOverview:
    """A valid empty-portfolio overview (krw "0", no usd bucket, no items)."""
    return HoldingsOverview.model_validate(
        {
            "totalPurchaseAmount": {"krw": "0"},
            "marketValue": {"amount": {"krw": "0"}, "amountAfterCost": {"krw": "0"}},
            "profitLoss": {
                "amount": {"krw": "0"},
                "amountAfterCost": {"krw": "0"},
                "rate": "0",
                "rateAfterCost": "0",
            },
            "dailyProfitLoss": {"amount": {"krw": "0"}, "rate": "0"},
            "items": [],
        }
    )


class _FakeClient:
    def __init__(self) -> None:
        self.rate_limiters = RateLimiterRegistry()

    async def prices(self, symbols):  # pragma: no cover - not used here
        return []

    async def orderbook(self, symbol):  # pragma: no cover - not used here
        raise NotImplementedError


class _FakeAccount:
    """Mirrors the AccountClient surface the pump touches; counts calls."""

    def __init__(self) -> None:
        self.client = _FakeClient()
        self._open: list[Order] = []
        self._by_id: dict[str, Order] = {}
        self.create_resp: OrderResponse | None = None
        self.holdings_calls = 0
        self.sweep_calls = 0
        self.get_order_calls: list[str] = []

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

    async def cancel_order(self, order_id):  # pragma: no cover - not used here
        from tossinvest.model.order import OrderOperationResponse

        return OrderOperationResponse.model_validate({"orderId": "OP-1"})

    async def holdings(self, symbol: str | None = None) -> HoldingsOverview:
        self.holdings_calls += 1
        return _holdings()


_FAST = SchedulerConfig(hot=0.02, working=0.02, idle=0.02, jitter_ratio=0.0)
# Slow config so the periodic sweep never fires during a unit test → fetch counts
# attribute solely to the control path under test.
_SLOW = SchedulerConfig(hot=50.0, working=50.0, idle=50.0, jitter_ratio=0.0)


async def _wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.005)
    return predicate()


# ── 5.1 on-demand refresh: fold-time seq + coalescing ─────────────────────────


async def test_refresh_resolves_at_post_fold_seq():
    acct = _FakeAccount()
    acct._open = [_order("A", OrderStatus.PENDING)]
    async with await StateHandle.spawn(acct, _SLOW) as h:  # type: ignore[arg-type]
        outcome = await h.refresh(RefreshTarget.open_orders())
        # seq is tied to the snapshot generation AFTER the data folded in.
        assert outcome.seq == h.snapshot().generation
        assert outcome.seq >= 1
        assert not outcome.coalesced
        assert len(h.snapshot().orders) == 1
        assert any(leg.kind == "orders" for leg in outcome.legs)


async def test_two_concurrent_refreshes_coalesce_to_one_fetch():
    acct = _FakeAccount()
    acct._open = [_order("A", OrderStatus.PENDING)]

    # Gate the sweep so both refresh commands are admitted before the fetch returns;
    # that is exactly the in-flight window coalescing must catch.
    gate = asyncio.Event()
    orig = acct.get_orders

    async def _gated(*a, **k):
        await gate.wait()
        return await orig(*a, **k)

    acct.get_orders = _gated  # type: ignore[assignment]

    async with await StateHandle.spawn(acct, _SLOW) as h:  # type: ignore[arg-type]
        t1 = asyncio.create_task(h.refresh(RefreshTarget.open_orders()))
        t2 = asyncio.create_task(h.refresh(RefreshTarget.open_orders()))
        # Let both refresh commands be admitted by the pump (one in-flight fetch).
        await asyncio.sleep(0.05)
        gate.set()
        o1, o2 = await asyncio.gather(t1, t2)

        # ONE fetch, BOTH futures fired, on the SAME folded seq.
        assert acct.sweep_calls == 1
        assert o1.seq == o2.seq == h.snapshot().generation
        # exactly one of them is the originator; the other coalesced.
        assert {o1.coalesced, o2.coalesced} == {False, True}


# ── 5.2 cadence clamp: a too-fast floor relaxes to the budget-feasible value ───


def test_clamp_floor_relaxes_too_fast_request_to_budget():
    # ORDER_HISTORY=5 TPS, 4 open items, default headroom 0.5, other demand 0.
    # avail = 5 - 0 - 0.5 = 4.5 ; min_interval = 4 / 4.5 ≈ 0.889 s.
    applied = clamp_floor(
        0.05, items_in_group=4, effective_tps=5.0, other_lane_demand=0.0
    )
    assert applied > 0.05  # the 50ms request was infeasible → relaxed up
    assert abs(applied - (4 / 4.5)) < 1e-9


def test_clamp_floor_never_below_hard_min():
    # A trivially-feasible request still cannot dip below HARD_MIN.
    applied = clamp_floor(0.0, items_in_group=1, effective_tps=10.0)
    assert applied >= HARD_MIN


def test_reconfigure_returns_clamped_applied_config():
    acct = _FakeAccount()
    # 4 open orders so the order lane has real budget pressure.
    acct._open = [_order(f"O{i}", OrderStatus.PENDING) for i in range(4)]

    async def _run():
        async with await StateHandle.spawn(acct, _SLOW) as h:  # type: ignore[arg-type]
            # populate the open set so the clamp sees items_in_group=4
            await h.refresh(RefreshTarget.open_orders())
            applied = h.reconfigure(SchedulerConfig(hot=0.05, working=1.0, idle=5.0))
            assert applied.was_clamped
            assert Lane.ORDERS in applied.clamped
            # the as-applied hot floor was raised above the requested 50ms.
            assert applied.config.hot > 0.05
            assert applied.requested.hot == 0.05

    asyncio.run(_run())


def test_apply_clamp_passthrough_when_feasible():
    # A feasible 2s floor with a fat budget passes through unclamped.
    applied = apply_clamp(
        SchedulerConfig(hot=2.0), effective_tps_order=10.0, open_items=1
    )
    assert not applied.was_clamped
    assert abs(applied.config.hot - 2.0) < 1e-9


def test_cadence_hint_fastest_wins():
    assert CadenceHint.fastest([]) == 0.0
    assert CadenceHint.fastest(
        [CadenceHint(floor=2.0), CadenceHint(floor=0.2)]
    ) == 0.2
    # the hint feeds the clamp as the requested floor (smaller of config/hint).
    applied = apply_clamp(
        SchedulerConfig(hot=2.0),
        effective_tps_order=10.0,
        open_items=1,
        order_floor_hint=0.2,
    )
    # 1 item / (10 - 0.5) ≈ 0.105 s < 0.2 → the 0.2 hint wins, passes through.
    assert abs(applied.config.hot - 0.2) < 1e-9
    assert not applied.was_clamped


# ── 5.4 cross-resource invalidation: coalesce + demand-gate ───────────────────


def test_fill_burst_marks_holdings_once_pure():
    ds = DirtySet(DefaultRules())
    from tossinvest.state.core.event import FillAdded
    from tossinvest.state.core.view import Server

    key = Server(order_id="A")  # type: ignore[arg-type]
    for i in range(10):
        ds.mark(FillAdded(key=key, delta="1", cumulative=str(i + 1)))
    # 10 fills coalesce into a single Holdings entry (+ BuyingPower).
    assert Holdings() in ds
    assert BuyingPower() in ds
    # demand-gate: nobody leased → drain yields nothing, stays parked.
    assert ds.drain(set()) == set()
    assert Holdings() in ds
    # a single lease redeems exactly once.
    redeemed = ds.drain({Holdings()})
    assert redeemed == {Holdings()}
    assert Holdings() not in ds


async def test_fill_burst_leased_holdings_triggers_one_refetch():
    acct = _FakeAccount()
    # ten distinct fill observations on one order, all FILLED-bearing partials.
    async with await StateHandle.spawn(acct, _SLOW) as h:  # type: ignore[arg-type]
        from tossinvest.state.core.driver import OpResult
        from tossinvest.state.runtime import _IngestResult

        # Lease holdings so the dirty Holdings resource is demand-gated open. The lease
        # seeds one initial fetch; let it settle and reset the counter so we measure
        # the BURST in isolation.
        h._driver.lease_holdings()
        h._wake()
        assert await _wait_for(lambda: acct.holdings_calls >= 1)
        await asyncio.sleep(0.05)
        acct.holdings_calls = 0

        # Drive a 10-fill burst through the driver's ingest funnel (one order, growing
        # cumulative filled quantity → 10 FillAdded facts → 10 Holdings marks).
        for i in range(1, 11):
            o = _order("A", OrderStatus.PARTIAL_FILLED, qty="10", filled=str(i))
            await h._shared.commands.put(_IngestResult(OpResult(order=o)))
        # Wait for the burst to fold and the coalesced Holdings refetch to fire ONCE.
        ok = await _wait_for(lambda: acct.holdings_calls >= 1)
        assert ok
        await asyncio.sleep(0.05)
        # Coalesced: the 10-fill burst yields exactly one holdings refetch.
        assert acct.holdings_calls == 1


async def test_unleased_stale_resource_triggers_zero_fetches():
    acct = _FakeAccount()
    async with await StateHandle.spawn(acct, _SLOW) as h:  # type: ignore[arg-type]
        # No holdings lease → Holdings stays dirty-but-parked, zero fetches.
        from tossinvest.state.core.driver import OpResult
        from tossinvest.state.runtime import _IngestResult

        for i in range(1, 11):
            o = _order("A", OrderStatus.PARTIAL_FILLED, qty="10", filled=str(i))
            await h._shared.commands.put(_IngestResult(OpResult(order=o)))
        await asyncio.sleep(0.1)
        assert acct.holdings_calls == 0
        # but the dirty bit is set, redeemable the instant a lease appears.
        assert Holdings() in h._driver.dirty


# ── 5.1 post-mutation auto-kick ───────────────────────────────────────────────


async def test_post_mutation_kick_repolls_order():
    acct = _FakeAccount()
    acct.create_resp = OrderResponse.model_validate(
        {"orderId": "SVR-1", "clientOrderId": None}
    )
    acct._by_id["SVR-1"] = _order("SVR-1", OrderStatus.PENDING)

    async with await StateHandle.spawn(acct, _SLOW) as h:  # type: ignore[arg-type]
        req = OrderCreateRequest.limit("005930", "BUY", 10, Dec("70000"))
        token = await h.create_order(req)
        sid = await asyncio.wait_for(token.resolved(), timeout=3.0)
        assert str(sid) == "SVR-1"
        # The kick urgently re-polls the just-confirmed order.
        ok = await _wait_for(lambda: "SVR-1" in acct.get_order_calls)
        assert ok
