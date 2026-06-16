"""tossinvest — async Python client for the Toss Securities Open API.

A faithful Python port of ``tossinvest-rust``. Public surface:

- :class:`TossClient` / :class:`AccountClient` — the async client and its
  account-scoped handle.
- :class:`ClientConfig` — credentials, base URL, and timeouts.
- The error hierarchy: :class:`TossError`, :class:`TossApiError`,
  :class:`TransportError`, :class:`AuthError`.
- The most-used data models (orders, enums, scalars, and response types).

For the full model surface import from :mod:`tossinvest.model`; for the rate
layer import from :mod:`tossinvest.rate`.
"""

from __future__ import annotations

from tossinvest.client import (
    AccountClient,
    AuthError,
    ClientConfig,
    TossApiError,
    TossClient,
    TossError,
    TransportError,
)
from tossinvest.model import (
    Account,
    AccountSeq,
    ApiError,
    ApiResponse,
    BuyingPowerResponse,
    CandlePageResponse,
    Commission,
    Currency,
    ErrorResponse,
    ExchangeRate,
    HoldingsOverview,
    KrMarketCalendar,
    MarketCountry,
    Order,
    Orderbook,
    OrderCreateRequest,
    OrderExecution,
    OrderId,
    OrderModifyRequest,
    OrderOperationResponse,
    OrderResponse,
    OrderStatus,
    OrderType,
    PaginatedOrderResponse,
    PriceLimit,
    PriceResponse,
    SellableQuantityResponse,
    Side,
    StockInfo,
    StockWarning,
    Symbol,
    Trade,
    UsMarketCalendar,
)
from tossinvest.state import (
    Lifecycle,
    OrderView,
    ProjectedState,
    RefreshTarget,
    SchedulerConfig,
    StateHandle,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    # client
    "TossClient",
    "AccountClient",
    "ClientConfig",
    # errors
    "TossError",
    "TossApiError",
    "TransportError",
    "AuthError",
    # order models
    "Order",
    "OrderCreateRequest",
    "OrderModifyRequest",
    "OrderExecution",
    "OrderResponse",
    "OrderOperationResponse",
    "PaginatedOrderResponse",
    # account response models
    "Account",
    "HoldingsOverview",
    "BuyingPowerResponse",
    "SellableQuantityResponse",
    "Commission",
    # market-data / market-info / stock response models
    "PriceResponse",
    "Orderbook",
    "Trade",
    "PriceLimit",
    "CandlePageResponse",
    "StockInfo",
    "StockWarning",
    "ExchangeRate",
    "KrMarketCalendar",
    "UsMarketCalendar",
    # enums
    "OrderStatus",
    "Side",
    "OrderType",
    "Currency",
    "MarketCountry",
    # newtypes / scalars
    "Symbol",
    "AccountSeq",
    "OrderId",
    # envelope
    "ApiResponse",
    "ErrorResponse",
    "ApiError",
    # state (L4/L5)
    "StateHandle",
    "ProjectedState",
    "OrderView",
    "Lifecycle",
    "RefreshTarget",
    "SchedulerConfig",
]
