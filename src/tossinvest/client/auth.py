"""OAuth2 client-credentials authentication.

A :class:`TokenManager` fetches and caches an access token via the
``client_credentials`` grant, refreshing proactively (with a skew margin before
expiry) and coalescing concurrent callers into a single token request
(single-flight). After a reactive 401, call :meth:`TokenManager.invalidate`.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING

import httpx

from tossinvest.client.config import ClientConfig
from tossinvest.client.errors import AuthError, TransportError
from tossinvest.rate import RateLimiterRegistry, RateLimitGroup

if TYPE_CHECKING:
    from tossinvest.client.transport import Transport

__all__ = ["TokenManager", "StoredToken"]

_TOKEN_PATH = "/oauth2/token"


class StoredToken:
    """A cached access token plus its absolute monotonic expiry deadline."""

    __slots__ = ("access_token", "expires_at")

    def __init__(self, access_token: str, expires_at: float) -> None:
        self.access_token = access_token
        #: Expiry as a ``time.monotonic()`` deadline (seconds).
        self.expires_at = expires_at


class TokenManager:
    """Manages an OAuth2 access token with proactive refresh and single-flight.

    A burst of concurrent :meth:`token` callers triggers exactly one HTTP token
    request: the first acquires the refresh lock and fetches; the rest wait on
    the lock and then observe the freshly cached token (double-checked).
    """

    def __init__(
        self,
        transport: Transport,
        config: ClientConfig,
        *,
        registry: RateLimiterRegistry | None = None,
    ) -> None:
        self._transport = transport
        self._config = config
        self._registry = registry
        self._lock = asyncio.Lock()
        self._cached: StoredToken | None = None

    def _fresh_token(self) -> str | None:
        """Return the cached token if it is valid beyond the skew margin."""
        tok = self._cached
        if tok is None:
            return None
        if tok.expires_at - self._config.token_skew > time.monotonic():
            return tok.access_token
        return None

    async def token(self) -> str:
        """Return a valid access token, refreshing if necessary (single-flight)."""
        cached = self._fresh_token()
        if cached is not None:
            return cached
        async with self._lock:
            # Another task may have refreshed while we waited for the lock.
            cached = self._fresh_token()
            if cached is not None:
                return cached
            return await self._refresh()

    @property
    def base_url(self) -> str:
        """The normalized API base URL (no trailing slash) from the config."""
        return self._config.base_url

    def invalidate(self) -> None:
        """Drop the cached token (e.g. after a reactive 401)."""
        self._cached = None

    async def _refresh(self) -> str:
        """Fetch a new token from the OAuth2 endpoint and cache it."""
        if self._registry is not None:
            await self._registry.acquire(RateLimitGroup.AUTH)

        request = httpx.Request(
            "POST",
            f"{self._config.base_url}{_TOKEN_PATH}",
            data={
                "grant_type": "client_credentials",
                "client_id": self._config.client_id,
                "client_secret": self._config.client_secret(),
            },
            headers={"Accept": "application/json"},
        )
        # Issued-at is captured before the round-trip so expiry is never overstated.
        issued_at = time.monotonic()
        response = await self._transport.execute(request)

        if response.is_success:
            body = self._decode_json(response)
            access_token = body.get("access_token")
            if not isinstance(access_token, str) or not access_token:
                raise AuthError("invalid_response", "missing access_token")
            expires_in = body.get("expires_in")
            if not isinstance(expires_in, (int, float)):
                raise AuthError("invalid_response", "missing expires_in")
            self._cached = StoredToken(access_token, issued_at + float(expires_in))
            return access_token

        # The token endpoint uses the OAuth2 error format, not the API envelope.
        try:
            err = self._decode_json(response)
        except TransportError:
            raise AuthError(f"http {response.status_code}") from None
        error = err.get("error")
        if not isinstance(error, str):
            raise AuthError(f"http {response.status_code}")
        description = err.get("error_description")
        raise AuthError(error, description if isinstance(description, str) else None)

    @staticmethod
    def _decode_json(response: httpx.Response) -> dict[str, object]:
        try:
            data = json.loads(response.content)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise TransportError(f"failed to decode token response: {exc}") from exc
        if not isinstance(data, dict):
            raise TransportError("token response was not a JSON object")
        return data
