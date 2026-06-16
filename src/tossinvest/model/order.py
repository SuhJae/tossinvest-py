"""Order domain: request bodies, the order record + execution, operation responses.

``OrderCreateRequest`` is the trickiest shape. On the wire it is a ``oneOf`` with
**no discriminator field**: the body is simply the inner object. There are two
variants:

* quantity-based (KR + US) — carries ``quantity`` (integer shares) and, for
  ``LIMIT``, a ``price``.
* amount-based (US ``MARKET`` only) — carries ``orderAmount`` (USD) instead of a
  quantity.

To keep "price on a market order" and "limit without a price" unrepresentable on
the happy path, the only public constructors are the
:meth:`~OrderCreateRequest.limit` / :meth:`~OrderCreateRequest.market` /
:meth:`~OrderCreateRequest.market_amount` classmethods. Deserialization picks the
variant by **presence** (``quantity`` vs ``orderAmount``) via a pydantic
``Discriminator`` callable.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Tag,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from tossinvest.model.enums import Currency, OrderStatus, OrderType, Side, TimeInForce
from tossinvest.model.newtype import ClientOrderId, Cursor, OrderId, Symbol
from tossinvest.model.scalar import Dec, IntQty, OpenStr


def _open_str_value(value: Any) -> Any:
    """Coerce an already-constructed :class:`OpenStr` to its raw wire string.

    Phase-1 ``OpenStr`` only accepts ``str`` on the validation boundary, so when a
    caller passes an enum *instance* (e.g. ``Side.BUY``) into a request model we
    unwrap it to its ``.value`` first. A plain string passes through unchanged.
    """
    if isinstance(value, OpenStr):
        return value.value
    return value

__all__ = [
    "OrderCreateRequest",
    "OrderCreateQuantityBased",
    "OrderCreateAmountBased",
    "OrderModifyRequest",
    "Order",
    "OrderExecution",
    "OrderResponse",
    "OrderOperationResponse",
    "PaginatedOrderResponse",
]


# --- request bodies ----------------------------------------------------------

# Request models populate from snake_case kwargs internally but must emit/parse
# camelCase on the wire; extra keys are forbidden so a stray field is caught.
_REQUEST_CONFIG = ConfigDict(
    alias_generator=to_camel,
    populate_by_name=True,
    extra="forbid",
)


class OrderCreateQuantityBased(BaseModel):
    """Quantity-based create body (KR + US)."""

    model_config = _REQUEST_CONFIG

    symbol: Symbol
    side: Side
    order_type: OrderType
    quantity: IntQty
    client_order_id: ClientOrderId | None = None
    time_in_force: TimeInForce | None = None
    price: Dec | None = None
    confirm_high_value_order: bool = False

    _unwrap = field_validator("side", "order_type", "time_in_force", mode="before")(
        _open_str_value
    )

    @model_validator(mode="after")
    def _check_price_for_order_type(self) -> OrderCreateQuantityBased:
        if self.order_type == OrderType.LIMIT and self.price is None:
            raise ValueError("a LIMIT order requires a price")
        if self.order_type == OrderType.MARKET and self.price is not None:
            raise ValueError("a MARKET order must not carry a price")
        return self


class OrderCreateAmountBased(BaseModel):
    """Amount-based create body (US ``MARKET`` only)."""

    model_config = _REQUEST_CONFIG

    symbol: Symbol
    side: Side
    order_type: OrderType
    order_amount: Dec
    client_order_id: ClientOrderId | None = None
    confirm_high_value_order: bool = False

    _unwrap = field_validator("side", "order_type", mode="before")(_open_str_value)

    @model_validator(mode="after")
    def _check_market_only(self) -> OrderCreateAmountBased:
        if self.order_type != OrderType.MARKET:
            raise ValueError("an amount-based order must be MARKET")
        return self


def _create_discriminator(value: Any) -> str:
    """Pick the create-request variant by presence of ``quantity`` vs ``orderAmount``.

    Accepts either a mapping (raw wire JSON, camelCase or snake_case) or an
    already-constructed model instance.
    """
    if isinstance(value, OrderCreateAmountBased):
        return "amount"
    if isinstance(value, OrderCreateQuantityBased):
        return "quantity"
    if isinstance(value, dict):
        if "quantity" in value:
            return "quantity"
        if "orderAmount" in value or "order_amount" in value:
            return "amount"
        raise ValueError(
            "order create body must contain either 'quantity' or 'orderAmount'"
        )
    raise ValueError(f"cannot discriminate order create body of type {type(value).__name__}")


_OrderCreateBody = Annotated[
    Annotated[OrderCreateQuantityBased, Tag("quantity")]
    | Annotated[OrderCreateAmountBased, Tag("amount")],
    Discriminator(_create_discriminator),
]


class OrderCreateRequest(BaseModel):
    """A create-order request.

    Construct via the :meth:`limit`, :meth:`market`, or :meth:`market_amount`
    classmethods — these are the only public happy-path constructors. The body is
    serialized as the bare inner object (no wrapper / discriminator field); use
    :meth:`to_wire` to produce the exact JSON dict.
    """

    model_config = ConfigDict(extra="forbid")

    body: _OrderCreateBody

    # -- constructors -----------------------------------------------------
    @classmethod
    def limit(
        cls,
        symbol: str,
        side: Side,
        quantity: IntQty | int,
        price: Dec,
        *,
        time_in_force: TimeInForce = TimeInForce.DAY,
        client_order_id: str | None = None,
        confirm_high_value_order: bool = False,
    ) -> OrderCreateRequest:
        """A limit order (KR or US): ``quantity`` shares at ``price``."""
        return cls(
            body=OrderCreateQuantityBased(
                symbol=symbol,
                side=side,
                order_type=OrderType.LIMIT,
                quantity=IntQty(quantity),
                price=price,
                time_in_force=time_in_force,
                client_order_id=client_order_id,
                confirm_high_value_order=confirm_high_value_order,
            )
        )

    @classmethod
    def market(
        cls,
        symbol: str,
        side: Side,
        quantity: IntQty | int,
        *,
        time_in_force: TimeInForce = TimeInForce.DAY,
        client_order_id: str | None = None,
        confirm_high_value_order: bool = False,
    ) -> OrderCreateRequest:
        """A market order (KR or US): ``quantity`` shares at market."""
        return cls(
            body=OrderCreateQuantityBased(
                symbol=symbol,
                side=side,
                order_type=OrderType.MARKET,
                quantity=IntQty(quantity),
                price=None,
                time_in_force=time_in_force,
                client_order_id=client_order_id,
                confirm_high_value_order=confirm_high_value_order,
            )
        )

    @classmethod
    def market_amount(
        cls,
        symbol: str,
        side: Side,
        order_amount: Dec,
        *,
        client_order_id: str | None = None,
        confirm_high_value_order: bool = False,
    ) -> OrderCreateRequest:
        """An amount-based US ``MARKET`` order: spend ``order_amount`` USD."""
        return cls(
            body=OrderCreateAmountBased(
                symbol=symbol,
                side=side,
                order_type=OrderType.MARKET,
                order_amount=order_amount,
                client_order_id=client_order_id,
                confirm_high_value_order=confirm_high_value_order,
            )
        )

    # -- wire -------------------------------------------------------------
    def to_wire(self) -> dict[str, Any]:
        """Produce the exact JSON request body (camelCase, None omitted).

        ``confirmHighValueOrder`` is included only when ``True`` — the server
        treats a missing flag as ``false``.
        """
        body = self.body
        wire = body.model_dump(by_alias=True, exclude_none=True, mode="json")
        if not body.confirm_high_value_order:
            wire.pop("confirmHighValueOrder", None)
        return wire


class OrderModifyRequest(BaseModel):
    """A modify-order request.

    KR requires ``quantity``; US forbids it (price-only) — that distinction is
    enforced at the call site (it depends on the order's market), so it is left as
    a runtime note here.
    """

    model_config = _REQUEST_CONFIG

    order_type: OrderType
    quantity: IntQty | None = None
    price: Dec | None = None
    confirm_high_value_order: bool = False

    _unwrap = field_validator("order_type", mode="before")(_open_str_value)

    def to_wire(self) -> dict[str, Any]:
        """Produce the exact JSON request body (camelCase, None omitted)."""
        wire = self.model_dump(by_alias=True, exclude_none=True, mode="json")
        if not self.confirm_high_value_order:
            wire.pop("confirmHighValueOrder", None)
        return wire


# --- response models ---------------------------------------------------------

_RESPONSE_CONFIG = ConfigDict(
    alias_generator=to_camel,
    populate_by_name=True,
    extra="forbid",
)


class OrderExecution(BaseModel):
    """Execution result attached to an order.

    Fills are present even on terminal statuses; ``filled_quantity`` is always
    present (``"0"`` when nothing filled).
    """

    model_config = _RESPONSE_CONFIG

    filled_quantity: Dec
    average_filled_price: Dec | None = None
    filled_amount: Dec | None = None
    commission: Dec | None = None
    tax: Dec | None = None
    filled_at: datetime | None = None
    settlement_date: date | None = None


class Order(BaseModel):
    """A full order record (from ``GET /orders`` or ``GET /orders/{id}``)."""

    model_config = _RESPONSE_CONFIG

    order_id: OrderId
    symbol: str
    side: Side
    order_type: OrderType
    time_in_force: TimeInForce
    status: OrderStatus
    quantity: Dec
    currency: Currency
    ordered_at: datetime
    execution: OrderExecution
    price: Dec | None = None
    order_amount: Dec | None = None
    canceled_at: datetime | None = None

    def has_fills(self) -> bool:
        """``True`` if any quantity has filled (orthogonal to status)."""
        return self.execution.filled_quantity.value > 0

    def is_fully_filled(self) -> bool:
        """``True`` if the entire ordered quantity has filled."""
        return self.execution.filled_quantity.value == self.quantity.value


class OrderResponse(BaseModel):
    """Response to a create-order request."""

    model_config = _RESPONSE_CONFIG

    order_id: OrderId
    client_order_id: ClientOrderId | None = None


class OrderOperationResponse(BaseModel):
    """Response to a modify/cancel request.

    The ``order_id`` is a **new** identifier, distinct from the original order's id.
    """

    model_config = _RESPONSE_CONFIG

    order_id: OrderId


class PaginatedOrderResponse(BaseModel):
    """A page of orders.

    For ``status=OPEN`` the whole open set is returned in one page
    (``next_cursor`` is ``None``, ``has_next`` is ``False``).
    """

    model_config = _RESPONSE_CONFIG

    orders: list[Order]
    has_next: bool
    next_cursor: Cursor | None = None
