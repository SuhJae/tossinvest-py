"""The pure projection fold: ``ProjectedState.apply(event) -> ProjectedState``.

The tested heart of the layer. Properties that MUST hold (and are exercised by
the replay suite):

* **Pure** — no I/O, no mutation of the input state; a new immutable
  :class:`ProjectedState` is returned.
* **Idempotent** — a duplicate observation that changes nothing is a no-op
  (``generation`` does not advance, the same object identity is returned).
* **Terminal-latched** — once an order is ``Closed`` a late/duplicate terminal
  (or even working) snapshot for it is ignored.
* ``seq == generation`` — every event that changes anything bumps ``generation``
  by exactly one, so the runtime can assign ``seq = generation``.

Optimistic ``Local`` rows re-key to ``Server`` on confirm.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from tossinvest.model.account import BuyingPowerResponse, SellableQuantityResponse
from tossinvest.model.enums import OrderStatus
from tossinvest.model.market_data import Orderbook, PriceResponse
from tossinvest.model.newtype import OrderId
from tossinvest.state.core import event as ev
from tossinvest.state.core.view import (
    Closing,
    Local,
    OpKind,
    OrderKey,
    OrderLinks,
    OrderView,
    PendingOp,
    ProjectedState,
    Server,
    SubmitRejected,
    lifecycle_for,
)

__all__ = ["apply"]

_MISSING = object()


def _parse(s: str) -> Decimal:
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return Decimal(0)


def _bumped(
    state: ProjectedState,
    *,
    orders: dict[OrderKey, OrderView] | None = None,
    holdings: object = _MISSING,
    buying_power: dict[str, BuyingPowerResponse] | None = None,
    sellable: dict[str, SellableQuantityResponse] | None = None,
    prices: dict[str, PriceResponse] | None = None,
    orderbooks: dict[str, Orderbook] | None = None,
    stopped: bool | None = None,
    server_index: dict[OrderId, OrderKey] | None = None,
    op_index: dict[OrderId, OrderKey] | None = None,
) -> ProjectedState:
    """Build the next state with ``generation`` advanced by one.

    Unspecified collections are shallow-copied from ``state`` so the returned
    state never shares a mutable container with its predecessor.
    """
    return ProjectedState(
        orders=orders if orders is not None else dict(state.orders),
        holdings=state.holdings if holdings is _MISSING else holdings,  # type: ignore[arg-type]
        buying_power=buying_power
        if buying_power is not None
        else dict(state.buying_power),
        sellable=sellable if sellable is not None else dict(state.sellable),
        prices=prices if prices is not None else dict(state.prices),
        orderbooks=orderbooks if orderbooks is not None else dict(state.orderbooks),
        generation=state.generation + 1,
        stopped=stopped if stopped is not None else state.stopped,
        _server_index=server_index
        if server_index is not None
        else dict(state._server_index),
        _op_index=op_index if op_index is not None else dict(state._op_index),
    )


def apply(state: ProjectedState, event: object) -> ProjectedState:  # noqa: C901
    """Fold one domain event into ``state``, returning a new immutable state.

    Returns ``state`` unchanged (same identity) when nothing observable changed.
    """
    if isinstance(event, ev.OrderObserved):
        return _observe(state, event)
    if isinstance(event, ev.OrderSubmitted):
        return _submit_optimistic(state, event)
    if isinstance(event, ev.OrderConfirmed):
        return _confirm(state, event)
    if isinstance(event, ev.SubmitFailed):
        return _submit_failed(state, event)
    if isinstance(event, ev.OpSubmitted):
        return _op_submitted(state, event)
    if isinstance(event, ev.CancelRejectedReverted):
        return _reject_reverted(state, event.server_id, event.sibling_id)
    if isinstance(event, ev.ReplaceRejectedReverted):
        return _reject_reverted(state, event.server_id, event.sibling_id)
    if isinstance(event, ev.ReplacedLinked):
        return _replaced_linked(state, event)
    if isinstance(event, ev.HoldingsUpdated):
        return _bumped(state, holdings=event.holdings)
    if isinstance(event, ev.BuyingPowerUpdated):
        cur = str(event.buying_power.currency)
        bp = dict(state.buying_power)
        if cur in bp and bp[cur] == event.buying_power:
            return state
        bp[cur] = event.buying_power
        return _bumped(state, buying_power=bp)
    if isinstance(event, ev.SellableUpdated):
        sell = dict(state.sellable)
        if event.symbol in sell and sell[event.symbol] == event.sellable:
            return state
        sell[event.symbol] = event.sellable
        return _bumped(state, sellable=sell)
    if isinstance(event, ev.PriceTick):
        prices = dict(state.prices)
        prices[event.price.symbol] = event.price
        return _bumped(state, prices=prices)
    if isinstance(event, ev.OrderbookTick):
        books = dict(state.orderbooks)
        books[event.symbol] = event.orderbook
        return _bumped(state, orderbooks=books)
    if isinstance(event, ev.Stopped):
        if state.stopped:
            return state
        return _bumped(state, stopped=True)
    # FillAdded / OrderFinalized / OpAccepted / OrderEvicted are *derived*
    # notification facts emitted alongside an OrderObserved fold; applying them
    # standalone is a deliberate no-op (the snapshot already reflects them).
    return state


# ── order observation (the FSM-bearing path) ──────────────────────────────────


def _observe(state: ProjectedState, event: ev.OrderObserved) -> ProjectedState:
    order = event.order
    sid = OrderId(str(order.order_id))
    existing_key = state._server_index.get(sid)

    if existing_key is not None:
        view = state.orders[existing_key]
        if view.is_terminal():
            return state  # monotone terminal latch
        prev_filled = _parse(view.filled)
        prev_status = view.status
        new_view = view.absorb(order)
        new_filled = _parse(new_view.filled)

        changed = new_filled > prev_filled or order.status != prev_status
        if not changed:
            return state  # nothing observable changed (idempotent)

        orders = dict(state.orders)
        orders[existing_key] = new_view
        return _bumped(state, orders=orders)

    # First time we see this server id.
    key = Server(sid)
    view = OrderView.from_order(key, order)
    orders = dict(state.orders)
    orders[key] = view
    server_index = dict(state._server_index)
    server_index[sid] = key
    return _bumped(state, orders=orders, server_index=server_index)


# ── optimistic submit / confirm / fail ────────────────────────────────────────


def _submit_optimistic(
    state: ProjectedState, event: ev.OrderSubmitted
) -> ProjectedState:
    key = Local(event.local_id)
    intent = event.intent
    view = OrderView(
        key=key,
        server_id=None,
        symbol=intent.symbol,
        side=intent.side,
        status=OrderStatus.PENDING,
        lifecycle=lifecycle_for(OrderStatus.PENDING, optimistic=True),
        quantity=intent.quantity,
        filled="0",
        price=intent.price,
        currency=intent.currency,
        links=OrderLinks(),
        pending_op=None,
        optimistic=True,
        revision=0,
    )
    orders = dict(state.orders)
    orders[key] = view
    return _bumped(state, orders=orders)


def _confirm(state: ProjectedState, event: ev.OrderConfirmed) -> ProjectedState:
    local = Local(event.local_id)
    sid = OrderId(str(event.server_id))

    # If the server id is already tracked (a sweep arrived first), drop the local.
    if sid in state._server_index:
        if local not in state.orders:
            return state
        orders = dict(state.orders)
        del orders[local]
        return _bumped(state, orders=orders)

    view = state.orders.get(local)
    if view is None:
        return state

    server_key = Server(sid)
    new_view = OrderView(
        key=server_key,
        server_id=sid,
        symbol=view.symbol,
        side=view.side,
        status=view.status,
        lifecycle=lifecycle_for(view.status, optimistic=False),
        quantity=view.quantity,
        filled=view.filled,
        price=view.price,
        currency=view.currency,
        links=view.links,
        pending_op=view.pending_op,
        optimistic=False,
        revision=view.revision + 1,
    )
    orders = dict(state.orders)
    del orders[local]
    orders[server_key] = new_view
    server_index = dict(state._server_index)
    server_index[sid] = server_key
    return _bumped(state, orders=orders, server_index=server_index)


def _submit_failed(state: ProjectedState, event: ev.SubmitFailed) -> ProjectedState:
    key = Local(event.local_id)
    view = state.orders.get(key)
    if view is None:
        return state
    orders = dict(state.orders)
    orders[key] = _with(
        view,
        lifecycle=SubmitRejected(retryable=event.retryable, message=event.message),
        revision=view.revision + 1,
    )
    return _bumped(state, orders=orders)


# ── operations (cancel / modify) ──────────────────────────────────────────────


def _op_submitted(state: ProjectedState, event: ev.OpSubmitted) -> ProjectedState:
    sid = OrderId(str(event.server_id))
    key = state._server_index.get(sid)
    if key is None:
        return state
    view = state.orders.get(key)
    if view is None or view.is_terminal():
        return state
    op_kind = OpKind.CANCEL if event.kind == ev.OpKind.CANCEL else OpKind.MODIFY
    orders = dict(state.orders)
    orders[key] = _with(
        view,
        lifecycle=Closing(kind=op_kind),
        pending_op=PendingOp(kind=op_kind),
        revision=view.revision + 1,
    )
    return _bumped(state, orders=orders)


def _reject_reverted(
    state: ProjectedState, server_id: OrderId, sibling_id: OrderId
) -> ProjectedState:
    """A cancel/modify was rejected: the original reverts (clear the pending op,
    record the sibling link); the sibling itself is a separate observed record."""
    sid = OrderId(str(server_id))
    key = state._server_index.get(sid)
    if key is None:
        return state
    view = state.orders.get(key)
    if view is None or view.is_terminal():
        return state
    sib = OrderId(str(sibling_id))
    new_links = OrderLinks(
        replaced_by=view.links.replaced_by,
        replaces=view.links.replaces,
        reject_siblings=tuple(dict.fromkeys((*view.links.reject_siblings, sib))),
    )
    orders = dict(state.orders)
    orders[key] = _with(
        view,
        lifecycle=lifecycle_for(view.status, optimistic=False),
        pending_op=None,
        links=new_links,
        revision=view.revision + 1,
    )
    return _bumped(state, orders=orders)


def _replaced_linked(state: ProjectedState, event: ev.ReplacedLinked) -> ProjectedState:
    """Link an original (``REPLACED``) order to its working replacement id."""
    orig = OrderId(str(event.original))
    repl = OrderId(str(event.replacement_id))
    orig_key = state._server_index.get(orig)
    if orig_key is None:
        return state
    orig_view = state.orders.get(orig_key)
    if orig_view is None:
        return state
    orders = dict(state.orders)
    orders[orig_key] = _with(
        orig_view,
        links=OrderLinks(
            replaced_by=repl,
            replaces=orig_view.links.replaces,
            reject_siblings=orig_view.links.reject_siblings,
        ),
        revision=orig_view.revision + 1,
    )
    # If the replacement is already tracked, backlink it.
    repl_key = state._server_index.get(repl)
    if repl_key is not None and repl_key in orders:
        repl_view = orders[repl_key]
        orders[repl_key] = _with(
            repl_view,
            links=OrderLinks(
                replaced_by=repl_view.links.replaced_by,
                replaces=orig,
                reject_siblings=repl_view.links.reject_siblings,
            ),
            revision=repl_view.revision + 1,
        )
    return _bumped(state, orders=orders)


# ── helper: immutable field update for a slotted frozen dataclass ─────────────


def _with(view: OrderView, **changes: object) -> OrderView:
    from dataclasses import replace as _replace

    return _replace(view, **changes)  # type: ignore[arg-type]
