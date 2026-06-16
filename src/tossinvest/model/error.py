"""The API error envelope payload and the full error-code taxonomy."""

from __future__ import annotations

from enum import Enum
from typing import ClassVar

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from tossinvest.model.newtype import RequestId
from tossinvest.model.scalar import Dec, OpenStr

__all__ = ["ErrorCode", "ErrorData", "ApiError", "ErrorKind"]


class ErrorCode(OpenStr):
    """A Toss Open API error code. Open enum — clients must tolerate unknown codes.

    Covers the documented error table plus a few codes that appear only in schema
    descriptions (``us-modify-quantity-not-supported``, ``max-order-amount-exceeded``,
    ``invalid-tick-size``). Known codes are exposed as class attributes.
    """

    INVALID_REQUEST: ClassVar[ErrorCode]
    CONFIRM_HIGH_VALUE_REQUIRED: ClassVar[ErrorCode]
    CLOSED_NOT_SUPPORTED: ClassVar[ErrorCode]
    ACCOUNT_HEADER_REQUIRED: ClassVar[ErrorCode]
    INVALID_TOKEN: ClassVar[ErrorCode]
    EDGE_BLOCKED: ClassVar[ErrorCode]
    EXPIRED_TOKEN: ClassVar[ErrorCode]
    LOGIN_USER_NOT_FOUND: ClassVar[ErrorCode]
    FORBIDDEN: ClassVar[ErrorCode]
    STOCK_NOT_FOUND: ClassVar[ErrorCode]
    EXCHANGE_RATE_NOT_FOUND: ClassVar[ErrorCode]
    ACCOUNT_NOT_FOUND: ClassVar[ErrorCode]
    ORDER_NOT_FOUND: ClassVar[ErrorCode]
    REQUEST_IN_PROGRESS: ClassVar[ErrorCode]
    ALREADY_FILLED: ClassVar[ErrorCode]
    ALREADY_CANCELED: ClassVar[ErrorCode]
    ALREADY_MODIFIED: ClassVar[ErrorCode]
    ALREADY_REJECTED: ClassVar[ErrorCode]
    ALREADY_PROCESSING: ClassVar[ErrorCode]
    INSUFFICIENT_BUYING_POWER: ClassVar[ErrorCode]
    ORDER_HOURS_CLOSED: ClassVar[ErrorCode]
    STOCK_RESTRICTED: ClassVar[ErrorCode]
    PRICE_OUT_OF_RANGE: ClassVar[ErrorCode]
    OPPOSITE_PENDING_ORDER_EXISTS: ClassVar[ErrorCode]
    ORDER_TYPE_NOT_ALLOWED: ClassVar[ErrorCode]
    PREREQUISITE_REQUIRED: ClassVar[ErrorCode]
    MARKET_NOT_SUPPORTED_FOR_STOCK: ClassVar[ErrorCode]
    INVESTOR_EXCHANGE_NOT_INTEGRATED: ClassVar[ErrorCode]
    AMOUNT_ORDER_OUTSIDE_REGULAR_HOURS: ClassVar[ErrorCode]
    MODIFY_RESTRICTED: ClassVar[ErrorCode]
    CANCEL_RESTRICTED: ClassVar[ErrorCode]
    EDGE_RATE_LIMIT_EXCEEDED: ClassVar[ErrorCode]
    RATE_LIMIT_EXCEEDED: ClassVar[ErrorCode]
    INTERNAL_ERROR: ClassVar[ErrorCode]
    MAINTENANCE: ClassVar[ErrorCode]
    US_MODIFY_QUANTITY_NOT_SUPPORTED: ClassVar[ErrorCode]
    MAX_ORDER_AMOUNT_EXCEEDED: ClassVar[ErrorCode]
    INVALID_TICK_SIZE: ClassVar[ErrorCode]

    _KNOWN: ClassVar[frozenset[str]] = frozenset(
        {
            "invalid-request",
            "confirm-high-value-required",
            "closed-not-supported",
            "account-header-required",
            "invalid-token",
            "edge-blocked",
            "expired-token",
            "login-user-not-found",
            "forbidden",
            "stock-not-found",
            "exchange-rate-not-found",
            "account-not-found",
            "order-not-found",
            "request-in-progress",
            "already-filled",
            "already-canceled",
            "already-modified",
            "already-rejected",
            "already-processing",
            "insufficient-buying-power",
            "order-hours-closed",
            "stock-restricted",
            "price-out-of-range",
            "opposite-pending-order-exists",
            "order-type-not-allowed",
            "prerequisite-required",
            "market-not-supported-for-stock",
            "investor-exchange-not-integrated",
            "amount-order-outside-regular-hours",
            "modify-restricted",
            "cancel-restricted",
            "edge-rate-limit-exceeded",
            "rate-limit-exceeded",
            "internal-error",
            "maintenance",
            "us-modify-quantity-not-supported",
            "max-order-amount-exceeded",
            "invalid-tick-size",
        }
    )


ErrorCode.INVALID_REQUEST = ErrorCode("invalid-request")
ErrorCode.CONFIRM_HIGH_VALUE_REQUIRED = ErrorCode("confirm-high-value-required")
ErrorCode.CLOSED_NOT_SUPPORTED = ErrorCode("closed-not-supported")
ErrorCode.ACCOUNT_HEADER_REQUIRED = ErrorCode("account-header-required")
ErrorCode.INVALID_TOKEN = ErrorCode("invalid-token")
ErrorCode.EDGE_BLOCKED = ErrorCode("edge-blocked")
ErrorCode.EXPIRED_TOKEN = ErrorCode("expired-token")
ErrorCode.LOGIN_USER_NOT_FOUND = ErrorCode("login-user-not-found")
ErrorCode.FORBIDDEN = ErrorCode("forbidden")
ErrorCode.STOCK_NOT_FOUND = ErrorCode("stock-not-found")
ErrorCode.EXCHANGE_RATE_NOT_FOUND = ErrorCode("exchange-rate-not-found")
ErrorCode.ACCOUNT_NOT_FOUND = ErrorCode("account-not-found")
ErrorCode.ORDER_NOT_FOUND = ErrorCode("order-not-found")
ErrorCode.REQUEST_IN_PROGRESS = ErrorCode("request-in-progress")
ErrorCode.ALREADY_FILLED = ErrorCode("already-filled")
ErrorCode.ALREADY_CANCELED = ErrorCode("already-canceled")
ErrorCode.ALREADY_MODIFIED = ErrorCode("already-modified")
ErrorCode.ALREADY_REJECTED = ErrorCode("already-rejected")
ErrorCode.ALREADY_PROCESSING = ErrorCode("already-processing")
ErrorCode.INSUFFICIENT_BUYING_POWER = ErrorCode("insufficient-buying-power")
ErrorCode.ORDER_HOURS_CLOSED = ErrorCode("order-hours-closed")
ErrorCode.STOCK_RESTRICTED = ErrorCode("stock-restricted")
ErrorCode.PRICE_OUT_OF_RANGE = ErrorCode("price-out-of-range")
ErrorCode.OPPOSITE_PENDING_ORDER_EXISTS = ErrorCode("opposite-pending-order-exists")
ErrorCode.ORDER_TYPE_NOT_ALLOWED = ErrorCode("order-type-not-allowed")
ErrorCode.PREREQUISITE_REQUIRED = ErrorCode("prerequisite-required")
ErrorCode.MARKET_NOT_SUPPORTED_FOR_STOCK = ErrorCode("market-not-supported-for-stock")
ErrorCode.INVESTOR_EXCHANGE_NOT_INTEGRATED = ErrorCode("investor-exchange-not-integrated")
ErrorCode.AMOUNT_ORDER_OUTSIDE_REGULAR_HOURS = ErrorCode("amount-order-outside-regular-hours")
ErrorCode.MODIFY_RESTRICTED = ErrorCode("modify-restricted")
ErrorCode.CANCEL_RESTRICTED = ErrorCode("cancel-restricted")
ErrorCode.EDGE_RATE_LIMIT_EXCEEDED = ErrorCode("edge-rate-limit-exceeded")
ErrorCode.RATE_LIMIT_EXCEEDED = ErrorCode("rate-limit-exceeded")
ErrorCode.INTERNAL_ERROR = ErrorCode("internal-error")
ErrorCode.MAINTENANCE = ErrorCode("maintenance")
ErrorCode.US_MODIFY_QUANTITY_NOT_SUPPORTED = ErrorCode("us-modify-quantity-not-supported")
ErrorCode.MAX_ORDER_AMOUNT_EXCEEDED = ErrorCode("max-order-amount-exceeded")
ErrorCode.INVALID_TICK_SIZE = ErrorCode("invalid-tick-size")


class ErrorKind(Enum):
    """A coarse control-flow classification of an API error.

    Callers branch on this small set; the raw :class:`ErrorCode` and request id
    are still carried on the :class:`ApiError`. Unmapped codes fall to ``OTHER``
    (non-retryable).
    """

    RATE_LIMITED = "RATE_LIMITED"
    OPERATION_IN_PROGRESS = "OPERATION_IN_PROGRESS"
    ALREADY_TERMINAL = "ALREADY_TERMINAL"
    ORDER_HOURS_CLOSED = "ORDER_HOURS_CLOSED"
    RESTRICTED = "RESTRICTED"
    OTHER = "OTHER"


# Code -> kind mapping. Anything not listed here classifies as OTHER.
_CODE_KIND: dict[str, ErrorKind] = {
    "edge-rate-limit-exceeded": ErrorKind.RATE_LIMITED,
    "rate-limit-exceeded": ErrorKind.RATE_LIMITED,
    "already-filled": ErrorKind.ALREADY_TERMINAL,
    "already-canceled": ErrorKind.ALREADY_TERMINAL,
    "already-modified": ErrorKind.ALREADY_TERMINAL,
    "already-rejected": ErrorKind.ALREADY_TERMINAL,
    "already-processing": ErrorKind.OPERATION_IN_PROGRESS,
    "request-in-progress": ErrorKind.OPERATION_IN_PROGRESS,
    "order-hours-closed": ErrorKind.ORDER_HOURS_CLOSED,
    "modify-restricted": ErrorKind.RESTRICTED,
    "cancel-restricted": ErrorKind.RESTRICTED,
    "stock-restricted": ErrorKind.RESTRICTED,
}

# Kinds for which retrying may succeed.
_RETRYABLE_KINDS: frozenset[ErrorKind] = frozenset(
    {ErrorKind.RATE_LIMITED, ErrorKind.OPERATION_IN_PROGRESS}
)


class ErrorData(BaseModel):
    """Resolution hints attached to some errors. All fields optional; which
    appear depends on the :class:`ErrorCode`. Unknown keys are preserved."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="allow",
    )

    field: str | None = None
    allowed_values: list[str] | None = None
    tick_size: Dec | None = None
    nearest_prices: list[Dec] | None = None
    retry_after_seconds: int | None = None
    retry_after_at: str | None = None


class ApiError(BaseModel):
    """The error payload inside an ``ErrorResponse``."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
    )

    request_id: RequestId | None = None
    code: ErrorCode
    message: str = ""
    data: ErrorData | None = None

    def kind(self) -> ErrorKind:
        """Classify this error into a coarse :class:`ErrorKind`."""
        return _CODE_KIND.get(self.code.value, ErrorKind.OTHER)

    def is_retryable(self) -> bool:
        """Whether retrying the originating request might succeed."""
        return self.kind() in _RETRYABLE_KINDS
