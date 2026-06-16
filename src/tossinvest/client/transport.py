"""The mockable transport seam.

A :class:`Transport` turns an :class:`httpx.Request` into an :class:`httpx.Response`.
The only implementation that touches a socket is :class:`HttpxTransport`; tests
swap in :class:`MockTransport` (or use ``respx`` directly).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol, runtime_checkable

import httpx

from tossinvest.client.config import ClientConfig
from tossinvest.client.errors import TransportError

__all__ = ["Transport", "HttpxTransport", "MockTransport"]


@runtime_checkable
class Transport(Protocol):
    """The transport boundary: execute a request, return a response."""

    async def execute(self, request: httpx.Request) -> httpx.Response:
        """Send ``request`` and return the raw response.

        Raises :class:`~tossinvest.client.errors.TransportError` on a
        transport-level failure (timeout, connection error, invalid URL).
        """
        ...

    async def aclose(self) -> None:
        """Release any underlying resources."""
        ...


class HttpxTransport:
    """The default :class:`httpx.AsyncClient`-backed transport.

    Maps httpx exceptions onto :class:`~tossinvest.client.errors.TransportError`,
    marking timeouts and connection failures as transient (retryable).
    """

    def __init__(
        self,
        config: ClientConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._config = config
        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            timeout = httpx.Timeout(config.timeout, connect=config.connect_timeout)
            self._client = httpx.AsyncClient(base_url=config.base_url, timeout=timeout)
            self._owns_client = True

    @property
    def client(self) -> httpx.AsyncClient:
        """The wrapped httpx client (e.g. to attach a ``base_url`` or build requests)."""
        return self._client

    async def execute(self, request: httpx.Request) -> httpx.Response:
        try:
            return await self._client.send(request)
        except httpx.TimeoutException as exc:
            raise TransportError(f"request timed out: {exc}", transient=True) from exc
        except httpx.ConnectError as exc:
            raise TransportError(f"connection error: {exc}", transient=True) from exc
        except httpx.InvalidURL as exc:
            raise TransportError(f"invalid url: {exc}", transient=False) from exc
        except httpx.TransportError as exc:
            raise TransportError(f"transport error: {exc}", transient=True) from exc
        except httpx.HTTPError as exc:
            raise TransportError(f"http error: {exc}", transient=False) from exc

    async def aclose(self) -> None:
        """Close the underlying client if this transport owns it."""
        if self._owns_client:
            await self._client.aclose()


Handler = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]


class MockTransport:
    """An in-memory transport for tests.

    Supply a ``handler`` callable mapping a request to a response (sync or async).
    Every executed request is recorded on :attr:`requests`, and :attr:`call_count`
    counts invocations — useful for asserting single-flight behavior. A handler
    may raise :class:`~tossinvest.client.errors.TransportError` to simulate a
    transport failure.
    """

    def __init__(self, handler: Handler) -> None:
        self._handler = handler
        self.requests: list[httpx.Request] = []
        self.closed = False

    @property
    def call_count(self) -> int:
        """Number of times :meth:`execute` has been invoked."""
        return len(self.requests)

    async def execute(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        result = self._handler(request)
        if isinstance(result, httpx.Response):
            response = result
        else:
            response = await result
        # httpx needs a request bound to the response for `.url`, raise_for_status, etc.
        if getattr(response, "_request", None) is None:
            response.request = request
        return response

    async def aclose(self) -> None:
        self.closed = True
