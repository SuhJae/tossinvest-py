"""Tests for the response envelopes."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from tossinvest.model.enums import Currency
from tossinvest.model.envelope import ApiResponse, ErrorResponse
from tossinvest.model.scalar import Dec


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: Currency
    amount: Dec


def test_api_response_generic_decode() -> None:
    wire = {"result": {"currency": "USD", "amount": "1234.56"}}
    resp = ApiResponse[Payload].model_validate(wire)
    assert resp.result.currency == Currency.USD
    assert resp.result.amount == Dec("1234.56")


def test_api_response_generic_scalar() -> None:
    resp = ApiResponse[Dec].model_validate({"result": "9.99"})
    assert resp.result == Dec("9.99")
    assert resp.model_dump(mode="json") == {"result": "9.99"}


def test_api_response_roundtrip() -> None:
    wire = {"result": {"currency": "KRW", "amount": "1000"}}
    resp = ApiResponse[Payload].model_validate(wire)
    assert resp.model_dump(mode="json") == wire


def test_error_response_decode() -> None:
    wire = {
        "error": {
            "requestId": "req-123",
            "code": "order-not-found",
            "message": "no such order",
        }
    }
    resp = ErrorResponse.model_validate(wire)
    assert resp.error.code.value == "order-not-found"
    assert resp.error.request_id == "req-123"
    assert resp.error.message == "no such order"
