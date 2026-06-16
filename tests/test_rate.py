"""Tests for the L0.5 rate layer.

Ports the burst-on-decrease regression suite and the AIMD control-law tests from the
Rust reference (``crates/tossinvest-rate``), plus group/peak-window and registry tests.
"""

from __future__ import annotations

import time
from datetime import time as wall_time

from tossinvest.rate import (
    AimdConfig,
    ControllerState,
    DynamicLimiter,
    RateLimited,
    RateLimiterRegistry,
    RateLimitGroup,
    RateLimitHeaders,
    ServerError,
    Success,
    Timeout,
    apply_feedback,
    effective_tps,
    is_morning_peak,
    parse_retry_after,
)

APPROX = 1e-9


def cfg() -> AimdConfig:
    return AimdConfig()


def drain(dl: DynamicLimiter) -> int:
    n = 0
    while dl.check():
        n += 1
        if n > 1000:
            break
    return n


# --------------------------------------------------------------------------- #
# groups + peak window
# --------------------------------------------------------------------------- #


def test_tps_table_matches_spec() -> None:
    assert RateLimitGroup.ACCOUNT.base_tps == 1
    assert RateLimitGroup.MARKET_DATA.base_tps == 10
    assert RateLimitGroup.ORDER.base_tps == 6
    assert RateLimitGroup.ORDER.peak_tps == 3
    assert RateLimitGroup.ORDER_INFO.peak_tps == 3
    assert RateLimitGroup.MARKET_DATA.peak_tps == 10


def test_peak_window_boundaries() -> None:
    def at(h: int, m: int) -> wall_time:
        return wall_time(h, m, 0)

    assert not is_morning_peak(at(8, 59))
    assert is_morning_peak(at(9, 0))
    assert is_morning_peak(at(9, 9))
    assert not is_morning_peak(at(9, 10))
    assert effective_tps(RateLimitGroup.ORDER, at(9, 5)) == 3
    assert effective_tps(RateLimitGroup.ORDER, at(10, 0)) == 6
    assert effective_tps(RateLimitGroup.STOCK, at(9, 5)) == 5


# --------------------------------------------------------------------------- #
# AIMD control law (apply_feedback)
# --------------------------------------------------------------------------- #


def test_rate_limited_decreases_multiplicatively() -> None:
    s = ControllerState(effective_tps=6.0)
    new = apply_feedback(
        s, RateLimited(retry_after=None, headers=RateLimitHeaders()), 6.0, time.monotonic(), cfg()
    )
    assert new is not None and abs(new - 3.6) < APPROX  # 6 * 0.6
    assert abs(s.effective_tps - 3.6) < APPROX


def test_retry_after_parks_the_group() -> None:
    s = ControllerState(effective_tps=6.0)
    now = time.monotonic()
    apply_feedback(s, RateLimited(retry_after=2.0, headers=RateLimitHeaders()), 6.0, now, cfg())
    assert s.parked_until is not None
    assert s.parked_until > now


def test_hard_decrease_respects_its_own_cooldown() -> None:
    s = ControllerState(effective_tps=6.0)
    t0 = 1000.0
    apply_feedback(s, RateLimited(), 6.0, t0, cfg())
    after_first = s.effective_tps
    again = apply_feedback(s, RateLimited(), 6.0, t0 + 0.100, cfg())
    assert again is None
    assert abs(s.effective_tps - after_first) < APPROX


def test_hard_429_not_suppressed_by_recent_soft_decrease() -> None:
    s = ControllerState(effective_tps=10.0)
    t0 = 1000.0
    apply_feedback(s, Timeout(), 10.0, t0, cfg())  # 10 -> 8
    assert abs(s.effective_tps - 8.0) < APPROX
    new = apply_feedback(s, RateLimited(), 10.0, t0 + 0.100, cfg())  # 8 -> 4.8
    assert new is not None and abs(new - 4.8) < APPROX


def test_ratelimited_with_header_adopts_not_double_penalizes() -> None:
    s = ControllerState(effective_tps=10.0)
    new = apply_feedback(
        s, RateLimited(headers=RateLimitHeaders(limit=8)), 10.0, time.monotonic(), cfg()
    )
    assert new is not None and abs(new - 8.0) < APPROX  # adopt 8, not 4.8


def test_success_recovers_additively_up_to_ceiling() -> None:
    s = ControllerState(effective_tps=3.0)
    t = 1000.0
    for _ in range(10):
        apply_feedback(s, Success(), 6.0, t, cfg())
        t += 3.0
    assert abs(s.effective_tps - 6.0) < APPROX  # never exceeds the ceiling


def test_header_limit_is_authoritative_on_success() -> None:
    s = ControllerState(effective_tps=6.0)
    new = apply_feedback(
        s, Success(headers=RateLimitHeaders(limit=2)), 6.0, time.monotonic(), cfg()
    )
    assert new is not None and abs(new - 2.0) < APPROX


def test_peak_window_ceiling_drop_applies_on_success() -> None:
    s = ControllerState(effective_tps=6.0)
    new = apply_feedback(s, Success(), 3.0, time.monotonic(), cfg())
    assert new is not None and abs(new - 3.0) < APPROX
    assert abs(s.effective_tps - 3.0) < APPROX


def test_never_drops_below_floor() -> None:
    s = ControllerState(effective_tps=1.2)
    t = 1000.0
    for _ in range(10):
        apply_feedback(s, RateLimited(), 6.0, t, cfg())
        t += 1.0
    assert s.effective_tps >= cfg().floor_tps
    assert abs(s.effective_tps - 1.0) < APPROX


def test_timeout_decreases_softly() -> None:
    s = ControllerState(effective_tps=10.0)
    new = apply_feedback(s, Timeout(), 10.0, time.monotonic(), cfg())
    assert new is not None and abs(new - 8.0) < APPROX  # 10 * 0.8


def test_server_error_decreases_softly() -> None:
    s = ControllerState(effective_tps=10.0)
    new = apply_feedback(s, ServerError(), 10.0, time.monotonic(), cfg())
    assert new is not None and abs(new - 8.0) < APPROX


def test_small_drifts_accumulate_in_effective_tps() -> None:
    s = ControllerState(effective_tps=5.0)
    new = apply_feedback(s, Success(), 5.05, time.monotonic(), cfg())
    assert new is not None and abs(new - 5.05) < APPROX
    assert abs(s.effective_tps - 5.05) < APPROX


def test_three_429s_halve_then_recover_to_baseline() -> None:
    # 3x429 ratchets down (respecting cooldown), then sustained success recovers to the
    # documented baseline ceiling and never beyond.
    s = ControllerState(effective_tps=6.0)
    t = 1000.0
    last = 6.0
    for _ in range(3):
        apply_feedback(s, RateLimited(), 6.0, t, cfg())
        assert s.effective_tps < last
        last = s.effective_tps
        t += cfg().decrease_cooldown + 0.01  # clear the hard cooldown between hits
    assert s.effective_tps < 6.0
    # Recover.
    for _ in range(50):
        apply_feedback(s, Success(), 6.0, t, cfg())
        t += cfg().increase_cooldown + 0.01
    assert abs(s.effective_tps - 6.0) < APPROX


# --------------------------------------------------------------------------- #
# burst-on-decrease (DynamicLimiter, black-box)
# --------------------------------------------------------------------------- #


def test_fresh_build_has_minimal_burst() -> None:
    dl = DynamicLimiter(RateLimitGroup.ORDER, AimdConfig())
    assert drain(dl) == 1, "fresh limiter grants a burst of exactly 1"


def test_hard_429_decrease_leaks_no_burst() -> None:
    dl = DynamicLimiter(RateLimitGroup.ORDER, AimdConfig())
    drain(dl)
    assert not dl.check(), "bucket must be exhausted before feedback"

    noon = wall_time(12, 0, 0)
    before = dl.effective_tps()
    dl.record(RateLimited(), time.monotonic(), noon)
    after = dl.effective_tps()
    assert after < before, f"429 must ratchet DOWN ({before} -> {after})"
    assert drain(dl) == 0, "decrease must not leak a fresh burst"


def test_soft_timeout_decrease_leaks_no_burst() -> None:
    dl = DynamicLimiter(RateLimitGroup.ORDER, AimdConfig())
    drain(dl)
    assert not dl.check()

    noon = wall_time(12, 0, 0)
    before = dl.effective_tps()
    dl.record(Timeout(), time.monotonic(), noon)
    after = dl.effective_tps()
    assert after < before, f"timeout must decrease ({before} -> {after})"
    assert drain(dl) == 0, "soft-signal decrease must not leak a burst"


def test_increase_keeps_its_token() -> None:
    dl = DynamicLimiter(RateLimitGroup.STOCK, AimdConfig())
    noon = wall_time(12, 0, 0)
    dl.record(RateLimited(), time.monotonic(), noon)
    lowered = dl.effective_tps()
    dl.record(Success(headers=RateLimitHeaders(limit=5)), time.monotonic(), noon)
    assert dl.effective_tps() > lowered, "should recover upward"
    assert drain(dl) == 1, "an increase keeps its fresh token"


def test_dynamic_peak_window_clamps_effective_tps() -> None:
    # At 09:05 KST the ORDER ceiling is 3; a success enforces it.
    dl = DynamicLimiter(RateLimitGroup.ORDER, AimdConfig())
    peak = wall_time(9, 5, 0)
    dl.record(Success(), time.monotonic(), peak)
    assert abs(dl.effective_tps() - 3.0) < APPROX


# --------------------------------------------------------------------------- #
# header / Retry-After parsing
# --------------------------------------------------------------------------- #


def test_parse_rate_limit_headers() -> None:
    h = RateLimitHeaders.parse(
        {"X-RateLimit-Limit": "6", "X-RateLimit-Remaining": "2", "X-RateLimit-Reset": "1"}
    )
    assert h.limit == 6
    assert h.remaining == 2
    assert h.reset == 1


def test_parse_rate_limit_headers_missing() -> None:
    h = RateLimitHeaders.parse({})
    assert h.limit is None and h.remaining is None and h.reset is None


def test_parse_retry_after() -> None:
    assert parse_retry_after({"Retry-After": "5"}) == 5.0
    assert parse_retry_after({}) is None
    assert parse_retry_after({"Retry-After": "garbage"}) is None


# --------------------------------------------------------------------------- #
# registry (async)
# --------------------------------------------------------------------------- #


def test_registry_has_all_groups() -> None:
    r = RateLimiterRegistry()
    for g in RateLimitGroup:
        assert r.check(g), f"{g} should have its first token available"


async def test_registry_acquire_grants_first_token_immediately() -> None:
    r = RateLimiterRegistry()
    start = time.monotonic()
    await r.acquire(RateLimitGroup.MARKET_DATA)
    assert time.monotonic() - start < 0.1


async def test_registry_acquire_shapes_subsequent_requests() -> None:
    # ACCOUNT is 1 TPS: the first token is free, the second must wait ~1s.
    r = RateLimiterRegistry()
    await r.acquire(RateLimitGroup.ACCOUNT)
    start = time.monotonic()
    await r.acquire(RateLimitGroup.ACCOUNT)
    elapsed = time.monotonic() - start
    assert elapsed >= 0.9, f"second ACCOUNT permit should be shaped (~1s), got {elapsed}"


def test_set_rate_decrease_drains_burst() -> None:
    r = RateLimiterRegistry()
    # Exhaust the initial token first.
    assert r.check(RateLimitGroup.ORDER)
    assert not r.check(RateLimitGroup.ORDER)
    # Decreasing the rate must not leak a fresh burst.
    r.set_rate(RateLimitGroup.ORDER, 3.0)
    assert not r.check(RateLimitGroup.ORDER)
    assert abs(r.effective_tps(RateLimitGroup.ORDER) - 3.0) < APPROX


def test_set_rate_increase_keeps_token() -> None:
    r = RateLimiterRegistry()
    assert r.check(RateLimitGroup.MARKET_INFO)
    assert not r.check(RateLimitGroup.MARKET_INFO)
    r.set_rate(RateLimitGroup.MARKET_INFO, 10.0)  # increase
    assert r.check(RateLimitGroup.MARKET_INFO), "an increase keeps its fresh token"
