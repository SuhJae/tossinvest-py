"""Market-data responses: orderbook, prices, trades, price limits, candles.

All timestamps are offset-aware (KST, ``+09:00``); pydantic preserves the
offset rather than normalizing it. Decimal-valued fields are :class:`Dec`
(wire = string). ``None`` is meaningful — only the fields documented as
nullable carry ``None`` (e.g. a price-limit-less US market reports both limits
as ``None``).
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from tossinvest.model.enums import Currency
from tossinvest.model.scalar import Dec

__all__ = [
    "OrderbookEntry",
    "Orderbook",
    "PriceResponse",
    "Trade",
    "PriceLimit",
    "Candle",
    "CandlePageResponse",
]

_CONFIG = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class OrderbookEntry(BaseModel):
    """One price level in the order book."""

    model_config = _CONFIG

    price: Dec
    volume: Dec


class Orderbook(BaseModel):
    """Bid/ask book. ``asks`` ascend (lowest first); ``bids`` descend (highest first)."""

    model_config = _CONFIG

    timestamp: datetime | None = None
    currency: Currency
    asks: list[OrderbookEntry]
    bids: list[OrderbookEntry]


class PriceResponse(BaseModel):
    """Current / last traded price for one symbol.

    Named ``PriceResponse`` (matching the Rust reference) to avoid colliding
    with the account-domain ``Price`` (a ``{krw, usd?}`` currency bucket).
    """

    model_config = _CONFIG

    symbol: str
    timestamp: datetime | None = None
    last_price: Dec
    currency: Currency


class Trade(BaseModel):
    """One recent execution print."""

    model_config = _CONFIG

    price: Dec
    volume: Dec
    timestamp: datetime
    currency: Currency


class PriceLimit(BaseModel):
    """Daily upper/lower price limits. Both are ``None`` for markets without
    limits (US)."""

    model_config = _CONFIG

    timestamp: datetime
    upper_limit_price: Dec | None = None
    lower_limit_price: Dec | None = None
    currency: Currency


class Candle(BaseModel):
    """One OHLCV candle. ``timestamp`` is the bar **open** time."""

    model_config = _CONFIG

    timestamp: datetime
    open_price: Dec
    high_price: Dec
    low_price: Dec
    close_price: Dec
    volume: Dec
    currency: Currency


class CandlePageResponse(BaseModel):
    """A page of candles. Feed ``next_before`` back as the ``before`` cursor
    (older bars); ``None`` on the last page."""

    model_config = _CONFIG

    candles: list[Candle]
    next_before: datetime | None = None
