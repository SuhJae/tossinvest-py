"""The typed endpoint surface.

The central :func:`call` runs the full request pipeline — rate-limit shaping,
``Authorization``/``X-Tossinvest-Account`` header injection, the status-split
decode (2xx → :class:`~tossinvest.model.ApiResponse`, else
:class:`~tossinvest.model.ErrorResponse` → :class:`TossApiError`), and bounded
retry of retryable failures (429 with ``Retry-After`` / 5xx). A non-idempotent
``POST /orders`` without a ``clientOrderId`` is never auto-retried.

Each operation in the endpoint map has one thin ``async`` wrapper that builds
the request and delegates to :func:`call` with its rate-limit group and the
expected response model.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, cast

import httpx

from tossinvest.client.errors import TossApiError, TransportError
from tossinvest.model import (
    Account,
    ApiResponse,
    BuyingPowerResponse,
    CandlePageResponse,
    Commission,
    Currency,
    ErrorResponse,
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
from tossinvest.rate import (
    RateLimited,
    RateLimiterRegistry,
    RateLimitGroup,
    RateLimitHeaders,
    ServerError,
    Success,
    Timeout,
    parse_retry_after,
)
from tossinvest.rate.dynamic import Feedback
from tossinvest.rate.groups import now_kst

if TYPE_CHECKING:
    from tossinvest.client.auth import TokenManager
    from tossinvest.client.transport import Transport

__all__ = [
    "call",
    "prices",
    "orderbook",
    "trades",
    "price_limits",
    "candles",
    "stocks",
    "stock_warnings",
    "exchange_rate",
    "kr_market_calendar",
    "us_market_calendar",
    "accounts",
    "holdings",
    "buying_power",
    "sellable_quantity",
    "commissions",
    "create_order",
    "modify_order",
    "cancel_order",
    "get_orders",
    "get_order",
]

# ── retry tuning ──────────────────────────────────────────────────────────────
_MAX_ATTEMPTS = 3
_BASE_DELAY = 0.5
_MAX_DELAY = 30.0


# Some Toss responses are bare types (a list of models, a scalar). pydantic's
# generic ``ApiResponse[T]`` handles all of these uniformly, but for the alias
# ``ApiResponse[list[X]]`` we must parametrise at the call site, which the
# wrappers below do.


def _is_retryable_status(status: int) -> bool:
    return status == 429 or 500 <= status <= 599


def _feedback_for(status: int, headers: httpx.Headers) -> Feedback:
    """Build the AIMD :class:`Feedback` for a completed response by status class."""
    rl_headers = RateLimitHeaders.parse(headers)
    if status == 429:
        return RateLimited(retry_after=parse_retry_after(headers), headers=rl_headers)
    if 500 <= status <= 599:
        return ServerError()
    if 200 <= status < 300:
        return Success(headers=rl_headers)
    # Other 4xx (auth/validation): not a congestion signal, treat as success for
    # the controller (the request was admitted; the server simply rejected it).
    return Success(headers=rl_headers)


def _backoff_delay(attempt: int, retry_after: float | None) -> float:
    """Compute the sleep before ``attempt`` (1-indexed); honor ``Retry-After``."""
    if retry_after is not None:
        return retry_after
    exp: float = _BASE_DELAY * float(2 ** min(attempt - 1, 16))
    return min(exp, _MAX_DELAY)


async def call(
    transport: Transport,
    token_manager: TokenManager,
    registry: RateLimiterRegistry,
    method: str,
    path: str,
    group: RateLimitGroup,
    *,
    params: dict[str, Any] | None = None,
    json: Any | None = None,
    response_model: Any,
    account_seq: int | None = None,
    idempotent: bool = True,
) -> Any:
    """Run a request through the full pipeline and decode the success payload.

    Acquires a rate-limit permit for ``group``, injects ``Authorization: Bearer``
    and (when ``account_seq`` is given) ``X-Tossinvest-Account``, sends, then
    status-splits the response: 2xx decodes ``ApiResponse[response_model].result``;
    a 4xx/5xx decodes :class:`~tossinvest.model.ErrorResponse` and raises
    :class:`TossApiError`. Retryable failures (429 with ``Retry-After`` / 5xx and
    transient transport errors) are retried up to a small bound, but only when
    ``idempotent`` is ``True``.

    ``response_model`` may be any type usable as the parameter of the generic
    envelope, e.g. ``PriceResponse`` or ``list[PriceResponse]``.
    """
    # Filter out None query values (omit-optional semantics).
    query = {k: v for k, v in params.items() if v is not None} if params is not None else None
    envelope = ApiResponse[response_model]

    dynamic = registry.dynamic(group)

    attempt = 0
    while True:
        attempt += 1

        # 1. Honor a controller-imposed park (Retry-After from a prior 429) for this
        #    group's *future* requests, then static GCRA shaping (KST peak ceiling).
        parked_until = dynamic.parked_until()
        if parked_until is not None:
            await asyncio.sleep(max(0.0, parked_until - time.monotonic()))
        await registry.acquire(group)

        # 2. Build the request with fresh auth + account headers each attempt.
        token = await token_manager.token()
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if account_seq is not None:
            headers["X-Tossinvest-Account"] = str(account_seq)

        request = httpx.Request(
            method,
            f"{token_manager.base_url}{path}",
            params=query,
            json=json,
            headers=headers,
        )

        # 3. Execute, mapping transport failures to a retry/abort decision.
        try:
            response = await transport.execute(request)
        except TransportError as exc:
            # A transient transport failure is a soft congestion signal.
            if exc.is_transient:
                dynamic.record(Timeout(), time.monotonic(), now_kst())
                registry.set_rate(group, dynamic.effective_tps())
            if idempotent and attempt < _MAX_ATTEMPTS and exc.is_transient:
                await asyncio.sleep(_backoff_delay(attempt, None))
                continue
            raise

        status = response.status_code

        # 3b. Feed the response outcome to the per-group AIMD controller, then mirror
        #     its effective rate onto the static bucket for subsequent requests.
        dynamic.record(_feedback_for(status, response.headers), time.monotonic(), now_kst())
        registry.set_rate(group, dynamic.effective_tps())

        # 4. Success: decode the envelope and return the result.
        if response.is_success:
            parsed = envelope.model_validate_json(response.content)
            return cast("Any", parsed.result)

        # A 401 likely means an expired token — invalidate so a retry refreshes.
        if status == 401:
            token_manager.invalidate()

        # 5. Retry retryable failures when the operation is idempotent.
        retry_after = parse_retry_after(response.headers)
        if idempotent and attempt < _MAX_ATTEMPTS and _is_retryable_status(status):
            await asyncio.sleep(_backoff_delay(attempt, retry_after))
            continue

        # 6. Terminal error: decode the error envelope and raise.
        try:
            err = ErrorResponse.model_validate_json(response.content)
        except ValueError as exc:
            raise TransportError(
                f"failed to decode error envelope (status {status}): {exc}",
                transient=False,
            ) from exc
        raise TossApiError(err.error, status=status)


# ── market data (account-agnostic) ─────────────────────────────────────────────
async def prices(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    symbols: list[str],
) -> list[PriceResponse]:
    """Current/last prices for one or more symbols (``GET /api/v1/prices``)."""
    return cast(
        "list[PriceResponse]",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/prices",
            RateLimitGroup.MARKET_DATA,
            params={"symbols": ",".join(symbols)},
            response_model=list[PriceResponse],
        ),
    )


async def orderbook(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    symbol: str,
) -> Orderbook:
    """The order book for a symbol (``GET /api/v1/orderbook``)."""
    return cast(
        "Orderbook",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/orderbook",
            RateLimitGroup.MARKET_DATA,
            params={"symbol": symbol},
            response_model=Orderbook,
        ),
    )


async def trades(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    symbol: str,
    count: int | None = None,
) -> list[Trade]:
    """Recent trades for a symbol (``GET /api/v1/trades``)."""
    return cast(
        "list[Trade]",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/trades",
            RateLimitGroup.MARKET_DATA,
            params={"symbol": symbol, "count": count},
            response_model=list[Trade],
        ),
    )


async def price_limits(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    symbol: str,
) -> PriceLimit:
    """Daily price limits for a symbol (``GET /api/v1/price-limits``)."""
    return cast(
        "PriceLimit",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/price-limits",
            RateLimitGroup.MARKET_DATA,
            params={"symbol": symbol},
            response_model=PriceLimit,
        ),
    )


async def candles(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    symbol: str,
    interval: str,
    count: int | None = None,
    before: str | None = None,
) -> CandlePageResponse:
    """Candle chart data (``GET /api/v1/candles``). ``before`` is the cursor."""
    return cast(
        "CandlePageResponse",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/candles",
            RateLimitGroup.MARKET_DATA_CHART,
            params={
                "symbol": symbol,
                "interval": interval,
                "count": count,
                "before": before,
            },
            response_model=CandlePageResponse,
        ),
    )


# ── stock info (account-agnostic) ───────────────────────────────────────────────
async def stocks(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    symbols: list[str],
) -> list[StockInfo]:
    """Reference data for one or more symbols (``GET /api/v1/stocks``)."""
    return cast(
        "list[StockInfo]",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/stocks",
            RateLimitGroup.STOCK,
            params={"symbols": ",".join(symbols)},
            response_model=list[StockInfo],
        ),
    )


async def stock_warnings(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    symbol: str,
) -> list[StockWarning]:
    """Buy-warnings for a symbol (``GET /api/v1/stocks/{symbol}/warnings``)."""
    return cast(
        "list[StockWarning]",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            f"/api/v1/stocks/{symbol}/warnings",
            RateLimitGroup.STOCK,
            response_model=list[StockWarning],
        ),
    )


# ── market info (account-agnostic) ──────────────────────────────────────────────
async def exchange_rate(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    base: Currency,
    quote: Currency,
    date_time: str | None = None,
) -> ExchangeRate:
    """KRW↔USD reference exchange rate (``GET /api/v1/exchange-rate``)."""
    return cast(
        "ExchangeRate",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/exchange-rate",
            RateLimitGroup.MARKET_INFO,
            params={
                "baseCurrency": str(base),
                "quoteCurrency": str(quote),
                "dateTime": date_time,
            },
            response_model=ExchangeRate,
        ),
    )


async def kr_market_calendar(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    date: str | None = None,
) -> KrMarketCalendar:
    """KR market calendar (``GET /api/v1/market-calendar/KR``)."""
    return cast(
        "KrMarketCalendar",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/market-calendar/KR",
            RateLimitGroup.MARKET_INFO,
            params={"date": date},
            response_model=KrMarketCalendar,
        ),
    )


async def us_market_calendar(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    date: str | None = None,
) -> UsMarketCalendar:
    """US market calendar (``GET /api/v1/market-calendar/US``)."""
    return cast(
        "UsMarketCalendar",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/market-calendar/US",
            RateLimitGroup.MARKET_INFO,
            params={"date": date},
            response_model=UsMarketCalendar,
        ),
    )


# ── accounts (account-agnostic) ─────────────────────────────────────────────────
async def accounts(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
) -> list[Account]:
    """List the authenticated user's accounts (``GET /api/v1/accounts``)."""
    return cast(
        "list[Account]",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/accounts",
            RateLimitGroup.ACCOUNT,
            response_model=list[Account],
        ),
    )


# ── asset (account-scoped) ───────────────────────────────────────────────────────
async def holdings(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    account_seq: int,
    symbol: str | None = None,
) -> HoldingsOverview:
    """Holdings overview (``GET /api/v1/holdings``)."""
    return cast(
        "HoldingsOverview",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/holdings",
            RateLimitGroup.ASSET,
            params={"symbol": symbol},
            response_model=HoldingsOverview,
            account_seq=account_seq,
        ),
    )


# ── orders (account-scoped) ──────────────────────────────────────────────────────
async def create_order(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    account_seq: int,
    request: OrderCreateRequest,
) -> OrderResponse:
    """Create an order (``POST /api/v1/orders``).

    Idempotent — and therefore retryable — only when the request carries a
    ``clientOrderId``; otherwise the create is never auto-retried.
    """
    wire = request.to_wire()
    idempotent = wire.get("clientOrderId") is not None
    return cast(
        "OrderResponse",
        await call(
            transport,
            tokens,
            registry,
            "POST",
            "/api/v1/orders",
            RateLimitGroup.ORDER,
            json=wire,
            response_model=OrderResponse,
            account_seq=account_seq,
            idempotent=idempotent,
        ),
    )


async def modify_order(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    account_seq: int,
    order_id: OrderId,
    request: OrderModifyRequest,
) -> OrderOperationResponse:
    """Modify an order (``POST /api/v1/orders/{id}/modify``). Returns a new id."""
    return cast(
        "OrderOperationResponse",
        await call(
            transport,
            tokens,
            registry,
            "POST",
            f"/api/v1/orders/{order_id}/modify",
            RateLimitGroup.ORDER,
            json=request.to_wire(),
            response_model=OrderOperationResponse,
            account_seq=account_seq,
            idempotent=False,
        ),
    )


async def cancel_order(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    account_seq: int,
    order_id: OrderId,
) -> OrderOperationResponse:
    """Cancel an order (``POST /api/v1/orders/{id}/cancel``). Returns a new id."""
    return cast(
        "OrderOperationResponse",
        await call(
            transport,
            tokens,
            registry,
            "POST",
            f"/api/v1/orders/{order_id}/cancel",
            RateLimitGroup.ORDER,
            response_model=OrderOperationResponse,
            account_seq=account_seq,
            idempotent=False,
        ),
    )


# ── order history (account-scoped) ────────────────────────────────────────────────
async def get_orders(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    account_seq: int,
    filter: LifecycleGroup,
    symbol: str | None = None,
    from_: str | None = None,
    to: str | None = None,
    cursor: str | None = None,
) -> PaginatedOrderResponse:
    """List orders (``GET /api/v1/orders``)."""
    return cast(
        "PaginatedOrderResponse",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/orders",
            RateLimitGroup.ORDER_HISTORY,
            params={
                "status": str(filter.value),
                "symbol": symbol,
                "from": from_,
                "to": to,
                "cursor": cursor,
            },
            response_model=PaginatedOrderResponse,
            account_seq=account_seq,
        ),
    )


async def get_order(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    account_seq: int,
    order_id: OrderId,
) -> Order:
    """Get a single order in any state (``GET /api/v1/orders/{id}``)."""
    return cast(
        "Order",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            f"/api/v1/orders/{order_id}",
            RateLimitGroup.ORDER_HISTORY,
            response_model=Order,
            account_seq=account_seq,
        ),
    )


# ── order info (account-scoped) ────────────────────────────────────────────────────
async def buying_power(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    account_seq: int,
    currency: Currency,
) -> BuyingPowerResponse:
    """Cash buying power for a currency (``GET /api/v1/buying-power``)."""
    return cast(
        "BuyingPowerResponse",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/buying-power",
            RateLimitGroup.ORDER_INFO,
            params={"currency": str(currency)},
            response_model=BuyingPowerResponse,
            account_seq=account_seq,
        ),
    )


async def sellable_quantity(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    account_seq: int,
    symbol: str,
) -> SellableQuantityResponse:
    """Sellable quantity for a symbol (``GET /api/v1/sellable-quantity``)."""
    return cast(
        "SellableQuantityResponse",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/sellable-quantity",
            RateLimitGroup.ORDER_INFO,
            params={"symbol": symbol},
            response_model=SellableQuantityResponse,
            account_seq=account_seq,
        ),
    )


async def commissions(
    transport: Transport,
    tokens: TokenManager,
    registry: RateLimiterRegistry,
    account_seq: int,
) -> list[Commission]:
    """Trading commissions by market (``GET /api/v1/commissions``)."""
    return cast(
        "list[Commission]",
        await call(
            transport,
            tokens,
            registry,
            "GET",
            "/api/v1/commissions",
            RateLimitGroup.ORDER_INFO,
            response_model=list[Commission],
            account_seq=account_seq,
        ),
    )
