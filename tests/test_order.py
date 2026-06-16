"""Tests for the order request/response models."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from pydantic import TypeAdapter, ValidationError

from tossinvest.model.enums import OrderStatus, OrderType, Side, TimeInForce
from tossinvest.model.order import (
    Order,
    OrderCreateAmountBased,
    OrderCreateQuantityBased,
    OrderCreateRequest,
    OrderModifyRequest,
)
from tossinvest.model.scalar import Dec, IntQty

# --- wire-shape construction -------------------------------------------------


def test_limit_wire() -> None:
    req = OrderCreateRequest.limit("005930", Side.BUY, 10, Dec("70000"))
    assert req.to_wire() == {
        "symbol": "005930",
        "side": "BUY",
        "orderType": "LIMIT",
        "quantity": "10",
        "timeInForce": "DAY",
        "price": "70000",
    }


def test_limit_wire_with_options() -> None:
    req = OrderCreateRequest.limit(
        "AAPL",
        Side.SELL,
        IntQty(5),
        Dec("190.25"),
        time_in_force=TimeInForce.CLS,
        client_order_id="my-key_1",
        confirm_high_value_order=True,
    )
    assert req.to_wire() == {
        "clientOrderId": "my-key_1",
        "symbol": "AAPL",
        "side": "SELL",
        "orderType": "LIMIT",
        "timeInForce": "CLS",
        "quantity": "5",
        "price": "190.25",
        "confirmHighValueOrder": True,
    }


def test_market_wire_no_price() -> None:
    req = OrderCreateRequest.market("005930", Side.SELL, 3)
    wire = req.to_wire()
    assert "price" not in wire
    assert "confirmHighValueOrder" not in wire
    assert wire == {
        "symbol": "005930",
        "side": "SELL",
        "orderType": "MARKET",
        "quantity": "3",
        "timeInForce": "DAY",
    }


def test_market_amount_wire() -> None:
    req = OrderCreateRequest.market_amount("AAPL", Side.BUY, Dec("100.00"))
    wire = req.to_wire()
    assert wire == {
        "symbol": "AAPL",
        "side": "BUY",
        "orderType": "MARKET",
        "orderAmount": "100.00",
    }
    assert "quantity" not in wire


def test_confirm_high_value_omitted_when_false() -> None:
    req = OrderCreateRequest.market("005930", Side.BUY, 1)
    assert "confirmHighValueOrder" not in req.to_wire()


def test_decimal_no_truncation() -> None:
    req = OrderCreateRequest.limit("AAPL", Side.BUY, 1, Dec("123.456789012345"))
    assert req.to_wire()["price"] == "123.456789012345"


# --- illegal combinations ----------------------------------------------------


def test_limit_requires_price() -> None:
    with pytest.raises(ValidationError):
        OrderCreateQuantityBased(
            symbol="005930",
            side=Side.BUY,
            order_type=OrderType.LIMIT,
            quantity=IntQty(1),
        )


def test_market_forbids_price() -> None:
    with pytest.raises(ValidationError):
        OrderCreateQuantityBased(
            symbol="005930",
            side=Side.BUY,
            order_type=OrderType.MARKET,
            quantity=IntQty(1),
            price=Dec("100"),
        )


def test_amount_based_must_be_market() -> None:
    with pytest.raises(ValidationError):
        OrderCreateAmountBased(
            symbol="AAPL",
            side=Side.BUY,
            order_type=OrderType.LIMIT,
            order_amount=Dec("100"),
        )


def test_float_price_rejected() -> None:
    with pytest.raises((TypeError, ValidationError)):
        OrderCreateRequest.limit("005930", Side.BUY, 1, Dec(100.5))  # type: ignore[arg-type]


def test_bad_symbol_rejected() -> None:
    with pytest.raises(ValidationError):
        OrderCreateRequest.limit("not a symbol!", Side.BUY, 1, Dec("100"))


# --- presence-based discriminator -------------------------------------------

_QTY_WIRE = {
    "symbol": "005930",
    "side": "BUY",
    "orderType": "LIMIT",
    "quantity": "10",
    "price": "70000",
}
_AMT_WIRE = {
    "symbol": "AAPL",
    "side": "BUY",
    "orderType": "MARKET",
    "orderAmount": "100.00",
}


def test_discriminator_parses_quantity_variant() -> None:
    adapter = TypeAdapter(OrderCreateQuantityBased)
    parsed = TypeAdapter(OrderCreateRequest).validate_python({"body": _QTY_WIRE})
    assert isinstance(parsed.body, OrderCreateQuantityBased)
    assert parsed.body.quantity == IntQty(10)
    # the inner adapter round-trips too
    assert adapter.validate_python(_QTY_WIRE).price == Dec("70000")


def test_discriminator_parses_amount_variant() -> None:
    parsed = TypeAdapter(OrderCreateRequest).validate_python({"body": _AMT_WIRE})
    assert isinstance(parsed.body, OrderCreateAmountBased)
    assert parsed.body.order_amount == Dec("100.00")


def test_discriminator_round_trip_to_wire() -> None:
    parsed = TypeAdapter(OrderCreateRequest).validate_python({"body": _AMT_WIRE})
    assert parsed.to_wire() == _AMT_WIRE


# --- modify request ----------------------------------------------------------


def test_modify_kr_wire() -> None:
    req = OrderModifyRequest(
        order_type=OrderType.LIMIT, quantity=IntQty(5), price=Dec("71000")
    )
    assert req.to_wire() == {
        "orderType": "LIMIT",
        "quantity": "5",
        "price": "71000",
    }


def test_modify_us_wire_no_quantity() -> None:
    req = OrderModifyRequest(order_type=OrderType.LIMIT, price=Dec("191.50"))
    wire = req.to_wire()
    assert "quantity" not in wire
    assert wire == {"orderType": "LIMIT", "price": "191.50"}


# --- Order round-trip (partial fill on a canceled order) ---------------------


def test_order_round_trip_partial_fill_on_canceled() -> None:
    wire = {
        "orderId": "ord-123",
        "symbol": "005930",
        "side": "SELL",
        "orderType": "LIMIT",
        "timeInForce": "DAY",
        "status": "CANCELED",
        "price": "70000",
        "quantity": "10",
        "currency": "KRW",
        "orderedAt": "2026-06-16T09:30:00+09:00",
        "canceledAt": "2026-06-16T09:35:00+09:00",
        "execution": {
            "filledQuantity": "4",
            "averageFilledPrice": "70010",
            "filledAmount": "280040",
            "commission": "42",
            "tax": "560",
            "filledAt": "2026-06-16T09:31:00+09:00",
            "settlementDate": "2026-06-18",
        },
    }
    order = Order.model_validate(wire)
    assert order.status == OrderStatus.CANCELED
    assert order.has_fills() is True
    assert order.is_fully_filled() is False
    assert order.execution.settlement_date == date(2026, 6, 18)
    # re-serialize == wire
    assert order.model_dump(by_alias=True, mode="json", exclude_none=True) == wire


def test_order_market_no_price_no_fills() -> None:
    wire = {
        "orderId": "ord-9",
        "symbol": "AAPL",
        "side": "BUY",
        "orderType": "MARKET",
        "timeInForce": "DAY",
        "status": "PENDING",
        "quantity": "2",
        "orderAmount": "300.00",
        "currency": "USD",
        "orderedAt": "2026-06-16T22:30:00+09:00",
        "execution": {"filledQuantity": "0"},
    }
    order = Order.model_validate(wire)
    assert order.price is None
    assert order.has_fills() is False
    assert order.order_amount == Dec("300.00")
    # the +09:00 offset is preserved, not normalized to UTC
    assert order.ordered_at == datetime(
        2026, 6, 16, 22, 30, tzinfo=timezone(timedelta(hours=9))
    )


def test_order_unknown_status_preserved() -> None:
    wire = {
        "orderId": "ord-x",
        "symbol": "005930",
        "side": "BUY",
        "orderType": "LIMIT",
        "timeInForce": "DAY",
        "status": "SOME_FUTURE_STATUS",
        "price": "70000",
        "quantity": "1",
        "currency": "KRW",
        "orderedAt": "2026-06-16T09:30:00+09:00",
        "execution": {"filledQuantity": "0"},
    }
    order = Order.model_validate(wire)
    assert order.status.value == "SOME_FUTURE_STATUS"
    assert order.status.is_known is False
    assert order.status.group() is None
