"""The client-layer exception hierarchy.

All client-raised exceptions derive from :class:`TossError`. A structured API
error response (4xx/5xx with the ``{"error": ...}`` envelope) surfaces as
:class:`TossApiError`, which wraps the decoded :class:`~tossinvest.model.ApiError`
and re-exposes its code / request id / data / retryability. Low-level failures
(timeouts, connection errors, malformed responses) raise :class:`TransportError`,
and OAuth/token problems raise :class:`AuthError`.
"""

from __future__ import annotations

from tossinvest.model import ApiError, ErrorCode, ErrorData, ErrorKind, RequestId

__all__ = ["TossError", "TossApiError", "TransportError", "AuthError"]


class TossError(Exception):
    """Base class for every error raised by the client."""


class TransportError(TossError):
    """A transport-level failure before any HTTP response was interpreted.

    Covers timeouts, connection errors, invalid URLs, and undecodable bodies.
    ``is_transient`` indicates whether a retry might succeed.
    """

    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient

    @property
    def is_transient(self) -> bool:
        """Whether retrying the request might succeed."""
        return self.transient


class AuthError(TossError):
    """An OAuth2 token-endpoint error.

    The token endpoint uses the OAuth2 error format (``{"error", "error_description"}``),
    not the API envelope, so this is kept distinct from :class:`TossApiError`.
    """

    def __init__(self, error: str, description: str | None = None) -> None:
        msg = f"oauth2 error: {error}"
        if description:
            msg = f"{msg} ({description})"
        super().__init__(msg)
        self.error = error
        self.description = description


class TossApiError(TossError):
    """A structured API error response (the ``{"error": ApiError}`` envelope).

    Wraps the decoded model :class:`~tossinvest.model.ApiError` and carries the
    HTTP status. The code, request id, data, kind, and retryability are exposed
    directly so callers can branch without reaching into ``.error``.
    """

    def __init__(self, error: ApiError, *, status: int) -> None:
        super().__init__(f"api error {status} [{error.code}]: {error.message}")
        self.error = error
        self.status = status

    @property
    def code(self) -> ErrorCode:
        """The raw API error code (open enum; unknown codes preserved)."""
        return self.error.code

    @property
    def request_id(self) -> RequestId | None:
        """The server-assigned request id, if present."""
        return self.error.request_id

    @property
    def message(self) -> str:
        """The human-readable error message."""
        return self.error.message

    @property
    def data(self) -> ErrorData | None:
        """Structured resolution hints attached to the error, if any."""
        return self.error.data

    def kind(self) -> ErrorKind:
        """Coarse control-flow classification of the error."""
        return self.error.kind()

    @property
    def is_retryable(self) -> bool:
        """Whether retrying the originating request might succeed.

        A 5xx status is retryable regardless of the (often absent) code mapping;
        otherwise this defers to the model's code-based classification.
        """
        if 500 <= self.status <= 599:
            return True
        return self.error.is_retryable()
