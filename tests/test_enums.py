"""Tests for the L0 open enums."""

from __future__ import annotations

from pydantic import TypeAdapter

from tossinvest.model.enums import (
    AccountType,
    Currency,
    LifecycleGroup,
    MarketCountry,
    OrderStatus,
    OrderType,
    RateChangeType,
    Side,
    TimeInForce,
)


def test_known_constants() -> None:
    assert Currency.KRW.value == "KRW"
    assert Currency.USD.value == "USD"
    assert MarketCountry.KR.value == "KR"
    assert Side.BUY.value == "BUY"
    assert OrderType.LIMIT.value == "LIMIT"
    assert TimeInForce.OPG.value == "OPG"
    assert RateChangeType.EQUAL.value == "EQUAL"
    assert AccountType.BROKERAGE.value == "BROKERAGE"


def test_unknown_currency_preserved() -> None:
    ta = TypeAdapter(Currency)
    parsed = ta.validate_python("JPY")
    assert not parsed.is_known
    assert parsed.value == "JPY"
    assert ta.dump_json(parsed) == b'"JPY"'


def test_order_status_open_group() -> None:
    for s in (
        OrderStatus.PENDING,
        OrderStatus.PARTIAL_FILLED,
        OrderStatus.PENDING_CANCEL,
        OrderStatus.PENDING_REPLACE,
    ):
        assert s.is_open()
        assert not s.is_terminal()
        assert s.group() is LifecycleGroup.OPEN


def test_order_status_terminal_group() -> None:
    for s in (
        OrderStatus.FILLED,
        OrderStatus.CANCELED,
        OrderStatus.REJECTED,
        OrderStatus.REPLACED,
        OrderStatus.CANCEL_REJECTED,
        OrderStatus.REPLACE_REJECTED,
    ):
        assert s.is_terminal()
        assert not s.is_open()
        assert s.group() is LifecycleGroup.CLOSED


def test_order_status_ten_known_values() -> None:
    assert len(OrderStatus._KNOWN) == 10


def test_order_status_unknown_group_is_none() -> None:
    unknown = OrderStatus("SOME_FUTURE_STATE")
    assert not unknown.is_known
    assert not unknown.is_open()
    assert not unknown.is_terminal()
    assert unknown.group() is None


def test_order_status_pydantic_roundtrip() -> None:
    ta = TypeAdapter(OrderStatus)
    parsed = ta.validate_python("PARTIAL_FILLED")
    assert parsed == OrderStatus.PARTIAL_FILLED
    assert ta.dump_json(parsed) == b'"PARTIAL_FILLED"'


def test_lifecycle_group_distinct_type() -> None:
    assert LifecycleGroup.OPEN is not OrderStatus.PENDING
    assert LifecycleGroup.OPEN.value == "OPEN"
    assert LifecycleGroup.CLOSED.value == "CLOSED"
