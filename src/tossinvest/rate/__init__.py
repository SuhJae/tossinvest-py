"""L0.5 rate-limiting layer.

Per-endpoint-group rate-limiting policy for the Toss Securities Open API: the
:class:`RateLimitGroup` set, the documented TPS table, the 09:00-09:10 KST peak window,
a hand-rolled GCRA limiter + registry, and a per-group AIMD :class:`DynamicLimiter`.
"""

from __future__ import annotations

from tossinvest.rate.dynamic import (
    AimdConfig,
    ControllerState,
    DynamicLimiter,
    Feedback,
    RateLimited,
    RateLimitHeaders,
    ServerError,
    Success,
    Timeout,
    apply_feedback,
    parse_retry_after,
)
from tossinvest.rate.groups import (
    RateLimitGroup,
    effective_tps,
    is_morning_peak,
    now_kst,
)
from tossinvest.rate.limiter import GcraLimiter, RateLimiterRegistry

__all__ = [
    # groups
    "RateLimitGroup",
    "effective_tps",
    "is_morning_peak",
    "now_kst",
    # limiter
    "GcraLimiter",
    "RateLimiterRegistry",
    # dynamic
    "AimdConfig",
    "ControllerState",
    "DynamicLimiter",
    "Feedback",
    "Success",
    "RateLimited",
    "ServerError",
    "Timeout",
    "RateLimitHeaders",
    "apply_feedback",
    "parse_retry_after",
]
