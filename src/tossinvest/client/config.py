"""Client configuration.

Holds the base URL, OAuth client credentials, and timeout/refresh tuning. The
client secret is stored privately and kept out of ``repr``/logs.
"""

from __future__ import annotations

from dataclasses import dataclass, field

__all__ = ["ClientConfig"]

DEFAULT_BASE_URL = "https://openapi.tossinvest.com"
DEFAULT_TIMEOUT = 30.0
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_TOKEN_SKEW = 60.0


class _Secret:
    """A wrapper that keeps a credential out of ``repr`` / log output."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def expose(self) -> str:
        """Return the raw secret. Call only at the point of use."""
        return self._value

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return "<redacted>"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return "<redacted>"


@dataclass
class ClientConfig:
    """Configuration for the Toss Open API client.

    The client secret is held privately and never appears in ``repr`` or logs.
    Read it back only via :meth:`client_secret`.
    """

    client_id: str
    base_url: str = DEFAULT_BASE_URL
    #: Total request timeout in seconds.
    timeout: float = DEFAULT_TIMEOUT
    #: Connection-establishment timeout in seconds.
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT
    #: How long before token expiry it is proactively refreshed (seconds).
    token_skew: float = DEFAULT_TOKEN_SKEW

    _secret: _Secret = field(init=False, repr=False)

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        token_skew: float = DEFAULT_TOKEN_SKEW,
    ) -> None:
        self.client_id = client_id
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.token_skew = token_skew
        self._secret = _Secret(client_secret)

    def client_secret(self) -> str:
        """Expose the client secret. Call only when building the token request."""
        return self._secret.expose()

    def __repr__(self) -> str:
        return (
            f"ClientConfig(client_id={self.client_id!r}, base_url={self.base_url!r}, "
            f"timeout={self.timeout!r}, connect_timeout={self.connect_timeout!r}, "
            f"token_skew={self.token_skew!r}, client_secret=<redacted>)"
        )
