"""Tests for the transport seam: HttpxTransport error mapping and MockTransport."""

from __future__ import annotations

import httpx
import pytest

from tossinvest.client.config import ClientConfig
from tossinvest.client.errors import TransportError
from tossinvest.client.transport import HttpxTransport, MockTransport, Transport


def _config() -> ClientConfig:
    return ClientConfig("cid", "secret", base_url="https://api.test")


async def test_mock_transport_returns_response_and_records() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    mock = MockTransport(handler)
    req = httpx.Request("GET", "https://api.test/prices")
    resp = await mock.execute(req)

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert mock.call_count == 1
    assert mock.requests[0] is req
    # The response is bound to the originating request.
    assert resp.request is req


async def test_mock_transport_async_handler() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201)

    mock = MockTransport(handler)
    resp = await mock.execute(httpx.Request("POST", "https://api.test/orders"))
    assert resp.status_code == 201


async def test_mock_transport_aclose() -> None:
    mock = MockTransport(lambda r: httpx.Response(200))
    assert mock.closed is False
    await mock.aclose()
    assert mock.closed is True


def test_mock_transport_satisfies_protocol() -> None:
    mock = MockTransport(lambda r: httpx.Response(200))
    assert isinstance(mock, Transport)


async def test_httpx_transport_success() -> None:
    def app(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"hello": "world"})

    inner = httpx.AsyncClient(base_url="https://api.test", transport=httpx.MockTransport(app))
    transport = HttpxTransport(_config(), client=inner)
    try:
        req = inner.build_request("GET", "/prices")
        resp = await transport.execute(req)
        assert resp.json() == {"hello": "world"}
    finally:
        await transport.aclose()
        await inner.aclose()


async def test_httpx_transport_maps_timeout_to_transient() -> None:
    def app(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    inner = httpx.AsyncClient(base_url="https://api.test", transport=httpx.MockTransport(app))
    transport = HttpxTransport(_config(), client=inner)
    try:
        req = inner.build_request("GET", "/prices")
        with pytest.raises(TransportError) as excinfo:
            await transport.execute(req)
        assert excinfo.value.is_transient is True
    finally:
        await inner.aclose()


async def test_httpx_transport_maps_connect_error_to_transient() -> None:
    def app(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    inner = httpx.AsyncClient(base_url="https://api.test", transport=httpx.MockTransport(app))
    transport = HttpxTransport(_config(), client=inner)
    try:
        req = inner.build_request("GET", "/prices")
        with pytest.raises(TransportError) as excinfo:
            await transport.execute(req)
        assert excinfo.value.is_transient is True
    finally:
        await inner.aclose()


async def test_httpx_transport_owns_client_aclose() -> None:
    transport = HttpxTransport(_config())
    assert transport.client.is_closed is False
    await transport.aclose()
    assert transport.client.is_closed is True
