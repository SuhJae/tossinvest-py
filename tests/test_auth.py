"""Tests for TokenManager: single-flight, proactive refresh, reactive invalidate."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from tossinvest.client.auth import TokenManager
from tossinvest.client.config import ClientConfig
from tossinvest.client.errors import AuthError
from tossinvest.client.transport import MockTransport


def _config(**kw: object) -> ClientConfig:
    return ClientConfig("cid", "topsecret", base_url="https://api.test", **kw)  # type: ignore[arg-type]


def _token_response(token: str = "tok-1", expires_in: int = 3600) -> httpx.Response:
    return httpx.Response(200, json={
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": expires_in,
    })


async def test_token_fetches_and_caches() -> None:
    mock = MockTransport(lambda r: _token_response("abc"))
    mgr = TokenManager(mock, _config())

    assert await mgr.token() == "abc"
    assert await mgr.token() == "abc"
    # Second call is served from cache: exactly one HTTP request.
    assert mock.call_count == 1


async def test_token_request_is_form_post_to_oauth_endpoint() -> None:
    mock = MockTransport(lambda r: _token_response())
    mgr = TokenManager(mock, _config())
    await mgr.token()

    req = mock.requests[0]
    assert req.method == "POST"
    assert str(req.url) == "https://api.test/oauth2/token"
    assert req.headers["content-type"] == "application/x-www-form-urlencoded"
    body = req.content.decode()
    assert "grant_type=client_credentials" in body
    assert "client_id=cid" in body
    assert "client_secret=topsecret" in body


async def test_single_flight_concurrent_burst_one_fetch() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    call_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        started.set()
        await release.wait()
        return _token_response("shared")

    mock = MockTransport(handler)
    mgr = TokenManager(mock, _config())

    # Launch a burst before any token exists.
    tasks = [asyncio.create_task(mgr.token()) for _ in range(20)]
    await started.wait()
    # Let the burst pile up on the refresh lock.
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*tasks)

    assert results == ["shared"] * 20
    assert call_count == 1
    assert mock.call_count == 1


async def test_proactive_refresh_when_near_expiry() -> None:
    tokens = iter(["first", "second"])
    mock = MockTransport(lambda r: _token_response(next(tokens), expires_in=10))
    # Skew larger than lifetime => token is always considered stale => refetch each call.
    mgr = TokenManager(mock, _config(token_skew=100.0))

    assert await mgr.token() == "first"
    assert await mgr.token() == "second"
    assert mock.call_count == 2


async def test_invalidate_forces_refetch() -> None:
    tokens = iter(["t1", "t2"])
    mock = MockTransport(lambda r: _token_response(next(tokens)))
    mgr = TokenManager(mock, _config())

    assert await mgr.token() == "t1"
    assert mock.call_count == 1
    mgr.invalidate()
    assert await mgr.token() == "t2"
    assert mock.call_count == 2


async def test_oauth_error_response_raises_auth_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={
            "error": "invalid_client",
            "error_description": "bad secret",
        })

    mgr = TokenManager(MockTransport(handler), _config())
    with pytest.raises(AuthError) as excinfo:
        await mgr.token()
    assert excinfo.value.error == "invalid_client"
    assert excinfo.value.description == "bad secret"


async def test_non_oauth_error_body_raises_auth_error_with_status() -> None:
    mgr = TokenManager(MockTransport(lambda r: httpx.Response(503, text="oops")), _config())
    with pytest.raises(AuthError) as excinfo:
        await mgr.token()
    assert "503" in excinfo.value.error


async def test_secret_not_in_config_repr() -> None:
    cfg = _config()
    assert "topsecret" not in repr(cfg)
    assert "<redacted>" in repr(cfg)
    assert cfg.client_secret() == "topsecret"
