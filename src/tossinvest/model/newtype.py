"""Domain newtypes — distinct string/integer aliases plus validating constrained
types for the few identifiers a *user* constructs.

Opaque, server-issued identifiers are plain :func:`typing.NewType` aliases:
mypy treats them as distinct, but at runtime and on the wire they are just
``str`` (or ``int``), with transparent (de)serialization. The server is the
source of truth for these, so no runtime validation is applied.

User-supplied values (a :data:`Symbol` and a :data:`ClientOrderId` in request
bodies) carry pydantic ``StringConstraints`` so a malformed value is rejected
before it reaches the API.
"""

from __future__ import annotations

from typing import Annotated, NewType

from pydantic import StringConstraints

__all__ = [
    "OrderId",
    "ClientOrderId",
    "Cursor",
    "RequestId",
    "IsinCode",
    "AccountSeq",
    "Symbol",
]

# -- opaque server-issued ids (transparent serde, mypy-only distinctness) -----

OrderId = NewType("OrderId", str)
"""An opaque, server-issued order identifier. Modify/cancel mint a *new* one."""

Cursor = NewType("Cursor", str)
"""An opaque pagination cursor."""

RequestId = NewType("RequestId", str)
"""A request identifier (equal to the ``X-Request-Id`` response header)."""

IsinCode = NewType("IsinCode", str)
"""An ISIN code (ISO 6166), e.g. ``KR7005930003``."""

AccountSeq = NewType("AccountSeq", int)
"""An account sequence number — the ``X-Tossinvest-Account`` header value."""

# -- user-constructed, validated constrained types ----------------------------

Symbol = Annotated[
    str,
    StringConstraints(strip_whitespace=False, pattern=r"^[A-Za-z0-9.\-]+$"),
]
"""A security symbol. KR: 6-digit numeric (``005930``); US: ticker (``AAPL``).

Pattern ``^[A-Za-z0-9.\\-]+$`` (non-empty). Used in request bodies; response
fields keep a plain ``str`` (the server is the source of truth)."""

ClientOrderId = Annotated[
    str,
    StringConstraints(min_length=1, max_length=36, pattern=r"^[A-Za-z0-9_\-]+$"),
]
"""A client-supplied idempotency key for order creation (10-minute window).

Pattern ``^[A-Za-z0-9_\\-]+$``, 1..=36 chars."""
