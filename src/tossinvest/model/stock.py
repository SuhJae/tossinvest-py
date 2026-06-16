"""Stock reference data and buy-warning information.

The open enums here (:class:`Market`, :class:`SecurityType`,
:class:`ListingStatus`, :class:`WarningType`) are stock-domain-local, so they
live alongside the models rather than in the shared ``enums`` module. Each is an
:class:`OpenStr` subclass and tolerates unknown wire values.
"""

from __future__ import annotations

from datetime import date
from typing import ClassVar

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from tossinvest.model.enums import Currency
from tossinvest.model.scalar import Dec, OpenStr

__all__ = [
    "Market",
    "SecurityType",
    "ListingStatus",
    "WarningType",
    "KrMarketDetail",
    "StockInfo",
    "StockWarning",
]

_CONFIG = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class Market(OpenStr):
    """Listing market segment. Open enum — tolerate unknown values."""

    KOSPI: ClassVar[Market]
    KOSDAQ: ClassVar[Market]
    NYSE: ClassVar[Market]
    NASDAQ: ClassVar[Market]
    AMEX: ClassVar[Market]
    KR_ETC: ClassVar[Market]
    US_ETC: ClassVar[Market]
    _KNOWN: ClassVar[frozenset[str]] = frozenset(
        {"KOSPI", "KOSDAQ", "NYSE", "NASDAQ", "AMEX", "KR_ETC", "US_ETC"}
    )


Market.KOSPI = Market("KOSPI")
Market.KOSDAQ = Market("KOSDAQ")
Market.NYSE = Market("NYSE")
Market.NASDAQ = Market("NASDAQ")
Market.AMEX = Market("AMEX")
Market.KR_ETC = Market("KR_ETC")
Market.US_ETC = Market("US_ETC")


class SecurityType(OpenStr):
    """Security type. Open enum — tolerate unknown values."""

    STOCK: ClassVar[SecurityType]
    FOREIGN_STOCK: ClassVar[SecurityType]
    DEPOSITARY_RECEIPT: ClassVar[SecurityType]
    INFRASTRUCTURE_FUND: ClassVar[SecurityType]
    REIT: ClassVar[SecurityType]
    ETF: ClassVar[SecurityType]
    FOREIGN_ETF: ClassVar[SecurityType]
    ETN: ClassVar[SecurityType]
    STOCK_WARRANTS: ClassVar[SecurityType]
    _KNOWN: ClassVar[frozenset[str]] = frozenset(
        {
            "STOCK",
            "FOREIGN_STOCK",
            "DEPOSITARY_RECEIPT",
            "INFRASTRUCTURE_FUND",
            "REIT",
            "ETF",
            "FOREIGN_ETF",
            "ETN",
            "STOCK_WARRANTS",
        }
    )


SecurityType.STOCK = SecurityType("STOCK")
SecurityType.FOREIGN_STOCK = SecurityType("FOREIGN_STOCK")
SecurityType.DEPOSITARY_RECEIPT = SecurityType("DEPOSITARY_RECEIPT")
SecurityType.INFRASTRUCTURE_FUND = SecurityType("INFRASTRUCTURE_FUND")
SecurityType.REIT = SecurityType("REIT")
SecurityType.ETF = SecurityType("ETF")
SecurityType.FOREIGN_ETF = SecurityType("FOREIGN_ETF")
SecurityType.ETN = SecurityType("ETN")
SecurityType.STOCK_WARRANTS = SecurityType("STOCK_WARRANTS")


class ListingStatus(OpenStr):
    """Listing status. Open enum — tolerate unknown values."""

    SCHEDULED: ClassVar[ListingStatus]
    ACTIVE: ClassVar[ListingStatus]
    DELISTED: ClassVar[ListingStatus]
    _KNOWN: ClassVar[frozenset[str]] = frozenset({"SCHEDULED", "ACTIVE", "DELISTED"})


ListingStatus.SCHEDULED = ListingStatus("SCHEDULED")
ListingStatus.ACTIVE = ListingStatus("ACTIVE")
ListingStatus.DELISTED = ListingStatus("DELISTED")


class WarningType(OpenStr):
    """Buy-warning category. Open enum — tolerate unknown values."""

    LIQUIDATION_TRADING: ClassVar[WarningType]
    OVERHEATED: ClassVar[WarningType]
    INVESTMENT_WARNING: ClassVar[WarningType]
    INVESTMENT_RISK: ClassVar[WarningType]
    VI_STATIC_AND_DYNAMIC: ClassVar[WarningType]
    VI_STATIC: ClassVar[WarningType]
    VI_DYNAMIC: ClassVar[WarningType]
    STOCK_WARRANTS: ClassVar[WarningType]
    _KNOWN: ClassVar[frozenset[str]] = frozenset(
        {
            "LIQUIDATION_TRADING",
            "OVERHEATED",
            "INVESTMENT_WARNING",
            "INVESTMENT_RISK",
            "VI_STATIC_AND_DYNAMIC",
            "VI_STATIC",
            "VI_DYNAMIC",
            "STOCK_WARRANTS",
        }
    )


WarningType.LIQUIDATION_TRADING = WarningType("LIQUIDATION_TRADING")
WarningType.OVERHEATED = WarningType("OVERHEATED")
WarningType.INVESTMENT_WARNING = WarningType("INVESTMENT_WARNING")
WarningType.INVESTMENT_RISK = WarningType("INVESTMENT_RISK")
WarningType.VI_STATIC_AND_DYNAMIC = WarningType("VI_STATIC_AND_DYNAMIC")
WarningType.VI_STATIC = WarningType("VI_STATIC")
WarningType.VI_DYNAMIC = WarningType("VI_DYNAMIC")
WarningType.STOCK_WARRANTS = WarningType("STOCK_WARRANTS")


class KrMarketDetail(BaseModel):
    """KR-specific per-stock trading-status flags (``StockInfo.koreanMarketDetail``)."""

    model_config = _CONFIG

    liquidation_trading: bool
    nxt_supported: bool
    krx_trading_suspended: bool
    nxt_trading_suspended: bool | None = None


class StockInfo(BaseModel):
    """Reference data for one symbol."""

    model_config = _CONFIG

    symbol: str
    name: str
    english_name: str
    isin_code: str
    market: Market
    security_type: SecurityType
    is_common_share: bool
    status: ListingStatus
    currency: Currency
    list_date: date | None = None
    delist_date: date | None = None
    shares_outstanding: Dec
    leverage_factor: Dec | None = None
    korean_market_detail: KrMarketDetail | None = None


class StockWarning(BaseModel):
    """A single buy-warning entry for a stock."""

    model_config = _CONFIG

    warning_type: WarningType
    exchange: str | None = None
    start_date: date | None = None
    end_date: date | None = None
