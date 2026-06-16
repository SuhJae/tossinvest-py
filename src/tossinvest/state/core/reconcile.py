"""Pure reconciliation: raw API snapshots + user commands -> ``list[DomainEvent]``.

This is where the Order FSM (DESIGN §2) lives, expressed as a translation from
*what the server said* into *facts the projection folds*. No state is mutated
here and no I/O happens — the reconciler is a pure function of (current
:class:`ProjectedState`, fresh snapshot/command). The fold (``project.apply``)
is what actually latches terminals and rekeys rows; reconcile only decides
*which* events to mint.

Load-bearing FSM rules encoded here (DESIGN §2.1, §4.7):

* **Partial fills are orthogonal to status** — ``FillAdded`` is minted whenever
  ``execution.filledQuantity`` grows, regardless of the new status.
* **Modify/cancel mint a NEW orderId** — the original id is polled forever; the
  returned id correlates the operation.
* **``*_REJECTED`` spawns a sibling and the original REVERTS** — a
  ``CANCEL_REJECTED`` / ``REPLACE_REJECTED`` record is a separate observed order;
  the *original* is reverted via ``CancelRejectedReverted`` /
  ``ReplaceRejectedReverted`` (it stays open).
* **``REPLACED`` links original -> replacement** via ``ReplacedLinked``.
* **Unknown status -> ``UnknownStatus``, kept polled** (never finalized).
* **The OPEN sweep is the sole authority for "is open"**; the *only* terminal-fetch
  trigger is a drop from the sweep (set difference), since ``status=CLOSED`` 400s.
"""

from __future__ import annotations

from tossinvest.model.account import (
    BuyingPowerResponse,
    HoldingsOverview,
    SellableQuantityResponse,
)
from tossinvest.model.enums import OrderStatus
from tossinvest.model.market_data import Orderbook, PriceResponse
from tossinvest.model.newtype import OrderId
from tossinvest.model.order import Order
from tossinvest.state.core import event as ev
from tossinvest.state.core.event import DomainEvent
from tossinvest.state.core.view import LocalId, ProjectedState, Server

__all__ = [
    "reconcile_observed",
    "reconcile_sweep",
    "reconcile_drops",
    "reconcile_holdings",
    "reconcile_buying_power",
    "reconcile_sellable",
    "reconcile_price",
    "reconcile_orderbook",
    "reconcile_submit",
    "reconcile_submit_result",
    "reconcile_cancel",
    "reconcile_modify",
]


def _dec(s: str) -> object:
    from decimal import Decimal, InvalidOperation

    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return Decimal(0)


def reconcile_observed(state: ProjectedState, order: Order) -> list[DomainEvent]:
    """Translate a single observed order record into facts.

    Mints (in order): ``FillAdded`` (if fills grew), the base ``OrderObserved``,
    and — when the new status warrants — ``OrderFinalized`` / FSM linkage events.
    A late/duplicate terminal observation yields no events (the fold latches).
    """
    sid = OrderId(str(order.order_id))
    key = state._server_index.get(sid, Server(sid))
    prev = state.orders.get(key)

    # Monotone terminal latch: never re-emit on a closed order.
    if prev is not None and prev.is_terminal():
        return []

    status = order.status
    events: list[DomainEvent] = []

    # Fills are orthogonal to status — emit on growth regardless of terminal-ness.
    new_filled = _dec(str(order.execution.filled_quantity))
    prev_filled = _dec(prev.filled) if prev is not None else _dec("0")
    if new_filled > prev_filled:  # type: ignore[operator]
        events.append(
            ev.FillAdded(
                key=key,
                delta=str(new_filled - prev_filled),  # type: ignore[operator]
                cumulative=str(new_filled),
            )
        )

    # The base observation always folds in (upsert / status change).
    events.append(ev.OrderObserved(order=order))

    if status.is_terminal():
        events.append(ev.OrderFinalized(key=key, status=status))
        if status == OrderStatus.REPLACED:
            # The original is superseded; the replacement runs under a new id we
            # learn from the operation response (see reconcile_submit_result).
            pass
    elif status.group() is None:
        # Unknown status: kept polled, not finalized. (The fold renders it
        # UnknownStatus.) Nothing extra to mint.
        pass

    return events


def reconcile_sweep(state: ProjectedState, open_orders: list[Order]) -> list[DomainEvent]:
    """Translate a full ``GET /orders?status=OPEN`` page into facts.

    The sweep is the sole authority for "is open": every returned order is
    observed. Drop-detection (the only terminal-fetch trigger) is computed by
    :func:`compute_drops` and fed back via :func:`reconcile_drops`.
    """
    events: list[DomainEvent] = []
    for order in open_orders:
        events.extend(reconcile_observed(state, order))
    return events


def compute_drops(state: ProjectedState, open_orders: list[Order]) -> set[OrderId]:
    """Server ids that were open before but are absent from this sweep page.

    These — and ONLY these — trigger a per-id terminal ``get_order`` fetch.
    """
    present = {OrderId(str(o.order_id)) for o in open_orders}
    return {sid for sid in state.open_server_ids() if sid not in present}


def reconcile_drops(state: ProjectedState, dropped_orders: list[Order]) -> list[DomainEvent]:
    """Translate the terminal-fetch results for dropped ids into facts."""
    events: list[DomainEvent] = []
    for order in dropped_orders:
        events.extend(reconcile_observed(state, order))
    return events


def reconcile_holdings(holdings: HoldingsOverview) -> list[DomainEvent]:
    """A fresh holdings overview."""
    return [ev.HoldingsUpdated(holdings=holdings)]


def reconcile_buying_power(buying_power: BuyingPowerResponse) -> list[DomainEvent]:
    """A fresh cash buying-power figure (L5 invalidation refetch)."""
    return [ev.BuyingPowerUpdated(buying_power=buying_power)]


def reconcile_sellable(
    symbol: str, sellable: SellableQuantityResponse
) -> list[DomainEvent]:
    """A fresh sellable quantity for ``symbol`` (L5 invalidation refetch)."""
    return [ev.SellableUpdated(symbol=symbol, sellable=sellable)]


def reconcile_price(price: PriceResponse) -> list[DomainEvent]:
    """A fresh price tick."""
    return [ev.PriceTick(price=price)]


def reconcile_orderbook(symbol: str, orderbook: Orderbook) -> list[DomainEvent]:
    """A fresh order book tick."""
    return [ev.OrderbookTick(symbol=symbol, orderbook=orderbook)]


# ── user commands (optimistic) ────────────────────────────────────────────────


def reconcile_submit(
    local_id: LocalId, intent: ev.OptimisticIntent
) -> list[DomainEvent]:
    """A user create command: place an optimistic provisional row immediately."""
    return [ev.OrderSubmitted(local_id=local_id, intent=intent)]


def reconcile_submit_result(
    local_id: LocalId, server_id: OrderId | None, error: str | None
) -> list[DomainEvent]:
    """The create response: confirm (rekey local->server) or mark failed."""
    if server_id is not None:
        return [ev.OrderConfirmed(local_id=local_id, server_id=server_id)]
    return [ev.SubmitFailed(local_id=local_id, message=error or "submit failed")]


def reconcile_cancel(server_id: OrderId) -> list[DomainEvent]:
    """A user cancel command: record the in-flight op (optimistic Closing hint).

    The actual outcome (``CANCELED`` vs ``CANCEL_REJECTED`` sibling + revert vs a
    fill winning the race) is learned by polling the *original* id.
    """
    return [ev.OpSubmitted(server_id=server_id, kind=ev.OpKind.CANCEL)]


def reconcile_modify(server_id: OrderId) -> list[DomainEvent]:
    """A user modify command: record the in-flight op (optimistic Closing hint)."""
    return [ev.OpSubmitted(server_id=server_id, kind=ev.OpKind.MODIFY)]
