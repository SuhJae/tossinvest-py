"""Tests for the API surface and the top-level client.

Covers the status-split decode (success envelope vs error envelope →
``TossApiError``), centralized ``X-Tossinvest-Account`` header injection on
account-scoped calls, and the retry policy: an idempotent GET is retried on a
429 while a non-idempotent ``POST /orders`` without a clientOrderId is not.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from tossinvest.client import ClientConfig, TossApiError, TossClient
from tossinvest.model import Currency, OrderCreateRequest, Side
from tossinvest.model.scalar import Dec

BASE = "https://api.test"


def _config() -> ClientConfig:
    return ClientConfig("cid", "secret", base_url=BASE)


def _mock_token(mock: respx.MockRouter) -> None:
    mock.post(f"{BASE}/oauth2/token").mock(
        return_value=httpx.Response(
            200,
            json={"access_token": "tok-1", "token_type": "Bearer", "expires_in": 3600},
        )
    )


def _ok(result: object) -> httpx.Response:
    return httpx.Response(200, json={"result": result})


def _err(status: int, code: str, message: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": message}})


# ── status-split decode ───────────────────────────────────────────────────────────
@respx.mock
async def test_success_decodes_result() -> None:
    _mock_token(respx.mock)
    respx.get(f"{BASE}/api/v1/prices").mock(
        return_value=_ok(
            [
                {
                    "symbol": "005930",
                    "timestamp": None,
                    "lastPrice": "70000",
                    "currency": "KRW",
                }
            ]
        )
    )
    async with TossClient(_config()) as client:
        prices = await client.prices(["005930"])

    assert len(prices) == 1
    assert prices[0].symbol == "005930"
    assert prices[0].last_price == Dec("70000")


@respx.mock
async def test_error_envelope_raises_toss_api_error() -> None:
    _mock_token(respx.mock)
    respx.get(f"{BASE}/api/v1/orderbook").mock(
        return_value=_err(400, "invalid-symbol", "bad symbol")
    )
    async with TossClient(_config()) as client:
        with pytest.raises(TossApiError) as excinfo:
            await client.orderbook("BOGUS")

    err = excinfo.value
    assert err.status == 400
    assert str(err.code) == "invalid-symbol"
    assert err.message == "bad symbol"


# ── account-header injection ────────────────────────────────────────────────────────
@respx.mock
async def test_account_header_injected_on_account_scoped_call() -> None:
    _mock_token(respx.mock)
    route = respx.get(f"{BASE}/api/v1/holdings").mock(
        return_value=_ok(
            {
                "totalPurchaseAmount": {"krw": "0"},
                "marketValue": {"amount": {"krw": "0"}, "amountAfterCost": {"krw": "0"}},
                "profitLoss": {
                    "amount": {"krw": "0"},
                    "amountAfterCost": {"krw": "0"},
                    "rate": "0",
                    "rateAfterCost": "0",
                },
                "dailyProfitLoss": {"amount": {"krw": "0"}, "rate": "0"},
                "items": [],
            }
        )
    )
    async with TossClient(_config()) as client:
        await client.account(12345).holdings()

    assert route.called
    request = route.calls.last.request
    assert request.headers["X-Tossinvest-Account"] == "12345"
    assert request.headers["Authorization"] == "Bearer tok-1"


@respx.mock
async def test_account_header_absent_on_account_agnostic_call() -> None:
    _mock_token(respx.mock)
    route = respx.get(f"{BASE}/api/v1/accounts").mock(return_value=_ok([]))
    async with TossClient(_config()) as client:
        await client.accounts()

    assert route.called
    assert "X-Tossinvest-Account" not in route.calls.last.request.headers


# ── retry policy ─────────────────────────────────────────────────────────────────────
@respx.mock
async def test_idempotent_get_retried_on_429() -> None:
    _mock_token(respx.mock)
    route = respx.get(f"{BASE}/api/v1/buying-power").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}, json={"error": {}}),
            _ok({"currency": "KRW", "cashBuyingPower": "1000"}),
        ]
    )
    async with TossClient(_config()) as client:
        result = await client.account(1).buying_power(Currency.KRW)

    # Retried once: two calls, second succeeded.
    assert route.call_count == 2
    assert result.currency == Currency.KRW


@respx.mock
async def test_non_idempotent_create_without_client_order_id_not_retried() -> None:
    _mock_token(respx.mock)
    route = respx.post(f"{BASE}/api/v1/orders").mock(
        return_value=httpx.Response(
            429, headers={"Retry-After": "0"}, json={"error": {"code": "rate-limited"}}
        )
    )
    req = OrderCreateRequest.limit("005930", Side.BUY, 10, Dec("70000"))
    async with TossClient(_config()) as client:
        with pytest.raises(TossApiError) as excinfo:
            await client.account(1).create_order(req)

    # No clientOrderId → not idempotent → exactly one attempt despite the 429.
    assert route.call_count == 1
    assert excinfo.value.status == 429


@respx.mock
async def test_create_with_client_order_id_is_retried() -> None:
    _mock_token(respx.mock)
    route = respx.post(f"{BASE}/api/v1/orders").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}, json={"error": {}}),
            _ok({"orderId": "ord-1", "clientOrderId": "cid-1"}),
        ]
    )
    req = OrderCreateRequest.limit("005930", Side.BUY, 10, Dec("70000"), client_order_id="cid-1")
    async with TossClient(_config()) as client:
        result = await client.account(1).create_order(req)

    assert route.call_count == 2
    assert str(result.order_id) == "ord-1"


# ── server error retry ──────────────────────────────────────────────────────────────
@respx.mock
async def test_5xx_retried_then_succeeds() -> None:
    _mock_token(respx.mock)
    route = respx.get(f"{BASE}/api/v1/stocks").mock(
        side_effect=[
            httpx.Response(503, json={"error": {}}),
            _ok([]),
        ]
    )
    async with TossClient(_config()) as client:
        result = await client.stocks(["005930"])

    assert route.call_count == 2
    assert result == []
