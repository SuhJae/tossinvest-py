"""Golden round-trip tests for stock reference-data models."""

from __future__ import annotations

from datetime import date

from tossinvest.model.stock import (
    KrMarketDetail,
    ListingStatus,
    Market,
    SecurityType,
    StockInfo,
    StockWarning,
    WarningType,
)


def test_kr_stock_info_roundtrip() -> None:
    wire = {
        "symbol": "005930",
        "name": "삼성전자",
        "englishName": "Samsung Electronics",
        "isinCode": "KR7005930003",
        "market": "KOSPI",
        "securityType": "STOCK",
        "isCommonShare": True,
        "status": "ACTIVE",
        "currency": "KRW",
        "listDate": "1975-06-11",
        "delistDate": None,
        "sharesOutstanding": "5969782550",
        "leverageFactor": None,
        "koreanMarketDetail": {
            "liquidationTrading": False,
            "nxtSupported": True,
            "krxTradingSuspended": False,
            "nxtTradingSuspended": False,
        },
    }
    info = StockInfo.model_validate(wire)
    assert info.market == Market.KOSPI
    assert info.security_type == SecurityType.STOCK
    assert info.status == ListingStatus.ACTIVE
    assert info.list_date == date(1975, 6, 11)
    assert info.delist_date is None
    assert info.korean_market_detail is not None
    assert info.korean_market_detail.nxt_supported is True
    assert info.model_dump(by_alias=True, mode="json") == wire


def test_us_stock_info_null_korean_detail() -> None:
    # US stock: koreanMarketDetail is null; leverageFactor null for non-leveraged.
    wire = {
        "symbol": "AAPL",
        "name": "애플",
        "englishName": "Apple Inc.",
        "isinCode": "US0378331005",
        "market": "NASDAQ",
        "securityType": "FOREIGN_STOCK",
        "isCommonShare": True,
        "status": "ACTIVE",
        "currency": "USD",
        "listDate": "1980-12-12",
        "delistDate": None,
        "sharesOutstanding": "15204100000",
        "leverageFactor": None,
        "koreanMarketDetail": None,
    }
    info = StockInfo.model_validate(wire)
    assert info.korean_market_detail is None
    assert info.market == Market.NASDAQ
    assert info.model_dump(by_alias=True, mode="json") == wire


def test_kr_market_detail_null_nxt_suspended() -> None:
    # NXT unsupported ⇒ nxtTradingSuspended is null (N/A), not False.
    wire = {
        "liquidationTrading": False,
        "nxtSupported": False,
        "krxTradingSuspended": False,
        "nxtTradingSuspended": None,
    }
    d = KrMarketDetail.model_validate(wire)
    assert d.nxt_supported is False
    assert d.nxt_trading_suspended is None
    assert d.model_dump(by_alias=True, mode="json") == wire


def test_leveraged_etf_factor() -> None:
    wire = {
        "symbol": "233740",
        "name": "KODEX 코스닥150레버리지",
        "englishName": "KODEX KOSDAQ150 Leverage",
        "isinCode": "KR7233740000",
        "market": "KOSDAQ",
        "securityType": "ETF",
        "isCommonShare": False,
        "status": "ACTIVE",
        "currency": "KRW",
        "listDate": "2015-12-17",
        "delistDate": None,
        "sharesOutstanding": "123456789",
        "leverageFactor": "2",
        "koreanMarketDetail": {
            "liquidationTrading": False,
            "nxtSupported": False,
            "krxTradingSuspended": False,
            "nxtTradingSuspended": None,
        },
    }
    info = StockInfo.model_validate(wire)
    assert info.leverage_factor is not None
    assert str(info.leverage_factor) == "2"
    assert info.model_dump(by_alias=True, mode="json") == wire


def test_stock_warning_roundtrip() -> None:
    wire = {
        "warningType": "INVESTMENT_WARNING",
        "exchange": "KRX",
        "startDate": "2026-06-10",
        "endDate": "2026-06-20",
    }
    w = StockWarning.model_validate(wire)
    assert w.warning_type == WarningType.INVESTMENT_WARNING
    assert w.start_date == date(2026, 6, 10)
    assert w.model_dump(by_alias=True, mode="json") == wire


def test_stock_warning_null_fields() -> None:
    wire = {
        "warningType": "VI_DYNAMIC",
        "exchange": None,
        "startDate": None,
        "endDate": None,
    }
    w = StockWarning.model_validate(wire)
    assert w.exchange is None
    assert w.start_date is None
    assert w.model_dump(by_alias=True, mode="json") == wire


def test_unknown_enum_preserved() -> None:
    # Open enums must round-trip an unknown wire value verbatim.
    wire = {
        "symbol": "999999",
        "name": "신규시장종목",
        "englishName": "New Market Stock",
        "isinCode": "KR9999999999",
        "market": "FUTURE_MARKET",
        "securityType": "CRYPTO_TOKEN",
        "isCommonShare": True,
        "status": "PENDING_REVIEW",
        "currency": "KRW",
        "listDate": None,
        "delistDate": None,
        "sharesOutstanding": "1000",
        "leverageFactor": None,
        "koreanMarketDetail": None,
    }
    info = StockInfo.model_validate(wire)
    assert info.market.value == "FUTURE_MARKET"
    assert info.market.is_known is False
    assert info.security_type.is_known is False
    assert info.status.value == "PENDING_REVIEW"
    assert info.model_dump(by_alias=True, mode="json") == wire
