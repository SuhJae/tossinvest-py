"""Domain events — the source-of-truth log of FACTS the projection folds over.

Every event is a *fact that already happened* (never a command): the reconciler
turns raw API snapshots + user commands into a flat list of these, and
:meth:`ProjectedState.apply` folds them into the snapshot the UI reads. The core
is runtime-agnostic — no asyncio, no httpx — so the whole reconciliation suite is
testable as a pure ``apply``-replay.

Events become :class:`Sequenced` once the single-writer pump assigns them a
monotonic ``seq`` (``seq == snapshot.generation`` after the fold). Within the
pure core we keep the unsequenced facts; sequencing is the runtime's job.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Generic, TypeVar

from tossinvest.model.account import (
    BuyingPowerResponse,
    HoldingsOverview,
    SellableQuantityResponse,
)
from tossinvest.model.enums import Currency, OrderStatus, Side
from tossinvest.model.market_data import Orderbook, PriceResponse
from tossinvest.model.newtype import OrderId
from tossinvest.model.order import Order
from tossinvest.state.core.view import LocalId, OpKind, OrderKey

__all__ = [
    "OpKind",
    "OptimisticIntent",
    "OrderSubmitted",
    "OrderConfirmed",
    "OrderObserved",
    "FillAdded",
    "OrderFinalized",
    "OrderEvicted",
    "OpSubmitted",
    "OpAccepted",
    "CancelRejectedReverted",
    "ReplaceRejectedReverted",
    "ReplacedLinked",
    "SubmitFailed",
    "HoldingsUpdated",
    "BuyingPowerUpdated",
    "SellableUpdated",
    "PriceTick",
    "OrderbookTick",
    "Stopped",
    "DomainEvent",
    "Sequenced",
]


@dataclass(frozen=True, slots=True)
class OptimisticIntent:
    """The provisional shape of an order the UI submitted, shown before confirm."""

    symbol: str
    side: Side
    quantity: str
    price: str | None
    currency: Currency


# ── the events (each a frozen fact) ──────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class OrderSubmitted:
    """A locally-submitted order is provisionally present (optimistic row)."""

    local_id: LocalId
    intent: OptimisticIntent


@dataclass(frozen=True, slots=True)
class OrderConfirmed:
    """A submitted order was confirmed and re-keyed from its local id to its server id."""

    local_id: LocalId
    server_id: OrderId


@dataclass(frozen=True, slots=True)
class OrderObserved:
    """An order record was observed (from an OPEN sweep or a single ``get_order``).

    The fold upserts the view, emits fills/transitions, and latches terminal
    states; late or duplicate observations of a closed order are no-ops.
    """

    order: Order


@dataclass(frozen=True, slots=True)
class FillAdded:
    """New quantity filled since the last observation (orthogonal to status)."""

    key: OrderKey
    delta: str
    cumulative: str


@dataclass(frozen=True, slots=True)
class OrderFinalized:
    """An order reached a terminal status (monotone latch)."""

    key: OrderKey
    status: OrderStatus


@dataclass(frozen=True, slots=True)
class OrderEvicted:
    """An order row is no longer tracked (e.g. an optimistic row collapsed)."""

    key: OrderKey


@dataclass(frozen=True, slots=True)
class OpSubmitted:
    """An in-flight cancel/modify was recorded against an order (optimistic hint)."""

    server_id: OrderId
    kind: OpKind


@dataclass(frozen=True, slots=True)
class OpAccepted:
    """A cancel/modify operation was accepted; the broker minted a new op id."""

    server_id: OrderId
    op_id: OrderId
    kind: OpKind


@dataclass(frozen=True, slots=True)
class CancelRejectedReverted:
    """A cancel was rejected: a sibling ``CANCEL_REJECTED`` record exists and the
    original order reverts to its prior open state."""

    server_id: OrderId
    sibling_id: OrderId


@dataclass(frozen=True, slots=True)
class ReplaceRejectedReverted:
    """A modify was rejected: a sibling ``REPLACE_REJECTED`` record exists and the
    original order reverts to its prior open state."""

    server_id: OrderId
    sibling_id: OrderId


@dataclass(frozen=True, slots=True)
class ReplacedLinked:
    """A modify was accepted: the original was ``REPLACED`` and a new working order
    runs under ``replacement_id``."""

    original: OrderId
    replacement_id: OrderId


@dataclass(frozen=True, slots=True)
class SubmitFailed:
    """A submission failed before/at the server (rejected outright)."""

    local_id: LocalId
    message: str
    retryable: bool = False


@dataclass(frozen=True, slots=True)
class HoldingsUpdated:
    """The holdings overview changed."""

    holdings: HoldingsOverview


@dataclass(frozen=True, slots=True)
class BuyingPowerUpdated:
    """Cash buying power for a currency changed (L5 invalidation refetch)."""

    buying_power: BuyingPowerResponse


@dataclass(frozen=True, slots=True)
class SellableUpdated:
    """A symbol's sellable quantity changed (L5 invalidation refetch)."""

    symbol: str
    sellable: SellableQuantityResponse


@dataclass(frozen=True, slots=True)
class PriceTick:
    """A symbol's price changed."""

    price: PriceResponse


@dataclass(frozen=True, slots=True)
class OrderbookTick:
    """A symbol's order book changed."""

    symbol: str
    orderbook: Orderbook


@dataclass(frozen=True, slots=True)
class Stopped:
    """The reconciler stopped; the snapshot is final."""


DomainEvent = (
    OrderSubmitted
    | OrderConfirmed
    | OrderObserved
    | FillAdded
    | OrderFinalized
    | OrderEvicted
    | OpSubmitted
    | OpAccepted
    | CancelRejectedReverted
    | ReplaceRejectedReverted
    | ReplacedLinked
    | SubmitFailed
    | HoldingsUpdated
    | BuyingPowerUpdated
    | SellableUpdated
    | PriceTick
    | OrderbookTick
    | Stopped
)
"""The union of all domain events. Each variant is an immutable fact."""


E = TypeVar("E")


@dataclass(frozen=True, slots=True)
class Sequenced(Generic[E]):
    """An event tagged with the monotonic ``seq`` assigned at fold time.

    The load-bearing invariant: ``seq == snapshot.generation`` after the event is
    applied, so a lagged stream consumer just re-reads the snapshot and is exactly
    consistent.
    """

    seq: int
    event: E = field()
