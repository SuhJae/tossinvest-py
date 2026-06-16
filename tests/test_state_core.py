"""Pure replay tests for the L4 core — zero asyncio, zero network, zero clock.

The full reconciliation-quirk suite is exercised as ``apply``-replay over the
pure projection fold plus a direct drive of the sync :class:`StateDriver`. Every
FSM quirk from DESIGN §2/§4.7 has a named test here.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from tossinvest.model.enums import (
    Currency,
    OrderStatus,
    Side,
)
from tossinvest.model.newtype import OrderId
from tossinvest.model.order import Order
from tossinvest.state.core import (
    BuyingPower,
    Cadence,
    CancelRejectedReverted,
    Closed,
    ClosedReason,
    Closing,
    DirtySet,
    DropsResult,
    FillAdded,
    Holdings,
    Local,
    ObservedResult,
    OpAccepted,
    OpKind,
    OptimisticIntent,
    OrderConfirmed,
    OrderFinalized,
    OrderObserved,
    OrderSubmitted,
    Prices,
    ProjectedState,
    ReplacedLinked,
    Scheduler,
    SchedulerConfig,
    Sellable,
    Server,
    StateDriver,
    Stopped,
    SubmittingPending,
    SweepResult,
    UnknownStatus,
    Working,
    WorkKind,
    reconcile_cancel,
    reconcile_modify,
    reconcile_observed,
    reconcile_submit_result,
    tier_for,
)

# ── helpers ───────────────────────────────────────────────────────────────────

_TS = datetime(2026, 3, 28, 9, 30, tzinfo=timezone(__import__("datetime").timedelta(hours=9)))


def order(id_: str, status: OrderStatus, qty: str = "10", filled: str = "0") -> Order:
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


def replay(events: list) -> ProjectedState:
    s = ProjectedState()
    for e in events:
        s = s.apply(e)
    return s


# ── projection fold: fills, transitions, terminal latch ───────────────────────


def test_new_open_then_partial_then_filled():
    s = ProjectedState()
    s = s.apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    key = Server(OrderId("A"))
    assert isinstance(s.orders[key].lifecycle, Working)
    g1 = s.generation

    s = s.apply(OrderObserved(order=order("A", OrderStatus.PARTIAL_FILLED, filled="3")))
    assert s.orders[key].filled == "3"
    assert s.generation == g1 + 1

    s = s.apply(OrderObserved(order=order("A", OrderStatus.PARTIAL_FILLED, filled="5")))
    assert s.orders[key].filled == "5"

    s = s.apply(OrderObserved(order=order("A", OrderStatus.FILLED, filled="10")))
    assert s.orders[key].is_terminal()
    assert isinstance(s.orders[key].lifecycle, Closed)


def test_terminal_latch_ignores_late_snapshot():
    s = ProjectedState()
    s = s.apply(OrderObserved(order=order("A", OrderStatus.FILLED, filled="10")))
    gen0 = s.generation
    before = s
    # A stale sweep re-reports it as working — must be a no-op (same identity).
    s2 = s.apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    assert s2 is before
    assert s2.generation == gen0
    assert s2.orders[Server(OrderId("A"))].is_terminal()


def test_canceled_with_partial_fill_is_orthogonal():
    s = ProjectedState()
    s = s.apply(OrderObserved(order=order("A", OrderStatus.PARTIAL_FILLED, filled="3")))
    s = s.apply(OrderObserved(order=order("A", OrderStatus.CANCELED, filled="3")))
    key = Server(OrderId("A"))
    v = s.orders[key]
    assert v.is_terminal()
    assert v.has_fills()  # partial fill survives the cancel
    assert s.closed_reason_of(key) == ClosedReason.CANCELED


def test_duplicate_observation_is_noop():
    s = ProjectedState()
    s = s.apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    before = s
    s2 = s.apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    assert s2 is before
    assert s2.generation == before.generation


# ── optimistic Local -> Server rekey ──────────────────────────────────────────


def test_optimistic_submit_then_confirm_rekeys():
    s = ProjectedState()
    s = s.apply(
        OrderSubmitted(
            local_id=1,
            intent=OptimisticIntent(
                symbol="005930",
                side=Side.BUY,
                quantity="10",
                price="70000",
                currency=Currency.KRW,
            ),
        )
    )
    local = Local(1)
    assert isinstance(s.orders[local].lifecycle, SubmittingPending)
    assert s.orders[local].optimistic

    s = s.apply(OrderConfirmed(local_id=1, server_id=OrderId("A")))
    assert local not in s.orders
    server = Server(OrderId("A"))
    assert server in s.orders
    assert not s.orders[server].optimistic

    # A subsequent observe updates the now-server-keyed order in place.
    s = s.apply(OrderObserved(order=order("A", OrderStatus.FILLED, filled="10")))
    assert s.orders[server].is_terminal()
    assert len(s.orders) == 1  # no duplicate row


def test_confirm_collapses_when_sweep_arrived_first():
    s = ProjectedState()
    s = s.apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    s = s.apply(
        OrderSubmitted(
            local_id=1,
            intent=OptimisticIntent(
                symbol="005930",
                side=Side.BUY,
                quantity="10",
                price=None,
                currency=Currency.KRW,
            ),
        )
    )
    s = s.apply(OrderConfirmed(local_id=1, server_id=OrderId("A")))
    assert Local(1) not in s.orders
    assert len(s.orders) == 1


# ── *_REJECTED sibling + original reverts ──────────────────────────────────────


def test_cancel_rejected_sibling_is_separate_record():
    s = ProjectedState()
    s = s.apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    # The broker rejects a cancel: a separate sibling record (terminal) appears,
    # the original stays open.
    s = s.apply(OrderObserved(order=order("B", OrderStatus.CANCEL_REJECTED)))
    orig = Server(OrderId("A"))
    sib = Server(OrderId("B"))
    assert not s.orders[orig].is_terminal()  # original still open
    assert s.closed_reason_of(sib) == ClosedReason.OPERATION_REJECTED


def test_cancel_rejected_revert_clears_pending_op():
    """A cancel goes in (Closing), then the reject reverts the original to Working."""
    drv = StateDriver()
    drv.ingest(_observed(order("A", OrderStatus.PENDING)))
    drv.cancel(OrderId("A"))
    v = drv.snapshot().orders[Server(OrderId("A"))]
    assert isinstance(v.lifecycle, Closing)
    assert v.pending_op is not None and v.pending_op.kind == OpKind.CANCEL

    drv.apply_events([CancelRejectedReverted(server_id=OrderId("A"), sibling_id=OrderId("B"))])
    v2 = drv.snapshot().orders[Server(OrderId("A"))]
    assert isinstance(v2.lifecycle, Working)
    assert v2.pending_op is None
    assert OrderId("B") in v2.links.reject_siblings


# ── modify-accepted replacement linkage ────────────────────────────────────────


def test_modify_accepted_replacement_links_original_to_replacement():
    s = ProjectedState()
    s = s.apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    # The replacement appears under a new id; the original goes REPLACED.
    s = s.apply(OrderObserved(order=order("R", OrderStatus.PENDING)))
    s = s.apply(OrderObserved(order=order("A", OrderStatus.REPLACED)))
    s = s.apply(ReplacedLinked(original=OrderId("A"), replacement_id=OrderId("R")))

    orig = s.orders[Server(OrderId("A"))]
    repl = s.orders[Server(OrderId("R"))]
    assert orig.is_terminal()
    assert orig.links.replaced_by == OrderId("R")
    assert repl.links.replaces == OrderId("A")


# ── fill wins the race (PENDING_CANCEL -> FILLED) ──────────────────────────────


def test_fill_wins_race_pending_cancel_to_filled():
    drv = StateDriver()
    drv.ingest(_observed(order("A", OrderStatus.PENDING)))
    drv.cancel(OrderId("A"))
    assert isinstance(drv.snapshot().orders[Server(OrderId("A"))].lifecycle, Closing)
    # The fill beats the cancel: poll the original, it's FILLED.
    drv.ingest(_observed(order("A", OrderStatus.FILLED, filled="10")))
    v = drv.snapshot().orders[Server(OrderId("A"))]
    assert isinstance(v.lifecycle, Closed)
    assert v.lifecycle.reason == ClosedReason.FILLED
    # A late "already-canceled" observation is absorbed by the latch.
    before = drv.snapshot()
    drv.ingest(_observed(order("A", OrderStatus.CANCELED, filled="10")))
    assert drv.snapshot() is before


# ── stale / duplicate sweep no-op ──────────────────────────────────────────────


def test_stale_duplicate_sweep_is_noop():
    drv = StateDriver()
    drv.ingest(SweepResult(open_orders=[order("A", OrderStatus.PENDING)]))
    gen0 = drv.snapshot().generation
    # Identical sweep again: no spurious changes.
    applied = drv.ingest(SweepResult(open_orders=[order("A", OrderStatus.PENDING)]))
    assert applied == []
    assert drv.snapshot().generation == gen0


# ── unknown status kept polled ─────────────────────────────────────────────────


def test_unknown_status_tolerated_and_kept_open():
    s = ProjectedState()
    s = s.apply(OrderObserved(order=order("A", OrderStatus("PENDING_SETTLEMENT"))))
    key = Server(OrderId("A"))
    assert isinstance(s.orders[key].lifecycle, UnknownStatus)
    assert not s.orders[key].is_terminal()
    # Still in the open-id set (kept polled).
    assert OrderId("A") in s.open_server_ids()


# ── open_server_ids excludes terminal + optimistic ─────────────────────────────


def test_open_server_ids_excludes_terminal_and_optimistic():
    s = ProjectedState()
    s = s.apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    s = s.apply(OrderObserved(order=order("B", OrderStatus.FILLED, filled="10")))
    s = s.apply(
        OrderSubmitted(
            local_id=1,
            intent=OptimisticIntent(
                symbol="005930", side=Side.BUY, quantity="1", price=None, currency=Currency.KRW
            ),
        )
    )
    open_ids = s.open_server_ids()
    assert open_ids == {OrderId("A")}


# ── stopped latch ──────────────────────────────────────────────────────────────


def test_stop_is_idempotent():
    s = ProjectedState()
    s = s.apply(Stopped())
    assert s.stopped
    before = s
    s2 = s.apply(Stopped())
    assert s2 is before


# ── purity: apply never mutates its input ──────────────────────────────────────


def test_apply_is_pure_does_not_mutate_input():
    s0 = ProjectedState()
    s1 = s0.apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    assert s0.generation == 0
    assert s0.orders == {}
    assert s1.generation == 1
    assert s1.orders is not s0.orders


# ── DirtySet: coalesce + demand-gate ───────────────────────────────────────────


def test_dirty_set_coalesces_10_fills_to_one_holdings():
    ds = DirtySet()
    for _ in range(10):
        ds.mark(FillAdded(key=Server(OrderId("A")), delta="1", cumulative="1"))
    # Coalesced: Holdings + BuyingPower, one entry each.
    assert Holdings() in ds
    assert len(ds) == 2  # {Holdings, BuyingPower}
    redeem = ds.drain({Holdings(), BuyingPower()})
    assert redeem == {Holdings(), BuyingPower()}
    assert len(ds) == 0


def test_dirty_set_demand_gate_unleased_yields_zero():
    ds = DirtySet()
    ds.mark(OrderFinalized(key=Server(OrderId("A")), status=OrderStatus.FILLED))
    # Filled stales Holdings + BuyingPower, but nobody is leasing -> 0 redeemed.
    assert ds.drain(set()) == set()
    # The dirty entries stay marked until a lease appears.
    assert Holdings() in ds
    # Now lease Holdings only: just Holdings redeems; BuyingPower stays dirty.
    assert ds.drain({Holdings()}) == {Holdings()}
    assert BuyingPower() in ds


def test_dirty_set_sellable_is_symbol_scoped():
    ds = DirtySet()
    ds.mark(OrderObserved(order=order("A", OrderStatus.FILLED, filled="10")))
    leased = {Holdings(), BuyingPower(), Sellable(symbol="005930")}
    assert ds.drain(leased) == leased


# ── driver: cross-resource invalidation produces work (demand-gated) ───────────


def test_driver_fill_marks_holdings_only_when_leased():
    drv = StateDriver()
    drv.ingest(_observed(order("A", OrderStatus.PENDING)))
    # Fill it — without a holdings lease, poll() emits no holdings work.
    drv.ingest(_observed(order("A", OrderStatus.PARTIAL_FILLED, filled="3")))
    due = drv.poll(now=0.0)
    assert all(w.kind != WorkKind.HOLDINGS for w in due.work_items)

    # Lease holdings, fill more, poll again -> holdings refetch appears.
    drv.lease_holdings()
    drv.ingest(_observed(order("A", OrderStatus.PARTIAL_FILLED, filled="5")))
    due2 = drv.poll(now=0.0)
    assert any(w.kind == WorkKind.HOLDINGS for w in due2.work_items)


def test_driver_failed_dirty_fetch_does_not_wedge_inflight():
    """Regression (F2): a transient dirty-fetch failure must NOT pin the resource in
    _inflight_dirty forever. Clearing the inflight reservation re-arms re-fetch."""
    drv = StateDriver()
    drv.ingest(_observed(order("A", OrderStatus.PENDING)))
    drv.lease_holdings()  # seeds an initial Holdings dirty mark

    # Poll drains Holdings out of the dirty set and INTO _inflight_dirty.
    due1 = drv.poll(now=0.0)
    assert any(w.kind == WorkKind.HOLDINGS for w in due1.work_items)
    assert Holdings() in drv._inflight_dirty
    assert Holdings() not in drv.dirty  # drain cleared the dirty mark

    # Simulate the fetch FAILING: no HoldingsResult ingested, so the .discard never
    # runs. Without the fix, Holdings stays in _inflight_dirty forever and the next
    # poll subtracts it out of leased_available, never re-emitting a HOLDINGS item.
    due_wedged = drv.poll(now=0.0)
    assert all(w.kind != WorkKind.HOLDINGS for w in due_wedged.work_items)

    # The pump's failure path clears the inflight reservation (and re-marks dirty).
    drv.clear_inflight_dirty({Holdings()}, remark=True)
    assert Holdings() not in drv._inflight_dirty
    assert Holdings() in drv.dirty

    # The next eligible poll re-emits the HOLDINGS work item (no longer wedged).
    due2 = drv.poll(now=0.0)
    assert any(w.kind == WorkKind.HOLDINGS for w in due2.work_items)
    assert Holdings() in drv._inflight_dirty


def test_driver_price_lease_drives_batched_prices():
    clock = _Clock()
    drv = StateDriver(clock=clock, rng=lambda: 0.0)
    drv.lease_prices(["005930", "AAPL"])
    # First poll arms the schedule; advance past the deadline to be "due".
    drv.poll(now=clock.t)
    clock.t = drv.scheduler.deadline + 1.0
    due = drv.poll(now=clock.t)
    price_work = [w for w in due.work_items if w.kind == WorkKind.PRICES]
    assert len(price_work) == 1  # N symbols coalesce into ONE poll
    assert set(price_work[0].symbols) == {"005930", "AAPL"}


# ── F6: demand-gate the OPEN sweep so an idle handle truly parks ───────────────


def _poll_due(drv: StateDriver, clock: _Clock):
    """Arm + step past the deadline and return the Due of a now-due poll."""
    drv.poll(now=clock.t)
    clock.t = drv.scheduler.deadline + 1.0
    return drv.poll(now=clock.t)


def test_f6_idle_handle_emits_no_open_sweep_over_several_polls():
    """(a) No tracked orders + no watch_orders lease -> ZERO sweeps, ever."""
    clock = _Clock()
    drv = StateDriver(clock=clock, rng=lambda: 0.0)
    for _ in range(5):
        due = _poll_due(drv, clock)
        assert all(w.kind != WorkKind.OPEN_SWEEP for w in due.work_items)
    # A bare subscriber-equivalent (no lease, no orders) still parks the order lane.
    assert not drv._order_lane_demand()


def test_f6_watch_orders_lease_resumes_the_sweep():
    """(b) Taking a watch_orders lease expresses demand -> the sweep resumes."""
    clock = _Clock()
    drv = StateDriver(clock=clock, rng=lambda: 0.0)
    # Parked first.
    assert all(w.kind != WorkKind.OPEN_SWEEP for w in _poll_due(drv, clock).work_items)
    # Lease the order lane awake (demand to discover externally-created orders).
    drv.lease_orders()
    due = _poll_due(drv, clock)
    assert any(w.kind == WorkKind.OPEN_SWEEP for w in due.work_items)


def test_f6_tracked_working_order_is_swept_to_terminal_with_no_lease():
    """(c) A created/seeded working order keeps the sweep alive (no lease held)."""
    clock = _Clock()
    drv = StateDriver(clock=clock, rng=lambda: 0.0)
    # Seed a working order (as create_order/seed_orders would) — NO lease.
    drv.ingest(SweepResult(open_orders=[order("A", OrderStatus.PENDING)]))
    assert drv._orders_demand == 0  # no lease held
    # The tracked non-terminal order alone is demand: the sweep keeps firing.
    due = _poll_due(drv, clock)
    assert any(w.kind == WorkKind.OPEN_SWEEP for w in due.work_items)
    # Drive it to terminal: once it latches Closed it leaves open_server_ids and the
    # sweep parks (eventual-correctness preserved — we follow it to terminal first).
    drv.ingest(SweepResult(open_orders=[order("A", OrderStatus.FILLED, filled="10")]))
    assert drv.snapshot().open_server_ids() == set()
    due2 = _poll_due(drv, clock)
    assert all(w.kind != WorkKind.OPEN_SWEEP for w in due2.work_items)


def test_f6_releasing_last_lease_with_no_orders_parks_again():
    """(d) Releasing the last lease with no tracked orders parks the lane again."""
    clock = _Clock()
    drv = StateDriver(clock=clock, rng=lambda: 0.0)
    drv.lease_orders()
    assert any(
        w.kind == WorkKind.OPEN_SWEEP for w in _poll_due(drv, clock).work_items
    )
    drv.release_orders()
    assert drv._orders_demand == 0
    due = _poll_due(drv, clock)
    assert all(w.kind != WorkKind.OPEN_SWEEP for w in due.work_items)


def test_f6_stopped_reports_stopped_and_parks():
    """A stopped driver reports STOPPED and emits no sweep regardless of demand."""
    clock = _Clock()
    drv = StateDriver(clock=clock, rng=lambda: 0.0)
    drv.lease_orders()  # even with demand...
    drv.stop()
    due = _poll_due(drv, clock)
    assert drv.scheduler.tier == Cadence.STOPPED
    assert due.work_items == []


# ── F7: sweep drop-diff computed ON the pump, post-ingest ──────────────────────


def test_f7_drops_computed_from_post_ingest_state_via_take_sweep_drops():
    """The drop set is computed inside ingest against the authoritative post-fold
    state and surfaced via take_sweep_drops — not read off-pump."""
    drv = StateDriver()
    drv.ingest(SweepResult(open_orders=[order("A", OrderStatus.PENDING),
                                        order("B", OrderStatus.PENDING)]))
    # The first sweep saw two NEW open ids; neither dropped (nothing was open before
    # WITHIN this same sweep's prior state -> both are drops? No: prior state had A,B
    # already absent, so the first sweep's "prior open" is empty -> no drops).
    assert drv.take_sweep_drops() == set()
    # take is destructive: a second take is empty.
    assert drv.take_sweep_drops() == set()

    # Next sweep omits B: B is the ONLY drop, computed from the post-ingest state.
    drv.ingest(SweepResult(open_orders=[order("A", OrderStatus.PENDING)]))
    assert drv.take_sweep_drops() == {OrderId("B")}


def test_f7_interleaved_sweeps_cannot_misclassify_a_drop():
    """Two interleaved sweeps fold in order on the pump; each drop set reflects the
    state AS OF that sweep's fold, so a transient absence is not misclassified."""
    drv = StateDriver()
    # Establish A, B, C open.
    drv.ingest(SweepResult(open_orders=[order("A", OrderStatus.PENDING),
                                        order("B", OrderStatus.PENDING),
                                        order("C", OrderStatus.PENDING)]))
    drv.take_sweep_drops()

    # Sweep #1 (stale page, omits C). Folds first -> C is its drop.
    drv.ingest(SweepResult(open_orders=[order("A", OrderStatus.PENDING),
                                        order("B", OrderStatus.PENDING)]))
    assert drv.take_sweep_drops() == {OrderId("C")}

    # Sweep #2 (fresher, C back + B gone). Folds next -> B is its drop; C, having been
    # re-observed open, is NOT a drop here. The post-ingest state drives each diff.
    drv.ingest(SweepResult(open_orders=[order("A", OrderStatus.PENDING),
                                        order("C", OrderStatus.PENDING)]))
    assert drv.take_sweep_drops() == {OrderId("B")}
    # C is open again (re-observed), not wedged terminal.
    assert OrderId("C") in drv.snapshot().open_server_ids()


# ── scheduler: cadence tiers ───────────────────────────────────────────────────


def test_cadence_tiers():
    s = ProjectedState()
    assert tier_for(s) == Cadence.IDLE

    s = s.apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    assert tier_for(s) == Cadence.WORKING

    # A mid-op order is Hot.
    drv = StateDriver()
    drv.ingest(_observed(order("A", OrderStatus.PENDING)))
    drv.cancel(OrderId("A"))
    assert tier_for(drv.snapshot()) == Cadence.HOT

    # A partial fill is also Hot.
    s2 = ProjectedState().apply(
        OrderObserved(order=order("A", OrderStatus.PARTIAL_FILLED, filled="3"))
    )
    assert tier_for(s2) == Cadence.HOT


def test_scheduler_jitter_is_deterministic_via_injected_rng():
    cfg = SchedulerConfig(working=1.0, jitter_ratio=0.1)
    clock = _Clock()
    sched = Scheduler(config=cfg, clock=lambda: clock.t, rng=lambda: 0.5)
    s = ProjectedState().apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    deadline = sched.plan(s)
    # working=1.0, jitter 0.5 * 0.1 -> interval * 1.05 = 1.05
    assert deadline == pytest.approx(1.05)


def test_scheduler_min_interval_floor_respected():
    cfg = SchedulerConfig(hot=0.4, jitter_ratio=0.0)
    sched = Scheduler(config=cfg, clock=lambda: 0.0, rng=lambda: 0.0)
    s = ProjectedState().apply(
        OrderObserved(order=order("A", OrderStatus.PARTIAL_FILLED, filled="3"))
    )
    # A rate budget that demands a 2.0s floor must override the 0.4s hot base.
    sched.plan(s, min_interval=2.0)
    assert sched.interval >= 2.0


# ── reconcile produces the right events (unit) ─────────────────────────────────


def test_reconcile_observed_mints_fill_and_finalized():
    s = ProjectedState().apply(
        OrderObserved(order=order("A", OrderStatus.PARTIAL_FILLED, filled="3"))
    )
    events = reconcile_observed(s, order("A", OrderStatus.FILLED, filled="10"))
    kinds = [type(e).__name__ for e in events]
    assert "FillAdded" in kinds
    assert "OrderObserved" in kinds
    assert "OrderFinalized" in kinds
    # FillAdded delta is the increment only.
    fa = next(e for e in events if isinstance(e, FillAdded))
    assert fa.delta == "7"
    assert fa.cumulative == "10"


def test_reconcile_observed_terminal_latch_yields_nothing():
    s = ProjectedState().apply(OrderObserved(order=order("A", OrderStatus.FILLED, filled="10")))
    assert reconcile_observed(s, order("A", OrderStatus.PENDING)) == []


def test_reconcile_cancel_mints_op_submitted():
    events = reconcile_cancel(OrderId("A"))
    assert len(events) == 1
    assert type(events[0]).__name__ == "OpSubmitted"


def test_reconcile_modify_mints_op_submitted_modify():
    events = reconcile_modify(OrderId("A"))
    assert len(events) == 1
    assert type(events[0]).__name__ == "OpSubmitted"
    assert events[0].kind.value == "MODIFY"


# ── cancel-rejected revert: the FULL sequence (Working -> Closing -> Working) ──
#
# DESIGN §4.7: op-id resolves CANCEL_REJECTED; attach as sibling; the ROOT is
# NEVER finalized; the cancel hint is cleared; the root returns to Working.


def test_cancel_rejected_revert_root_never_finalized():
    drv = StateDriver()
    drv.ingest(_observed(order("A", OrderStatus.PENDING)))
    root = Server(OrderId("A"))

    # Cancel goes in -> the root shows a Closing (cancel) spinner.
    drv.cancel(OrderId("A"))
    v1 = drv.snapshot().orders[root]
    assert isinstance(v1.lifecycle, Closing)
    assert v1.lifecycle.kind == OpKind.CANCEL
    assert v1.pending_op is not None

    # The op-id resolves as a SEPARATE terminal CANCEL_REJECTED sibling record.
    drv.ingest(_observed(order("B", OrderStatus.CANCEL_REJECTED)))
    sib = Server(OrderId("B"))
    assert drv.snapshot().closed_reason_of(sib) == ClosedReason.OPERATION_REJECTED
    # The root is NOT touched by the sibling: still has its cancel spinner, never closed.
    assert not drv.snapshot().orders[root].is_terminal()

    # The reject reverts the root: pending op cleared, back to Working, sibling linked.
    drv.apply_events(
        [CancelRejectedReverted(server_id=OrderId("A"), sibling_id=OrderId("B"))]
    )
    v2 = drv.snapshot().orders[root]
    assert isinstance(v2.lifecycle, Working)  # back to Working
    assert v2.pending_op is None  # cancel cleared
    assert not v2.is_terminal()  # root NEVER finalized
    assert OrderId("B") in v2.links.reject_siblings  # sibling attached

    # A subsequent OPEN-sweep observation of the root still works (not wedged).
    applied = drv.ingest(_observed(order("A", OrderStatus.PARTIAL_FILLED, filled="2")))
    assert applied  # the root keeps reconciling normally
    assert drv.snapshot().orders[root].filled == "2"


def test_cancel_rejected_revert_is_noop_on_terminal_root():
    # If the root already finalized (fill won), the revert must NOT resurrect it.
    drv = StateDriver()
    drv.ingest(_observed(order("A", OrderStatus.PENDING)))
    drv.ingest(_observed(order("A", OrderStatus.FILLED, filled="10")))
    before = drv.snapshot()
    drv.apply_events(
        [CancelRejectedReverted(server_id=OrderId("A"), sibling_id=OrderId("B"))]
    )
    assert drv.snapshot() is before  # latched terminal absorbs the revert


# ── modify-accepted replacement: finalize root Closed{Replaced}, promote repl ──


def test_modify_accepted_finalizes_root_and_promotes_replacement():
    drv = StateDriver()
    drv.ingest(_observed(order("A", OrderStatus.PENDING)))
    root = Server(OrderId("A"))

    # Modify in flight -> root shows a Closing (modify) spinner.
    drv.modify(OrderId("A"))
    assert isinstance(drv.snapshot().orders[root].lifecycle, Closing)
    assert drv.snapshot().orders[root].lifecycle.kind == OpKind.MODIFY

    # The replacement appears under a NEW id and the root goes REPLACED.
    drv.ingest(_observed(order("R", OrderStatus.PENDING)))
    drv.ingest(_observed(order("A", OrderStatus.REPLACED)))
    drv.apply_events([ReplacedLinked(original=OrderId("A"), replacement_id=OrderId("R"))])

    repl = Server(OrderId("R"))
    s = drv.snapshot()
    # Root finalized Closed{Replaced}.
    assert isinstance(s.orders[root].lifecycle, Closed)
    assert s.orders[root].lifecycle.reason == ClosedReason.REPLACED
    assert s.orders[root].links.replaced_by == OrderId("R")
    # Replacement is its own working root that replaces=root.
    assert isinstance(s.orders[repl].lifecycle, Working)
    assert s.orders[repl].links.replaces == OrderId("A")
    # The replacement is the only open id now (root is terminal).
    assert s.open_server_ids() == {OrderId("R")}


# ── fill wins race: a late ALREADY-canceled terminal is absorbed by the latch ──


def test_fill_wins_race_then_late_terminal_absorbed():
    drv = StateDriver()
    drv.ingest(_observed(order("A", OrderStatus.PENDING)))
    drv.cancel(OrderId("A"))
    # PENDING_CANCEL -> FILLED: the fill wins; finalize Closed{Filled}, no flicker.
    drv.ingest(_observed(order("A", OrderStatus.FILLED, filled="10")))
    v = drv.snapshot().orders[Server(OrderId("A"))]
    assert isinstance(v.lifecycle, Closed)
    assert v.lifecycle.reason == ClosedReason.FILLED

    # A late, out-of-order CANCELED observation (the race-loser) is a no-op.
    before = drv.snapshot()
    applied = drv.ingest(_observed(order("A", OrderStatus.CANCELED, filled="10")))
    assert applied == []
    assert drv.snapshot() is before
    # And a duplicate FILLED is equally absorbed.
    assert drv.ingest(_observed(order("A", OrderStatus.FILLED, filled="10"))) == []


# ── stale / duplicate sweep: drop gated on prior-committed presence ────────────


def test_drop_gated_on_prior_committed_presence():
    drv = StateDriver()
    drv.ingest(SweepResult(open_orders=[order("A", OrderStatus.PENDING),
                                        order("B", OrderStatus.PENDING)]))
    # A sweep that omits B identifies B as the ONLY drop (A is still present).
    next_page = [order("A", OrderStatus.PENDING)]
    assert drv.compute_drops(next_page) == {OrderId("B")}
    drv.ingest(SweepResult(open_orders=next_page))

    # Drop-detection is gated on PRIOR-committed presence: a brand-new id seen
    # only in the sweep (never tracked open before) is never itself a drop — the
    # drop set is exactly the prior-open ids now absent (A and B), not C.
    drops_c = drv.compute_drops([order("C", OrderStatus.PENDING)])
    assert OrderId("C") not in drops_c
    assert drops_c == {OrderId("A"), OrderId("B")}

    # B stays a drop (still tracked open) until its terminal fetch resolves it —
    # dropping out of the sweep is the TRIGGER, not the latch.
    assert OrderId("B") in drv.compute_drops([order("A", OrderStatus.PENDING)])

    # The terminal-fetch of the dropped id latches it Closed; re-fetch is a no-op.
    drv.ingest(DropsResult(orders=[order("B", OrderStatus.CANCELED, filled="0")]))
    assert drv.snapshot().closed_reason_of(Server(OrderId("B"))) == ClosedReason.CANCELED
    before = drv.snapshot()
    drv.ingest(DropsResult(orders=[order("B", OrderStatus.CANCELED, filled="0")]))
    assert drv.snapshot() is before  # monotone guard makes re-apply a no-op
    # Now that B is terminal it stops being swept: no longer a drop, not open.
    assert OrderId("B") not in drv.snapshot().open_server_ids()
    assert drv.compute_drops([order("A", OrderStatus.PENDING)]) == set()


# ── unknown status: group()==None -> UnknownStatus, kept polled, no wedge ──────


def test_unknown_status_group_none_kept_polled_no_wedge():
    raw = OrderStatus("PENDING_SETTLEMENT")
    assert raw.group() is None  # the spec doesn't define it; don't guess
    assert not raw.is_terminal()

    drv = StateDriver()
    drv.ingest(_observed(order("A", raw)))
    key = Server(OrderId("A"))
    assert isinstance(drv.snapshot().orders[key].lifecycle, UnknownStatus)
    assert not drv.snapshot().orders[key].is_terminal()
    # Kept polled: it's in the open-id set, so the sweep keeps watching it.
    assert OrderId("A") in drv.snapshot().open_server_ids()

    # No wedge: a later real transition still reconciles in place.
    applied = drv.ingest(_observed(order("A", OrderStatus.FILLED, filled="10")))
    assert applied  # the poller never wedged
    assert drv.snapshot().orders[key].is_terminal()
    assert OrderId("A") not in drv.snapshot().open_server_ids()


# ── terminal monotone latch: late/dup terminal ignored; seq==generation held ──


def test_terminal_latch_late_and_duplicate_are_ignored_seq_equals_generation():
    s = ProjectedState()
    # Each change bumps generation by exactly one (seq == generation invariant).
    s = s.apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    assert s.generation == 1
    s = s.apply(OrderObserved(order=order("A", OrderStatus.PARTIAL_FILLED, filled="4")))
    assert s.generation == 2
    s = s.apply(OrderObserved(order=order("A", OrderStatus.FILLED, filled="10")))
    assert s.generation == 3
    latched = s

    # A late "working" snapshot is ignored: same identity, generation frozen.
    s = s.apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    assert s is latched
    assert s.generation == 3
    # A duplicate terminal snapshot is equally ignored.
    s = s.apply(OrderObserved(order=order("A", OrderStatus.FILLED, filled="10")))
    assert s is latched
    assert s.generation == 3
    # Even a different terminal (race-loser) cannot un-latch it.
    s = s.apply(OrderObserved(order=order("A", OrderStatus.CANCELED, filled="10")))
    assert s is latched
    assert s.orders[Server(OrderId("A"))].lifecycle.reason == ClosedReason.FILLED


# ── partial-fill orthogonal to status: CANCELED carrying fills (via PENDING_CANCEL) ──


def test_partial_fill_orthogonal_pending_cancel_then_canceled_keeps_fills():
    s = ProjectedState()
    # PENDING_CANCEL can itself carry partial fills (orthogonal to the op).
    s = s.apply(OrderObserved(order=order("A", OrderStatus.PENDING_CANCEL, filled="3")))
    key = Server(OrderId("A"))
    assert isinstance(s.orders[key].lifecycle, Closing)
    assert s.orders[key].has_fills()
    # Cancel completes: terminal CANCELED, but the 3 filled shares survive.
    s = s.apply(OrderObserved(order=order("A", OrderStatus.CANCELED, filled="3")))
    v = s.orders[key]
    assert v.is_terminal()
    assert v.has_fills()  # fills read from execution, never inferred from status
    assert v.filled == "3"
    assert s.closed_reason_of(key) == ClosedReason.CANCELED


# ── DirtySet: 10 fills coalesce to 1; demand-gate yields 0 fetch pressure ──────


def test_dirty_set_demand_gate_zero_fetch_pressure_through_driver():
    drv = StateDriver()
    drv.ingest(_observed(order("A", OrderStatus.PENDING)))
    # Ten incremental fills, none under a holdings lease.
    for n in range(1, 11):
        drv.ingest(_observed(order("A", OrderStatus.PARTIAL_FILLED, filled=str(n))))
    # No holdings lease -> the dirty Holdings stays parked: zero fetch pressure.
    due = drv.poll(now=0.0)
    assert all(w.kind != WorkKind.HOLDINGS for w in due.work_items)
    # The single coalesced dirty entry redeems exactly once when a lease appears.
    drv.lease_holdings()
    drv.ingest(_observed(order("A", OrderStatus.FILLED, filled="10")))
    holdings_work = [w for w in drv.poll(now=0.0).work_items if w.kind == WorkKind.HOLDINGS]
    assert len(holdings_work) == 1  # 10+ fills coalesced into one refetch


# ── cadence/schedule: all four tiers, deterministic via injected clock + rng ───


def test_cadence_all_tiers_deterministic():
    clk = _Clock()
    rng = lambda: 0.0  # noqa: E731  (deterministic jitter)

    # Idle: subscribers exist but no working orders (empty / all-terminal).
    idle = ProjectedState()
    assert tier_for(idle) == Cadence.IDLE
    idle = idle.apply(OrderObserved(order=order("Z", OrderStatus.FILLED, filled="10")))
    assert tier_for(idle) == Cadence.IDLE

    # Working: at least one open order, none mid-op, no partial fill.
    working = ProjectedState().apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    assert tier_for(working) == Cadence.WORKING

    # Hot: an op is in flight.
    drv = StateDriver(clock=clk, rng=rng)
    drv.ingest(_observed(order("A", OrderStatus.PENDING)))
    drv.cancel(OrderId("A"))
    assert tier_for(drv.snapshot()) == Cadence.HOT
    # Hot: a PARTIAL_FILLED order (still Working status, but polls Hot).
    hot2 = ProjectedState().apply(
        OrderObserved(order=order("A", OrderStatus.PARTIAL_FILLED, filled="3"))
    )
    assert tier_for(hot2) == Cadence.HOT
    # Hot: an optimistic submitting order.
    hot3 = ProjectedState().apply(
        OrderSubmitted(
            local_id=1,
            intent=OptimisticIntent(
                symbol="005930", side=Side.BUY, quantity="1", price=None,
                currency=Currency.KRW,
            ),
        )
    )
    assert tier_for(hot3) == Cadence.HOT

    # Stopped: parked after the reconciler stops.
    stopped = ProjectedState().apply(Stopped())
    assert tier_for(stopped) == Cadence.STOPPED

    # Deterministic deadlines: the tier base drives the (jitter-0) interval.
    cfg = SchedulerConfig(hot=0.4, working=1.0, idle=5.0, jitter_ratio=0.0,
                          aimd_decrease=0.5)
    sched = Scheduler(config=cfg, clock=lambda: clk.t, rng=rng)
    # First plan arms at the tier base exactly.
    sched.plan(working)
    assert sched.tier == Cadence.WORKING
    assert sched.interval == pytest.approx(1.0)
    assert sched.deadline == pytest.approx(clk.t + 1.0)  # jitter 0
    # Re-planning into Hot multiplicatively SNAPS the interval down toward the
    # faster base (one AIMD step): max(base=0.4, 1.0 * 0.5) == 0.5.
    sched.plan(hot2)
    assert sched.tier == Cadence.HOT
    assert sched.interval == pytest.approx(0.5)
    # A further Hot plan converges to the base floor: max(0.4, 0.5 * 0.5) == 0.4.
    sched.plan(hot2)
    assert sched.interval == pytest.approx(0.4)
    # Slowing into Idle clamps the interval up to (at least) the slow idle base.
    sched.plan(idle)
    assert sched.tier == Cadence.IDLE
    assert sched.interval == pytest.approx(cfg.idle)


def test_op_accepted_standalone_is_noop():
    # OpAccepted is a derived notification fact; applying it alone changes nothing.
    s = ProjectedState().apply(OrderObserved(order=order("A", OrderStatus.PENDING)))
    before = s
    s2 = s.apply(OpAccepted(server_id=OrderId("A"), op_id=OrderId("OP1"), kind=OpKind.CANCEL))
    assert s2 is before


def test_submit_failed_marks_local_row_rejected():
    from tossinvest.state.core import SubmitRejected

    drv = StateDriver()
    drv.submit(
        1,
        OptimisticIntent(
            symbol="005930", side=Side.BUY, quantity="10", price="70000",
            currency=Currency.KRW,
        ),
    )
    # The create call comes back as a failure (no server id).
    events = reconcile_submit_result(1, None, "opposite-pending-order-exists")
    drv.apply_events(events)
    v = drv.snapshot().orders[Local(1)]
    assert isinstance(v.lifecycle, SubmitRejected)
    assert v.lifecycle.message == "opposite-pending-order-exists"


# ── helpers ─────────────────────────────────────────────────────────────────


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def _observed(o: Order) -> ObservedResult:
    return ObservedResult(order=o)


def test_prices_resource_hashable_for_leased_set():
    # Prices(symbol) must be hashable so it sits in the leased set.
    assert Prices(symbol="X") in {Prices(symbol="X")}
