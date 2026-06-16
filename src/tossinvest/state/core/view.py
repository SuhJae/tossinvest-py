"""Identity keys, the UI-facing order view, its flat lifecycle, and the projected state.

A single logical order spans MANY server ids over its life (root id; modify/cancel
mint a new op id; ``*_REJECTED`` siblings; ``REPLACED`` replacements). The store
stitches them under a stable :class:`OrderKey`. Optimistic rows start :class:`Local`
and re-key to :class:`Server` on confirm.

Everything here is pure data — no asyncio, no I/O. The snapshot the UI reads is an
immutable :class:`ProjectedState`; the fold (``apply``) lives in ``project.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import NewType

from tossinvest.model.account import (
    BuyingPowerResponse,
    HoldingsOverview,
    SellableQuantityResponse,
)
from tossinvest.model.enums import Currency, OrderStatus, Side
from tossinvest.model.market_data import Orderbook, PriceResponse
from tossinvest.model.newtype import OrderId
from tossinvest.model.order import Order

__all__ = [
    "LocalId",
    "OrderKey",
    "Local",
    "Server",
    "OpKind",
    "ClosedReason",
    "Lifecycle",
    "SubmittingPending",
    "Working",
    "Closing",
    "Closed",
    "UnknownStatus",
    "SubmitRejected",
    "OrderLinks",
    "PendingOp",
    "OrderView",
    "ProjectedState",
    "lifecycle_for",
    "closed_reason",
]

LocalId = NewType("LocalId", int)
"""A pre-confirmation placeholder id minted by the store."""


# ── order key (Local | Server) ───────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Local:
    """A pre-confirmation placeholder key minted by the store."""

    local_id: LocalId


@dataclass(frozen=True, slots=True)
class Server:
    """A server-issued order key."""

    order_id: OrderId


OrderKey = Local | Server
"""A stable correlation key for one logical order across its many server ids."""


def _server_id(key: OrderKey) -> OrderId | None:
    """The server id of a key, if it has been confirmed."""
    return key.order_id if isinstance(key, Server) else None


# ── lifecycle (the flat enum a renderer matches on) ───────────────────────────


class OpKind(Enum):
    """The kind of in-flight operation against an order."""

    CANCEL = "CANCEL"
    MODIFY = "MODIFY"


class ClosedReason(Enum):
    """Why an order reached a terminal state."""

    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    REPLACED = "REPLACED"
    OPERATION_REJECTED = "OPERATION_REJECTED"
    OTHER = "OTHER"


@dataclass(frozen=True, slots=True)
class SubmittingPending:
    """Optimistically submitted; no server confirmation yet."""


@dataclass(frozen=True, slots=True)
class Working:
    """Working: ``PENDING`` or ``PARTIAL_FILLED``."""


@dataclass(frozen=True, slots=True)
class Closing:
    """A cancel/modify is in progress (``PENDING_CANCEL`` / ``PENDING_REPLACE``)."""

    kind: OpKind


@dataclass(frozen=True, slots=True)
class Closed:
    """Terminal."""

    reason: ClosedReason


@dataclass(frozen=True, slots=True)
class UnknownStatus:
    """A status the spec doesn't define (shown verbatim, still polled)."""


@dataclass(frozen=True, slots=True)
class SubmitRejected:
    """A submission the server rejected outright."""

    retryable: bool
    message: str


Lifecycle = (
    SubmittingPending | Working | Closing | Closed | UnknownStatus | SubmitRejected
)
"""A flat lifecycle classification a renderer can match on directly."""


def lifecycle_for(status: OrderStatus, optimistic: bool) -> Lifecycle:
    """Derive the flat lifecycle from a raw :class:`OrderStatus`."""
    if optimistic:
        return SubmittingPending()
    if status == OrderStatus.PENDING or status == OrderStatus.PARTIAL_FILLED:
        return Working()
    if status == OrderStatus.PENDING_CANCEL:
        return Closing(kind=OpKind.CANCEL)
    if status == OrderStatus.PENDING_REPLACE:
        return Closing(kind=OpKind.MODIFY)
    if status == OrderStatus.FILLED:
        return Closed(reason=ClosedReason.FILLED)
    if status == OrderStatus.CANCELED:
        return Closed(reason=ClosedReason.CANCELED)
    if status == OrderStatus.REJECTED:
        return Closed(reason=ClosedReason.REJECTED)
    if status == OrderStatus.REPLACED:
        return Closed(reason=ClosedReason.REPLACED)
    if status == OrderStatus.CANCEL_REJECTED or status == OrderStatus.REPLACE_REJECTED:
        return Closed(reason=ClosedReason.OPERATION_REJECTED)
    # group() is None for an unknown status — don't guess.
    if status.group() is None:
        return UnknownStatus()
    return Closed(reason=ClosedReason.OTHER)


def closed_reason(status: OrderStatus) -> ClosedReason:
    """The closed reason for a status, or ``OTHER`` if not terminal."""
    lc = lifecycle_for(status, optimistic=False)
    return lc.reason if isinstance(lc, Closed) else ClosedReason.OTHER


# ── links and pending op ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class OrderLinks:
    """Cross-id links discovered during reconciliation."""

    replaced_by: OrderId | None = None
    replaces: OrderId | None = None
    reject_siblings: tuple[OrderId, ...] = ()


@dataclass(frozen=True, slots=True)
class PendingOp:
    """A spinner hint: a cancel/modify is in flight."""

    kind: OpKind


# ── the order view ────────────────────────────────────────────────────────────


def _parse_dec(s: str) -> Decimal:
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return Decimal(0)


@dataclass(frozen=True, slots=True)
class OrderView:
    """The order as a UI consumes it: status, derived lifecycle, fills, and links."""

    key: OrderKey
    server_id: OrderId | None
    symbol: str
    side: Side
    status: OrderStatus
    lifecycle: Lifecycle
    quantity: str
    filled: str
    price: str | None
    currency: Currency
    links: OrderLinks = field(default_factory=OrderLinks)
    pending_op: PendingOp | None = None
    optimistic: bool = False
    revision: int = 0

    def has_fills(self) -> bool:
        """``True`` if any quantity has filled (read from execution, never inferred)."""
        return _parse_dec(self.filled) > 0

    def is_terminal(self) -> bool:
        """``True`` if the order is in a terminal lifecycle."""
        return isinstance(self.lifecycle, Closed)

    def is_working(self) -> bool:
        """``True`` if the order is working or has a cancel/modify in flight."""
        return isinstance(self.lifecycle, (Working, Closing))

    @classmethod
    def from_order(cls, key: OrderKey, order: Order) -> OrderView:
        """Build a fresh, server-confirmed view from an observed order."""
        return cls(
            key=key,
            server_id=OrderId(str(order.order_id)),
            symbol=order.symbol,
            side=order.side,
            status=order.status,
            lifecycle=lifecycle_for(order.status, optimistic=False),
            quantity=str(order.quantity),
            filled=str(order.execution.filled_quantity),
            price=str(order.price) if order.price is not None else None,
            currency=order.currency,
            links=OrderLinks(),
            pending_op=None,
            optimistic=False,
            revision=0,
        )

    def absorb(self, order: Order) -> OrderView:
        """Return a copy updated from a newly-observed order record."""
        status = order.status
        return replace(
            self,
            server_id=OrderId(str(order.order_id)),
            symbol=order.symbol,
            status=status,
            quantity=str(order.quantity),
            filled=str(order.execution.filled_quantity),
            price=str(order.price) if order.price is not None else None,
            optimistic=False,
            pending_op=None,
            lifecycle=lifecycle_for(status, optimistic=False),
            revision=self.revision + 1,
        )


# ── the projected state ───────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ProjectedState:
    """The full reconciled state the UI reads.

    Immutable: :meth:`apply` (in ``project.py``) returns a *new* state. ``generation``
    is the count of applied changes; the single-writer pump's ``seq`` equals it.
    The ``_server_index`` / ``_op_index`` are private O(1) id-resolution maps.
    """

    orders: dict[OrderKey, OrderView] = field(default_factory=dict)
    holdings: HoldingsOverview | None = None
    buying_power: dict[str, BuyingPowerResponse] = field(default_factory=dict)
    sellable: dict[str, SellableQuantityResponse] = field(default_factory=dict)
    prices: dict[str, PriceResponse] = field(default_factory=dict)
    orderbooks: dict[str, Orderbook] = field(default_factory=dict)
    generation: int = 0
    stopped: bool = False
    # private routing indexes (server id / op id → key)
    _server_index: dict[OrderId, OrderKey] = field(default_factory=dict)
    _op_index: dict[OrderId, OrderKey] = field(default_factory=dict)

    def open_server_ids(self) -> set[OrderId]:
        """Server ids of all currently-open (non-terminal, confirmed) orders.

        The driver diffs this against an OPEN sweep to detect drops that need a
        terminal fetch — the sole authority for "is open".
        """
        out: set[OrderId] = set()
        for v in self.orders.values():
            if v.is_terminal() or v.optimistic:
                continue
            if v.server_id is not None:
                out.add(v.server_id)
        return out

    def closed_reason_of(self, key: OrderKey) -> ClosedReason | None:
        """The closed reason for a terminal order, else ``None``."""
        v = self.orders.get(key)
        if v is None or not v.is_terminal():
            return None
        return closed_reason(v.status)

    # apply() is defined in project.py and attached to this class.
    def apply(self, event: object) -> ProjectedState:  # pragma: no cover - bound below
        from tossinvest.state.core.project import apply as _apply

        return _apply(self, event)
