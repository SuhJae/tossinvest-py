"""The two top-level response envelopes.

They are mutually exclusive and selected by HTTP status: 2xx carries
:class:`ApiResponse`, 4xx/5xx carries :class:`ErrorResponse`.
"""

from __future__ import annotations

from typing import Generic, TypeVar

from pydantic import BaseModel, ConfigDict

from tossinvest.model.error import ApiError

__all__ = ["ApiResponse", "ErrorResponse"]

T = TypeVar("T")


class ApiResponse(BaseModel, Generic[T]):
    """Success envelope: ``{ "result": T }``. Each endpoint specializes ``T``."""

    model_config = ConfigDict(extra="forbid")

    result: T


class ErrorResponse(BaseModel):
    """Error envelope: ``{ "error": ApiError }`` (4xx / 5xx responses)."""

    model_config = ConfigDict(extra="forbid")

    error: ApiError
