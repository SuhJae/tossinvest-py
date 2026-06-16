"""FX rate and market-calendar (trading-hours) responses.

The KR and US calendars differ **structurally**: KR nests three sessions under
an optional ``integrated`` wrapper (each session independently nullable, with a
single-price-auction sub-window whose placement differs by session — *start* on
the pre/regular sessions, *end* on the after session), whereas US lists four
flat start/end sessions. All session times are expressed in KST, so US sessions
cross midnight into the next KST date.
"""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from tossinvest.model.enums import Currency, RateChangeType
from tossinvest.model.scalar import Dec

__all__ = [
    "ExchangeRate",
    "KrMarketCalendar",
    "KrMarketDay",
    "IntegratedHour",
    "PreMarketSession",
    "RegularMarketSession",
    "AfterMarketSession",
    "UsMarketCalendar",
    "UsMarketDay",
    "UsSession",
]

_CONFIG = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class ExchangeRate(BaseModel):
    """KRW↔USD reference FX rate with a validity window (~1-minute refresh)."""

    model_config = _CONFIG

    base_currency: Currency
    quote_currency: Currency
    rate: Dec
    mid_rate: Dec
    basis_point: Dec
    rate_change_type: RateChangeType
    valid_from: datetime
    valid_until: datetime


# ── KR calendar ──────────────────────────────────────────────────────────────


class PreMarketSession(BaseModel):
    """KR pre-market session (opens with a single-price auction sub-window).

    ``single_price_auction_start_time`` marks the *start* of the opening
    single-price auction window; ``None`` if absent.
    """

    model_config = _CONFIG

    start_time: datetime
    single_price_auction_start_time: datetime | None = None
    end_time: datetime


class RegularMarketSession(BaseModel):
    """KR regular session (includes the closing single-price auction).

    ``single_price_auction_start_time`` marks the *start* of the closing
    single-price auction window (KRX basis); ``None`` if KRX is closed.
    """

    model_config = _CONFIG

    start_time: datetime
    single_price_auction_start_time: datetime | None = None
    end_time: datetime


class AfterMarketSession(BaseModel):
    """KR after-market session (NXT).

    Note the asymmetry: this session reports the *end* of its single-price
    auction sub-window (``single_price_auction_end_time``), not the start;
    ``None`` if absent.
    """

    model_config = _CONFIG

    start_time: datetime
    single_price_auction_end_time: datetime | None = None
    end_time: datetime


class IntegratedHour(BaseModel):
    """Integrated KRX+NXT tradable hours; each session is independently nullable."""

    model_config = _CONFIG

    pre_market: PreMarketSession | None = None
    regular_market: RegularMarketSession | None = None
    after_market: AfterMarketSession | None = None


class KrMarketDay(BaseModel):
    """One KR business day. ``integrated`` is ``None`` on a full holiday."""

    model_config = _CONFIG

    date: date
    integrated: IntegratedHour | None = None


class KrMarketCalendar(BaseModel):
    """Three-business-day KR calendar envelope."""

    model_config = _CONFIG

    today: KrMarketDay
    previous_business_day: KrMarketDay
    next_business_day: KrMarketDay


# ── US calendar ──────────────────────────────────────────────────────────────


class UsSession(BaseModel):
    """A US trading session — a plain start/end window (all four US sessions
    share this shape). Times are KST; ``end_time`` may fall on the next calendar
    day."""

    model_config = _CONFIG

    start_time: datetime
    end_time: datetime


class UsMarketDay(BaseModel):
    """One US business day. Times are in KST (sessions cross midnight). All four
    sessions are ``None`` on a full holiday."""

    model_config = _CONFIG

    date: date
    day_market: UsSession | None = None
    pre_market: UsSession | None = None
    regular_market: UsSession | None = None
    after_market: UsSession | None = None


class UsMarketCalendar(BaseModel):
    """Three-business-day US calendar envelope."""

    model_config = _CONFIG

    today: UsMarketDay
    previous_business_day: UsMarketDay
    next_business_day: UsMarketDay
