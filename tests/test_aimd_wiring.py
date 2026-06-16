"""Tests for the AIMD :class:`DynamicLimiter` feedback wired into ``client.api.call``.

A 429 with ``Retry-After`` parks the group and ratchets its effective rate down
(mirrored onto the static GCRA bucket); a subsequent success recovers it back up
toward the documented baseline. A non-idempotent ``POST /orders`` without a
``clientOrderId`` is still never auto-retried even though the controller observes
the 429 and decreases.
"""

from __future__ import annotations

import httpx
import pytest
import respx

from tossinvest.client import ClientConfig, TossApiError, TossClient
from tossinvest.model import Currency, OrderCreateRequest, Side
from tossinvest.model.scalar import Dec
from tossinvest.rate import RateLimitGroup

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


# ── 429 decreases the rate, a later success recovers it ──────────────────────────────
@respx.mock
async def test_429_parks_and_decreases_then_success_recovers() -> None:
    _mock_token(respx.mock)
    respx.get(f"{BASE}/api/v1/buying-power").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}, json={"error": {}}),
            _ok({"currency": "KRW", "cashBuyingPower": "1000"}),
        ]
    )

    async with TossClient(_config()) as client:
        registry = client.rate_limiters
        dynamic = registry.dynamic(RateLimitGroup.ORDER_INFO)
        baseline = float(RateLimitGroup.ORDER_INFO.base_tps)
        assert dynamic.effective_tps() == pytest.approx(baseline)

        # The single call internally hits the 429 (decrease) then retries to success
        # (recovery). The controller mirrors its effective rate onto the static bucket.
        result = await client.account(1).buying_power(Currency.KRW)

    assert result.currency == Currency.KRW

    # After the 429 the controller decreased, and the retry's success increased it,
    # but it can never exceed the documented ceiling and (after a single hard
    # decrease + one increase step) sits strictly below the baseline.
    eff = dynamic.effective_tps()
    assert eff < baseline
    # The static bucket tracks the controller's effective rate.
    assert registry.effective_tps(RateLimitGroup.ORDER_INFO) == pytest.approx(eff)


@respx.mock
async def test_429_records_decrease_and_park_on_single_response() -> None:
    """A terminal 429 (non-retryable op) still records a decrease + park."""
    _mock_token(respx.mock)
    respx.post(f"{BASE}/api/v1/orders").mock(
        return_value=httpx.Response(
            429,
            headers={"Retry-After": "5"},
            json={"error": {"code": "rate-limited"}},
        )
    )

    req = OrderCreateRequest.limit("005930", Side.BUY, 10, Dec("70000"))
    async with TossClient(_config()) as client:
        registry = client.rate_limiters
        dynamic = registry.dynamic(RateLimitGroup.ORDER)
        baseline = float(RateLimitGroup.ORDER.base_tps)

        with pytest.raises(TossApiError):
            await client.account(1).create_order(req)

        # The 429 decreased the effective rate and parked the group.
        assert dynamic.effective_tps() < baseline
        assert dynamic.parked_until() is not None
        assert registry.effective_tps(RateLimitGroup.ORDER) == pytest.approx(
            dynamic.effective_tps()
        )


# ── non-idempotent create is still not retried ──────────────────────────────────────────
@respx.mock
async def test_non_idempotent_create_still_not_retried_with_aimd() -> None:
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

    # AIMD observed the 429 but the non-idempotent create is never auto-retried.
    assert route.call_count == 1
    assert excinfo.value.status == 429
