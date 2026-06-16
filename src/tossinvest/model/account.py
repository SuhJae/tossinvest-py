"""Account, holdings, and order-support figures.

The portfolio overview keeps a strict per-holding vs. aggregate distinction:

* **Per-holding** rows (:class:`HoldingsItem`) carry bare decimals, all expressed
  in that holding's own trading :class:`~tossinvest.model.enums.Currency`.
* **Aggregate** figures bucket money by currency (:class:`Price`) and never sum
  across currencies — there is no FX mixing. The whole-portfolio rates
  (``rate`` / ``rateAfterCost``) are supplied by the server on a KRW-converted
  basis; do NOT recompute them from the currency buckets.
"""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from tossinvest.model.enums import AccountType, Currency, MarketCountry
from tossinvest.model.newtype import AccountSeq
from tossinvest.model.scalar import Dec, Ratio

__all__ = [
    "Account",
    "Price",
    "MarketValue",
    "ProfitLoss",
    "DailyProfitLoss",
    "Cost",
    "HoldingsItem",
    "OverviewMarketValue",
    "OverviewProfitLoss",
    "OverviewDailyProfitLoss",
    "HoldingsOverview",
    "BuyingPowerResponse",
    "SellableQuantityResponse",
    "Commission",
]

# Shared config for every response model in this module: decode camelCase wire
# keys into snake_case attributes, allow population by attribute name, and reject
# unexpected keys.
_CONFIG = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class Account(BaseModel):
    """A brokerage account."""

    model_config = _CONFIG

    account_no: str
    """Human-facing account number — preserved as a string (keeps leading zeros)."""
    account_seq: AccountSeq
    """The account identity key; the ``X-Tossinvest-Account`` header value."""
    account_type: AccountType
    """Account type (open enum; only ``BROKERAGE`` is currently returned)."""


class Price(BaseModel):
    """A per-currency money bucket (the spec's ``Price``).

    Each field is the sum of holdings *traded in that currency* — there is no
    cross-currency FX summation. ``krw`` is always present (``"0"`` when empty);
    ``usd`` is ``None`` when there are no overseas holdings (never treat a missing
    ``usd`` as zero).
    """

    model_config = _CONFIG

    krw: Dec
    """Sum of KRW-traded holdings; ``"0"`` if none."""
    usd: Dec | None = None
    """Sum of USD-traded holdings; ``None`` if no overseas holdings."""

    def get(self, currency: Currency) -> Dec | None:
        """The amount in ``currency`` if present, else ``None``.

        A missing ``usd`` is reported as ``None``, never coerced to zero.
        """
        if currency == Currency.KRW:
            return self.krw
        if currency == Currency.USD:
            return self.usd
        return None


# ── per-holding figures (single-currency) ────────────────────────────────────


class MarketValue(BaseModel):
    """Per-holding market valuation, in the holding's trading currency."""

    model_config = _CONFIG

    purchase_amount: Dec
    """Cost basis (quantity x average buy price)."""
    amount: Dec
    """Market valuation (gross)."""
    amount_after_cost: Dec
    """Valuation after tax/commission."""


class ProfitLoss(BaseModel):
    """Per-holding profit/loss, in the holding's trading currency."""

    model_config = _CONFIG

    amount: Dec
    """P/L amount (gross)."""
    amount_after_cost: Dec
    """P/L amount after tax/commission."""
    rate: Ratio
    """P/L rate as a ratio (``0.1077`` = 10.77%)."""
    rate_after_cost: Ratio
    """After-cost P/L rate as a ratio."""


class DailyProfitLoss(BaseModel):
    """Per-holding same-day profit/loss (no after-cost variant)."""

    model_config = _CONFIG

    amount: Dec
    """Daily P/L amount."""
    rate: Ratio
    """Daily P/L rate as a ratio."""


class Cost(BaseModel):
    """Per-holding trading costs, in the holding's trading currency."""

    model_config = _CONFIG

    commission: Dec
    """Commission."""
    tax: Dec | None = None
    """Tax; ``None`` when no tax applies (typically US holdings)."""


class HoldingsItem(BaseModel):
    """One held position. Every numeric field is in the position's own currency."""

    model_config = _CONFIG

    symbol: str
    """Symbol (response field — plain ``str``, server is source of truth)."""
    name: str
    """Security name."""
    market_country: MarketCountry
    """Market country."""
    currency: Currency
    """Trading currency — the unit of every numeric field on this row."""
    quantity: Dec
    """Held quantity (decimal-capable; fractional US shares)."""
    last_price: Dec
    """Current price."""
    average_purchase_price: Dec
    """Average purchase price."""
    market_value: MarketValue
    """Market valuation."""
    profit_loss: ProfitLoss
    """Profit/loss."""
    daily_profit_loss: DailyProfitLoss
    """Daily profit/loss."""
    cost: Cost
    """Trading costs."""


# ── aggregate figures (currency-bucketed) ─────────────────────────────────────


class OverviewMarketValue(BaseModel):
    """Aggregate market valuation across the portfolio, per currency."""

    model_config = _CONFIG

    amount: Price
    """Aggregate valuation (gross), per currency."""
    amount_after_cost: Price
    """Aggregate valuation after cost, per currency."""


class OverviewProfitLoss(BaseModel):
    """Aggregate portfolio P/L. Amounts are per-currency; rates are FX-blended to KRW."""

    model_config = _CONFIG

    amount: Price
    """Aggregate P/L amount (gross), per currency."""
    amount_after_cost: Price
    """Aggregate P/L amount after cost, per currency."""
    rate: Ratio
    """Whole-portfolio P/L rate (KRW-converted basis), as a ratio."""
    rate_after_cost: Ratio
    """Whole-portfolio after-cost P/L rate (KRW-converted basis), as a ratio."""


class OverviewDailyProfitLoss(BaseModel):
    """Aggregate portfolio daily P/L. Amount per-currency; rate FX-blended to KRW."""

    model_config = _CONFIG

    amount: Price
    """Aggregate daily P/L amount, per currency."""
    rate: Ratio
    """Whole-portfolio daily P/L rate (KRW-converted basis), as a ratio."""


class HoldingsOverview(BaseModel):
    """The ``GET /holdings`` payload: portfolio summary plus per-holding rows."""

    model_config = _CONFIG

    total_purchase_amount: Price
    """Invested principal (cost basis), per currency."""
    market_value: OverviewMarketValue
    """Aggregate market valuation."""
    profit_loss: OverviewProfitLoss
    """Aggregate profit/loss."""
    daily_profit_loss: OverviewDailyProfitLoss
    """Aggregate daily profit/loss."""
    items: list[HoldingsItem] = []
    """Per-holding rows (empty if no holdings)."""


# ── order-support figures ─────────────────────────────────────────────────────


class BuyingPowerResponse(BaseModel):
    """Cash-based buying power for a currency."""

    model_config = _CONFIG

    currency: Currency
    """The currency this buying power is denominated in."""
    cash_buying_power: Dec
    """Cash-based buying power."""


class SellableQuantityResponse(BaseModel):
    """Sellable quantity for a symbol."""

    model_config = _CONFIG

    sellable_quantity: Dec
    """Sellable quantity (decimal-capable; fractional US shares)."""


class Commission(BaseModel):
    """Trading commission for a market."""

    model_config = _CONFIG

    market_country: MarketCountry
    """Market country."""
    commission_rate: Ratio
    """Commission rate as a ratio."""
    start_date: date | None = None
    """Effective start date (``YYYY-MM-DD``), if any."""
    end_date: date | None = None
    """Effective end date (``YYYY-MM-DD``), if any."""
