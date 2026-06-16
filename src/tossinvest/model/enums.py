"""Shared open enums used across multiple domains.

Every enum here is an :class:`~tossinvest.model.scalar.OpenStr` subclass so an
unrecognized wire value round-trips verbatim instead of raising — the Toss Open
API explicitly requires clients to tolerate unknown enum values.

Known values are exposed as class attributes (e.g. ``Currency.KRW``).
"""

from __future__ import annotations

from enum import Enum
from typing import ClassVar

from tossinvest.model.scalar import OpenStr

__all__ = [
    "Currency",
    "MarketCountry",
    "Side",
    "OrderType",
    "TimeInForce",
    "RateChangeType",
    "AccountType",
    "OrderStatus",
    "LifecycleGroup",
]


class Currency(OpenStr):
    """Currency code. Open enum — tolerate unknown values."""

    KRW: ClassVar[Currency]
    USD: ClassVar[Currency]
    _KNOWN: ClassVar[frozenset[str]] = frozenset({"KRW", "USD"})


Currency.KRW = Currency("KRW")
Currency.USD = Currency("USD")


class MarketCountry(OpenStr):
    """Market country. Open enum — tolerate unknown values."""

    KR: ClassVar[MarketCountry]
    US: ClassVar[MarketCountry]
    _KNOWN: ClassVar[frozenset[str]] = frozenset({"KR", "US"})


MarketCountry.KR = MarketCountry("KR")
MarketCountry.US = MarketCountry("US")


class Side(OpenStr):
    """Order side. The API only uses ``BUY`` / ``SELL``, but modeled as an open
    enum for uniformity."""

    BUY: ClassVar[Side]
    SELL: ClassVar[Side]
    _KNOWN: ClassVar[frozenset[str]] = frozenset({"BUY", "SELL"})


Side.BUY = Side("BUY")
Side.SELL = Side("SELL")


class OrderType(OpenStr):
    """Order price type. Open enum — tolerate unknown values."""

    LIMIT: ClassVar[OrderType]
    MARKET: ClassVar[OrderType]
    _KNOWN: ClassVar[frozenset[str]] = frozenset({"LIMIT", "MARKET"})


OrderType.LIMIT = OrderType("LIMIT")
OrderType.MARKET = OrderType("MARKET")


class TimeInForce(OpenStr):
    """Time-in-force. Open enum. ``OPG`` (at-the-open) is response-only and
    currently unsupported for order creation."""

    DAY: ClassVar[TimeInForce]
    CLS: ClassVar[TimeInForce]
    OPG: ClassVar[TimeInForce]
    _KNOWN: ClassVar[frozenset[str]] = frozenset({"DAY", "CLS", "OPG"})


TimeInForce.DAY = TimeInForce("DAY")
TimeInForce.CLS = TimeInForce("CLS")
TimeInForce.OPG = TimeInForce("OPG")


class RateChangeType(OpenStr):
    """FX rate change direction. Open enum — tolerate unknown values."""

    UP: ClassVar[RateChangeType]
    EQUAL: ClassVar[RateChangeType]
    DOWN: ClassVar[RateChangeType]
    _KNOWN: ClassVar[frozenset[str]] = frozenset({"UP", "EQUAL", "DOWN"})


RateChangeType.UP = RateChangeType("UP")
RateChangeType.EQUAL = RateChangeType("EQUAL")
RateChangeType.DOWN = RateChangeType("DOWN")


class AccountType(OpenStr):
    """Account type. Only ``BROKERAGE`` is currently returned. Open enum."""

    BROKERAGE: ClassVar[AccountType]
    _KNOWN: ClassVar[frozenset[str]] = frozenset(
        {
            "BROKERAGE",
            "OVERSEAS_DERIVATIVES",
            "PENSION_SAVINGS",
            "RESHORING_INVESTMENT",
        }
    )


AccountType.BROKERAGE = AccountType("BROKERAGE")


class LifecycleGroup(Enum):
    """The coarse lifecycle group an order falls into. Derived from
    :class:`OrderStatus`. A distinct type from the order status itself; also used
    by the ``GET /orders?status=`` filter."""

    OPEN = "OPEN"
    CLOSED = "CLOSED"


class OrderStatus(OpenStr):
    """The per-order status — the real state machine. Open enum.

    ``CANCEL_REJECTED`` / ``REPLACE_REJECTED`` are emitted as separate sibling
    records while the original order reverts to its prior state; ``REPLACED``
    means the original was superseded under a new id. Terminal statuses may still
    carry partial fills — always read the execution's filled quantity.
    """

    PENDING: ClassVar[OrderStatus]
    PARTIAL_FILLED: ClassVar[OrderStatus]
    PENDING_CANCEL: ClassVar[OrderStatus]
    PENDING_REPLACE: ClassVar[OrderStatus]
    FILLED: ClassVar[OrderStatus]
    CANCELED: ClassVar[OrderStatus]
    REJECTED: ClassVar[OrderStatus]
    REPLACED: ClassVar[OrderStatus]
    CANCEL_REJECTED: ClassVar[OrderStatus]
    REPLACE_REJECTED: ClassVar[OrderStatus]

    _KNOWN: ClassVar[frozenset[str]] = frozenset(
        {
            "PENDING",
            "PARTIAL_FILLED",
            "PENDING_CANCEL",
            "PENDING_REPLACE",
            "FILLED",
            "CANCELED",
            "REJECTED",
            "REPLACED",
            "CANCEL_REJECTED",
            "REPLACE_REJECTED",
        }
    )

    _OPEN: ClassVar[frozenset[str]] = frozenset(
        {"PENDING", "PARTIAL_FILLED", "PENDING_CANCEL", "PENDING_REPLACE"}
    )
    _TERMINAL: ClassVar[frozenset[str]] = frozenset(
        {
            "FILLED",
            "CANCELED",
            "REJECTED",
            "REPLACED",
            "CANCEL_REJECTED",
            "REPLACE_REJECTED",
        }
    )

    def is_open(self) -> bool:
        """``True`` for the OPEN group (``PENDING``, ``PARTIAL_FILLED``,
        ``PENDING_CANCEL``, ``PENDING_REPLACE``)."""
        return self.value in OrderStatus._OPEN

    def is_terminal(self) -> bool:
        """``True`` for terminal statuses (``FILLED``, ``CANCELED``,
        ``REJECTED``, ``REPLACED``, ``CANCEL_REJECTED``, ``REPLACE_REJECTED``)."""
        return self.value in OrderStatus._TERMINAL

    def group(self) -> LifecycleGroup | None:
        """The lifecycle group, or ``None`` for an unknown status (don't guess)."""
        if self.is_open():
            return LifecycleGroup.OPEN
        if self.is_terminal():
            return LifecycleGroup.CLOSED
        return None


OrderStatus.PENDING = OrderStatus("PENDING")
OrderStatus.PARTIAL_FILLED = OrderStatus("PARTIAL_FILLED")
OrderStatus.PENDING_CANCEL = OrderStatus("PENDING_CANCEL")
OrderStatus.PENDING_REPLACE = OrderStatus("PENDING_REPLACE")
OrderStatus.FILLED = OrderStatus("FILLED")
OrderStatus.CANCELED = OrderStatus("CANCELED")
OrderStatus.REJECTED = OrderStatus("REJECTED")
OrderStatus.REPLACED = OrderStatus("REPLACED")
OrderStatus.CANCEL_REJECTED = OrderStatus("CANCEL_REJECTED")
OrderStatus.REPLACE_REJECTED = OrderStatus("REPLACE_REJECTED")
