"""Golden round-trip tests for market-data and market-info models."""

from __future__ import annotations

from datetime import datetime, timezone

from tossinvest.model.market_data import (
    Candle,
    CandlePageResponse,
    Orderbook,
    PriceLimit,
    PriceResponse,
    Trade,
)
from tossinvest.model.market_info import (
    ExchangeRate,
    KrMarketCalendar,
    KrMarketDay,
    UsMarketCalendar,
    UsMarketDay,
)
from tossinvest.model.scalar import Dec


def _roundtrip(model: type, wire: dict) -> object:
    obj = model.model_validate(wire)
    assert obj.model_dump(by_alias=True, mode="json") == wire
    return obj


# ── market_data ───────────────────────────────────────────────────────────────


def test_orderbook_roundtrip() -> None:
    wire = {
        "timestamp": "2026-06-16T09:00:00+09:00",
        "currency": "KRW",
        "asks": [
            {"price": "70100", "volume": "12"},
            {"price": "70200", "volume": "34"},
        ],
        "bids": [
            {"price": "70000", "volume": "56"},
            {"price": "69900", "volume": "78"},
        ],
    }
    ob = _roundtrip(Orderbook, wire)
    assert ob.currency == "KRW"
    # asks ascend, bids descend — preserved verbatim.
    assert ob.asks[0].price == Dec("70100")
    assert ob.bids[0].price == Dec("70000")


def test_orderbook_null_timestamp() -> None:
    wire = {
        "timestamp": None,
        "currency": "USD",
        "asks": [],
        "bids": [],
    }
    ob = Orderbook.model_validate(wire)
    assert ob.timestamp is None
    assert ob.model_dump(by_alias=True, mode="json") == wire


def test_price_roundtrip() -> None:
    wire = {
        "symbol": "005930",
        "timestamp": "2026-06-16T15:30:00+09:00",
        "lastPrice": "71500",
        "currency": "KRW",
    }
    p = _roundtrip(PriceResponse, wire)
    assert p.symbol == "005930"
    assert p.last_price == Dec("71500")
    assert p.timestamp == datetime(2026, 6, 16, 15, 30, tzinfo=_kst())


def test_price_null_timestamp() -> None:
    wire = {
        "symbol": "AAPL",
        "timestamp": None,
        "lastPrice": "201.23",
        "currency": "USD",
    }
    p = PriceResponse.model_validate(wire)
    assert p.timestamp is None
    assert p.model_dump(by_alias=True, mode="json") == wire


def test_trade_roundtrip() -> None:
    wire = {
        "price": "71500",
        "volume": "3",
        "timestamp": "2026-06-16T15:29:59+09:00",
        "currency": "KRW",
    }
    t = _roundtrip(Trade, wire)
    assert t.price == Dec("71500")
    assert t.volume == Dec("3")


def test_price_limit_kr_has_limits() -> None:
    wire = {
        "timestamp": "2026-06-16T09:00:00+09:00",
        "upperLimitPrice": "92900",
        "lowerLimitPrice": "50100",
        "currency": "KRW",
    }
    pl = _roundtrip(PriceLimit, wire)
    assert pl.upper_limit_price == Dec("92900")
    assert pl.lower_limit_price == Dec("50100")


def test_price_limit_us_null_limits() -> None:
    # US markets have no daily limits — both are null and must be preserved.
    wire = {
        "timestamp": "2026-06-16T09:00:00+09:00",
        "upperLimitPrice": None,
        "lowerLimitPrice": None,
        "currency": "USD",
    }
    pl = PriceLimit.model_validate(wire)
    assert pl.upper_limit_price is None
    assert pl.lower_limit_price is None
    assert pl.model_dump(by_alias=True, mode="json") == wire


def test_candle_page_roundtrip() -> None:
    wire = {
        "candles": [
            {
                "timestamp": "2026-06-16T09:00:00+09:00",
                "openPrice": "70000",
                "highPrice": "71500",
                "lowPrice": "69800",
                "closePrice": "71200",
                "volume": "1234567",
                "currency": "KRW",
            }
        ],
        "nextBefore": "2026-06-15T09:00:00+09:00",
    }
    page = _roundtrip(CandlePageResponse, wire)
    assert isinstance(page.candles[0], Candle)
    assert page.candles[0].close_price == Dec("71200")


def test_candle_page_last_page_null_cursor() -> None:
    wire = {"candles": [], "nextBefore": None}
    page = CandlePageResponse.model_validate(wire)
    assert page.next_before is None
    assert page.candles == []
    assert page.model_dump(by_alias=True, mode="json") == wire


def test_decimal_no_truncation() -> None:
    wire = {
        "price": "1234567890.123456789",
        "volume": "9999999.000000001",
        "timestamp": "2026-06-16T15:29:59+09:00",
        "currency": "USD",
    }
    t = Trade.model_validate(wire)
    # Full precision retained, no truncation of the long mantissa.
    assert str(t.price) == "1234567890.123456789"
    assert str(t.volume) == "9999999.000000001"
    assert t.model_dump(by_alias=True, mode="json") == wire


# ── market_info: ExchangeRate ──────────────────────────────────────────────────


def test_exchange_rate_roundtrip() -> None:
    wire = {
        "baseCurrency": "USD",
        "quoteCurrency": "KRW",
        "rate": "1377.50",
        "midRate": "1376.00",
        "basisPoint": "-1.50",
        "rateChangeType": "DOWN",
        "validFrom": "2026-06-16T09:00:00+09:00",
        "validUntil": "2026-06-16T09:01:00+09:00",
    }
    er = _roundtrip(ExchangeRate, wire)
    assert er.basis_point == Dec("-1.50")
    assert er.rate_change_type == "DOWN"


# ── market_info: KR calendar ───────────────────────────────────────────────────


def test_kr_calendar_roundtrip_full() -> None:
    # Trading day: pre-market w/ single-price-auction START, regular w/ closing
    # auction START, after-market w/ single-price-auction END (asymmetric).
    trading_day = {
        "date": "2026-06-16",
        "integrated": {
            "preMarket": {
                "startTime": "2026-06-16T08:00:00+09:00",
                "singlePriceAuctionStartTime": "2026-06-16T08:30:00+09:00",
                "endTime": "2026-06-16T08:50:00+09:00",
            },
            "regularMarket": {
                "startTime": "2026-06-16T09:00:00+09:00",
                "singlePriceAuctionStartTime": "2026-06-16T15:20:00+09:00",
                "endTime": "2026-06-16T15:30:00+09:00",
            },
            "afterMarket": {
                "startTime": "2026-06-16T16:00:00+09:00",
                "singlePriceAuctionEndTime": "2026-06-16T18:00:00+09:00",
                "endTime": "2026-06-16T20:00:00+09:00",
            },
        },
    }
    wire = {
        "today": trading_day,
        "previousBusinessDay": trading_day,
        "nextBusinessDay": trading_day,
    }
    cal = _roundtrip(KrMarketCalendar, wire)
    day = cal.today
    assert day.integrated is not None
    assert day.integrated.pre_market is not None
    assert (
        day.integrated.pre_market.single_price_auction_start_time
        == datetime(2026, 6, 16, 8, 30, tzinfo=_kst())
    )
    # Asymmetry: after-market carries an END time, not a start.
    assert day.integrated.after_market is not None
    assert (
        day.integrated.after_market.single_price_auction_end_time
        == datetime(2026, 6, 16, 18, 0, tzinfo=_kst())
    )


def test_kr_holiday_integrated_null() -> None:
    # Full holiday: integrated == null.
    wire = {"date": "2026-06-06", "integrated": None}
    day = KrMarketDay.model_validate(wire)
    assert day.integrated is None
    assert day.model_dump(by_alias=True, mode="json") == wire


def test_kr_session_null_auction() -> None:
    # KRX closed but NXT open: regular session present, auction start null.
    wire = {
        "date": "2026-06-16",
        "integrated": {
            "preMarket": None,
            "regularMarket": {
                "startTime": "2026-06-16T09:00:00+09:00",
                "singlePriceAuctionStartTime": None,
                "endTime": "2026-06-16T15:30:00+09:00",
            },
            "afterMarket": None,
        },
    }
    day = KrMarketDay.model_validate(wire)
    assert day.integrated is not None
    assert day.integrated.pre_market is None
    assert day.integrated.after_market is None
    assert day.integrated.regular_market is not None
    assert day.integrated.regular_market.single_price_auction_start_time is None
    assert day.model_dump(by_alias=True, mode="json") == wire


# ── market_info: US calendar ────────────────────────────────────────────────────


def test_us_calendar_roundtrip_four_sessions() -> None:
    # Four flat sessions; times in KST crossing midnight into the next date.
    trading_day = {
        "date": "2026-06-16",
        "dayMarket": {
            "startTime": "2026-06-16T18:00:00+09:00",
            "endTime": "2026-06-16T22:00:00+09:00",
        },
        "preMarket": {
            "startTime": "2026-06-16T17:00:00+09:00",
            "endTime": "2026-06-16T22:30:00+09:00",
        },
        "regularMarket": {
            "startTime": "2026-06-16T22:30:00+09:00",
            "endTime": "2026-06-17T05:00:00+09:00",
        },
        "afterMarket": {
            "startTime": "2026-06-17T05:00:00+09:00",
            "endTime": "2026-06-17T09:00:00+09:00",
        },
    }
    wire = {
        "today": trading_day,
        "previousBusinessDay": trading_day,
        "nextBusinessDay": trading_day,
    }
    cal = _roundtrip(UsMarketCalendar, wire)
    reg = cal.today.regular_market
    assert reg is not None
    # Crosses midnight: ends on 2026-06-17.
    assert reg.end_time == datetime(2026, 6, 17, 5, 0, tzinfo=_kst())


def test_us_holiday_all_sessions_null() -> None:
    wire = {
        "date": "2026-07-04",
        "dayMarket": None,
        "preMarket": None,
        "regularMarket": None,
        "afterMarket": None,
    }
    day = UsMarketDay.model_validate(wire)
    assert day.day_market is None
    assert day.regular_market is None
    assert day.model_dump(by_alias=True, mode="json") == wire


def _kst() -> timezone:
    from datetime import timedelta

    return timezone(timedelta(hours=9))
