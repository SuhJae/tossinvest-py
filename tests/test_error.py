"""Tests for the error code taxonomy and error payload."""

from __future__ import annotations

from decimal import Decimal

from tossinvest.model.error import ApiError, ErrorCode, ErrorData, ErrorKind
from tossinvest.model.scalar import Dec


def test_known_error_codes() -> None:
    assert ErrorCode.RATE_LIMIT_EXCEEDED.value == "rate-limit-exceeded"
    assert ErrorCode.RATE_LIMIT_EXCEEDED.is_known
    assert ErrorCode.US_MODIFY_QUANTITY_NOT_SUPPORTED.value == "us-modify-quantity-not-supported"
    assert ErrorCode.INVALID_TICK_SIZE.is_known


def test_unknown_error_code_preserved() -> None:
    parsed = ApiError.model_validate({"code": "some-new-code"})
    assert parsed.code.value == "some-new-code"
    assert not parsed.code.is_known
    assert parsed.code == "some-new-code"


def test_api_error_kind_mapping() -> None:
    rl = ApiError.model_validate({"code": "rate-limit-exceeded"})
    assert rl.kind() is ErrorKind.RATE_LIMITED
    assert rl.is_retryable()

    edge = ApiError.model_validate({"code": "edge-rate-limit-exceeded"})
    assert edge.kind() is ErrorKind.RATE_LIMITED

    terminal = ApiError.model_validate({"code": "already-filled"})
    assert terminal.kind() is ErrorKind.ALREADY_TERMINAL
    assert not terminal.is_retryable()

    inprog = ApiError.model_validate({"code": "request-in-progress"})
    assert inprog.kind() is ErrorKind.OPERATION_IN_PROGRESS
    assert inprog.is_retryable()

    hours = ApiError.model_validate({"code": "order-hours-closed"})
    assert hours.kind() is ErrorKind.ORDER_HOURS_CLOSED
    assert not hours.is_retryable()

    restricted = ApiError.model_validate({"code": "cancel-restricted"})
    assert restricted.kind() is ErrorKind.RESTRICTED


def test_api_error_unknown_kind_is_other() -> None:
    err = ApiError.model_validate({"code": "totally-unknown"})
    assert err.kind() is ErrorKind.OTHER
    assert not err.is_retryable()

    forbidden = ApiError.model_validate({"code": "forbidden"})
    assert forbidden.kind() is ErrorKind.OTHER


def test_error_data_optional_and_dec() -> None:
    data = ErrorData.model_validate(
        {
            "field": "price",
            "tickSize": "0.01",
            "nearestPrices": ["100.00", "100.01"],
            "retryAfterSeconds": 5,
        }
    )
    assert data.field == "price"
    assert data.tick_size == Dec("0.01")
    assert data.tick_size is not None
    assert data.tick_size.value == Decimal("0.01")
    assert data.nearest_prices == [Dec("100.00"), Dec("100.01")]
    assert data.retry_after_seconds == 5
    assert data.allowed_values is None


def test_error_data_extra_keys_allowed() -> None:
    data = ErrorData.model_validate({"field": "x", "somethingNew": 99, "anotherHint": "z"})
    assert data.field == "x"
    dumped = data.model_dump(by_alias=True)
    assert dumped["somethingNew"] == 99
    assert dumped["anotherHint"] == "z"


def test_api_error_with_data() -> None:
    err = ApiError.model_validate(
        {
            "requestId": "abc",
            "code": "invalid-tick-size",
            "message": "bad tick",
            "data": {"tickSize": "0.05"},
        }
    )
    assert err.code is ErrorCode.INVALID_TICK_SIZE or err.code == ErrorCode.INVALID_TICK_SIZE
    assert err.data is not None
    assert err.data.tick_size == Dec("0.05")
    assert err.request_id == "abc"
