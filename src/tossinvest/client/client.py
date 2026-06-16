"""The top-level async client and the account-scoped handle.

:class:`TossClient` owns the transport, token manager, and rate-limiter
registry, and exposes the account-agnostic endpoints (market data, stock info,
market info, account discovery). Account-scoped endpoints (holdings, orders,
order info) live only on :class:`AccountClient`, obtained via
:meth:`TossClient.account`; that handle injects the ``X-Tossinvest-Account``
header centrally, so the ``account-header-required`` error is structurally
unreachable.
"""

from __future__ import annotations

from types import TracebackType
from typing import TYPE_CHECKING

from tossinvest.client import api
from tossinvest.client.auth import TokenManager
from tossinvest.client.config import ClientConfig
from tossinvest.client.transport import HttpxTransport
from tossinvest.model import (
    Account,
    AccountSeq,
    BuyingPowerResponse,
    CandlePageResponse,
    Commission,
    Currency,
    ExchangeRate,
    HoldingsOverview,
    KrMarketCalendar,
    LifecycleGroup,
    Order,
    Orderbook,
    OrderCreateRequest,
    OrderId,
    OrderModifyRequest,
    OrderOperationResponse,
    OrderResponse,
    PaginatedOrderResponse,
    PriceLimit,
    PriceResponse,
    SellableQuantityResponse,
    StockInfo,
    StockWarning,
    Trade,
    UsMarketCalendar,
)
from tossinvest.rate import RateLimiterRegistry

if TYPE_CHECKING:
    from tossinvest.client.transport import Transport

__all__ = ["TossClient", "AccountClient"]


class TossClient:
    """The top-level Toss Open API client.

    Construct from a :class:`ClientConfig` and use as an async context manager so
    the underlying HTTP resources are released on exit::

        async with TossClient(config) as client:
            prices = await client.prices(["005930"])

    Pass ``transport=`` to supply a custom (e.g. mock) transport; note that a
    transport you pass in is *not* closed by this client.
    """

    def __init__(
        self,
        config: ClientConfig,
        *,
        transport: Transport | None = None,
    ) -> None:
        self._config = config
        self._owns_transport = transport is None
        self._transport: Transport = transport or HttpxTransport(config)
        self._registry = RateLimiterRegistry()
        self._tokens = TokenManager(self._transport, config, registry=self._registry)

    # ── lifecycle ──────────────────────────────────────────────────────────────
    async def __aenter__(self) -> TossClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Release the underlying transport (only if this client owns it)."""
        if self._owns_transport:
            await self._transport.aclose()

    # ── shared internals ─────────────────────────────────────────────────────────
    @property
    def config(self) -> ClientConfig:
        """The configuration this client was built with."""
        return self._config

    @property
    def rate_limiters(self) -> RateLimiterRegistry:
        """The shared rate-limiter registry."""
        return self._registry

    def account(self, seq: AccountSeq | int) -> AccountClient:
        """Bind an account; account-scoped endpoints live on the returned handle."""
        return AccountClient(self, int(seq))

    # ── market data ────────────────────────────────────────────────────────────────
    async def prices(self, symbols: list[str]) -> list[PriceResponse]:
        """Current/last prices for one or more symbols."""
        return await api.prices(self._transport, self._tokens, self._registry, symbols)

    async def orderbook(self, symbol: str) -> Orderbook:
        """The order book for a symbol."""
        return await api.orderbook(self._transport, self._tokens, self._registry, symbol)

    async def trades(self, symbol: str, count: int | None = None) -> list[Trade]:
        """Recent trades for a symbol."""
        return await api.trades(self._transport, self._tokens, self._registry, symbol, count)

    async def price_limits(self, symbol: str) -> PriceLimit:
        """Daily price limits for a symbol."""
        return await api.price_limits(self._transport, self._tokens, self._registry, symbol)

    async def candles(
        self,
        symbol: str,
        interval: str,
        count: int | None = None,
        before: str | None = None,
    ) -> CandlePageResponse:
        """Candle chart data. ``before`` is the pagination cursor."""
        return await api.candles(
            self._transport,
            self._tokens,
            self._registry,
            symbol,
            interval,
            count,
            before,
        )

    # ── stock info ──────────────────────────────────────────────────────────────────
    async def stocks(self, symbols: list[str]) -> list[StockInfo]:
        """Reference data for one or more symbols."""
        return await api.stocks(self._transport, self._tokens, self._registry, symbols)

    async def stock_warnings(self, symbol: str) -> list[StockWarning]:
        """Buy-warnings for a symbol."""
        return await api.stock_warnings(self._transport, self._tokens, self._registry, symbol)

    # ── market info ──────────────────────────────────────────────────────────────────
    async def exchange_rate(
        self,
        base: Currency,
        quote: Currency,
        date_time: str | None = None,
    ) -> ExchangeRate:
        """KRW↔USD reference exchange rate."""
        return await api.exchange_rate(
            self._transport, self._tokens, self._registry, base, quote, date_time
        )

    async def kr_market_calendar(self, date: str | None = None) -> KrMarketCalendar:
        """KR market calendar (prev/today/next business days)."""
        return await api.kr_market_calendar(self._transport, self._tokens, self._registry, date)

    async def us_market_calendar(self, date: str | None = None) -> UsMarketCalendar:
        """US market calendar (prev/today/next business days)."""
        return await api.us_market_calendar(self._transport, self._tokens, self._registry, date)

    # ── accounts ──────────────────────────────────────────────────────────────────────
    async def accounts(self) -> list[Account]:
        """List the authenticated user's accounts."""
        return await api.accounts(self._transport, self._tokens, self._registry)


class AccountClient:
    """An account-scoped handle.

    Holdings, orders, and order-info endpoints live here so the
    ``X-Tossinvest-Account`` header is injected centrally and can never be
    forgotten. Obtain one via :meth:`TossClient.account`.
    """

    def __init__(self, client: TossClient, seq: int) -> None:
        self._client = client
        self._seq = seq

    @property
    def account_seq(self) -> int:
        """The bound account sequence."""
        return self._seq

    @property
    def client(self) -> TossClient:
        """The underlying account-agnostic client."""
        return self._client

    # Internal accessors for the shared pipeline pieces.
    @property
    def _transport(self) -> Transport:
        return self._client._transport

    @property
    def _tokens(self) -> TokenManager:
        return self._client._tokens

    @property
    def _registry(self) -> RateLimiterRegistry:
        return self._client._registry

    # ── asset ──────────────────────────────────────────────────────────────────────
    async def holdings(self, symbol: str | None = None) -> HoldingsOverview:
        """Holdings overview. Optionally filter to one symbol."""
        return await api.holdings(self._transport, self._tokens, self._registry, self._seq, symbol)

    # ── order info ──────────────────────────────────────────────────────────────────
    async def buying_power(self, currency: Currency) -> BuyingPowerResponse:
        """Cash buying power for a currency."""
        return await api.buying_power(
            self._transport, self._tokens, self._registry, self._seq, currency
        )

    async def sellable_quantity(self, symbol: str) -> SellableQuantityResponse:
        """Sellable quantity for a symbol."""
        return await api.sellable_quantity(
            self._transport, self._tokens, self._registry, self._seq, symbol
        )

    async def commissions(self) -> list[Commission]:
        """Trading commissions by market."""
        return await api.commissions(self._transport, self._tokens, self._registry, self._seq)

    # ── orders ──────────────────────────────────────────────────────────────────────
    async def create_order(self, req: OrderCreateRequest) -> OrderResponse:
        """Create an order. Retryable only when ``req`` carries a clientOrderId."""
        return await api.create_order(self._transport, self._tokens, self._registry, self._seq, req)

    async def modify_order(
        self, order_id: OrderId | str, req: OrderModifyRequest
    ) -> OrderOperationResponse:
        """Modify an order. Returns a new order id."""
        return await api.modify_order(
            self._transport,
            self._tokens,
            self._registry,
            self._seq,
            OrderId(order_id),
            req,
        )

    async def cancel_order(self, order_id: OrderId | str) -> OrderOperationResponse:
        """Cancel an order. Returns a new order id."""
        return await api.cancel_order(
            self._transport,
            self._tokens,
            self._registry,
            self._seq,
            OrderId(order_id),
        )

    # ── order history ──────────────────────────────────────────────────────────────────
    async def get_order(self, order_id: OrderId | str) -> Order:
        """Get a single order in any state."""
        return await api.get_order(
            self._transport,
            self._tokens,
            self._registry,
            self._seq,
            OrderId(order_id),
        )

    async def get_orders(
        self,
        filter: LifecycleGroup = LifecycleGroup.OPEN,
        symbol: str | None = None,
        from_: str | None = None,
        to: str | None = None,
        cursor: str | None = None,
    ) -> PaginatedOrderResponse:
        """List orders, filtered by lifecycle group.

        ``from_``/``to`` filter by order-creation date (KST); ``cursor`` is the
        pagination token (ignored for ``OPEN`` per the current API).
        """
        return await api.get_orders(
            self._transport,
            self._tokens,
            self._registry,
            self._seq,
            filter,
            symbol,
            from_,
            to,
            cursor,
        )
