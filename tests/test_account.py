"""Golden round-trip tests for the account & asset models.

Each test parses a wire-shaped JSON payload, asserts the decoded model carries
exact :class:`~decimal.Decimal` values, and re-serializes ``by_alias`` back to
the original camelCase wire shape.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from tossinvest.model.account import (
    Account,
    BuyingPowerResponse,
    Commission,
    Cost,
    HoldingsItem,
    HoldingsOverview,
    Price,
    SellableQuantityResponse,
)
from tossinvest.model.enums import AccountType, Currency, MarketCountry
from tossinvest.model.scalar import Dec, Ratio


def _roundtrip(model: object, wire: dict) -> None:
    """Assert ``model.model_dump(by_alias=True)`` reproduces ``wire`` exactly."""
    assert model.model_dump(by_alias=True) == wire  # type: ignore[attr-defined]


# ── Account ───────────────────────────────────────────────────────────────────


def test_account_roundtrip() -> None:
    wire = {
        "accountNo": "00123456789",
        "accountSeq": 42,
        "accountType": "BROKERAGE",
    }
    acct = Account.model_validate(wire)
    assert acct.account_no == "00123456789"  # leading zeros preserved
    assert acct.account_seq == 42
    assert acct.account_type == AccountType.BROKERAGE
    assert acct.account_type.is_known
    _roundtrip(acct, wire)


def test_account_unknown_type_preserved() -> None:
    wire = {"accountNo": "1", "accountSeq": 7, "accountType": "FUTURE_THING"}
    acct = Account.model_validate(wire)
    assert acct.account_type.value == "FUTURE_THING"
    assert not acct.account_type.is_known
    _roundtrip(acct, wire)


# ── Price (currency bucket) ─────────────────────────────────────────────────────


def test_price_with_usd() -> None:
    wire = {"krw": "1234567", "usd": "98.76"}
    price = Price.model_validate(wire)
    assert price.krw == Dec("1234567")
    assert price.usd == Dec("98.76")
    assert price.get(Currency.KRW) == Dec("1234567")
    assert price.get(Currency.USD) == Dec("98.76")
    _roundtrip(price, wire)


def test_price_usd_none_means_no_overseas() -> None:
    # Empty holdings: usd absent on the wire => None (never coerced to zero).
    wire = {"krw": "0"}
    price = Price.model_validate(wire)
    assert price.krw == Dec("0")
    assert price.usd is None
    assert price.get(Currency.USD) is None
    # Re-serializing excludes the None usd key.
    assert price.model_dump(by_alias=True, exclude_none=True) == {"krw": "0"}


def test_price_get_unknown_currency() -> None:
    price = Price.model_validate({"krw": "10"})
    assert price.get(Currency("JPY")) is None


# ── Cost (nullable tax) ──────────────────────────────────────────────────────────


def test_cost_us_has_no_tax() -> None:
    wire = {"commission": "0.99"}
    cost = Cost.model_validate(wire)
    assert cost.commission == Dec("0.99")
    assert cost.tax is None
    assert cost.model_dump(by_alias=True, exclude_none=True) == wire


def test_cost_kr_has_tax() -> None:
    wire = {"commission": "150", "tax": "230"}
    cost = Cost.model_validate(wire)
    assert cost.tax == Dec("230")
    _roundtrip(cost, wire)


# ── HoldingsItem (per-holding, single currency, fractional qty) ──────────────────


def _us_holding_wire() -> dict:
    return {
        "symbol": "AAPL",
        "name": "Apple Inc.",
        "marketCountry": "US",
        "currency": "USD",
        "quantity": "1.5",
        "lastPrice": "201.23",
        "averagePurchasePrice": "180.00",
        "marketValue": {
            "purchaseAmount": "270.00",
            "amount": "301.845",
            "amountAfterCost": "300.50",
        },
        "profitLoss": {
            "amount": "31.845",
            "amountAfterCost": "30.50",
            "rate": "0.1179",
            "rateAfterCost": "0.1130",
        },
        "dailyProfitLoss": {
            "amount": "5.00",
            "rate": "0.0168",
        },
        "cost": {"commission": "0.99"},
    }


def test_holdings_item_us_fractional_roundtrip() -> None:
    wire = _us_holding_wire()
    item = HoldingsItem.model_validate(wire)
    assert item.market_country == MarketCountry.US
    assert item.currency == Currency.USD
    assert item.quantity == Dec("1.5")  # fractional US shares
    assert item.cost.tax is None  # US has no tax
    assert item.profit_loss.rate == Ratio("0.1179")
    # rate is a Ratio, not a Percent — exact decimal preserved.
    assert item.profit_loss.rate.value == Decimal("0.1179")
    # Re-serialize excluding the None tax field reproduces the wire shape.
    assert item.model_dump(by_alias=True, exclude_none=True) == wire


def test_holdings_item_kr_has_tax() -> None:
    wire = {
        "symbol": "005930",
        "name": "삼성전자",
        "marketCountry": "KR",
        "currency": "KRW",
        "quantity": "10",
        "lastPrice": "81000",
        "averagePurchasePrice": "75000",
        "marketValue": {
            "purchaseAmount": "750000",
            "amount": "810000",
            "amountAfterCost": "808500",
        },
        "profitLoss": {
            "amount": "60000",
            "amountAfterCost": "58500",
            "rate": "0.08",
            "rateAfterCost": "0.078",
        },
        "dailyProfitLoss": {"amount": "1000", "rate": "0.0012"},
        "cost": {"commission": "1000", "tax": "500"},
    }
    item = HoldingsItem.model_validate(wire)
    assert item.cost.tax == Dec("500")
    assert item.currency == Currency.KRW
    _roundtrip(item, wire)


# ── HoldingsOverview ─────────────────────────────────────────────────────────────


def _overview_wire(*, with_holdings: bool) -> dict:
    if with_holdings:
        total = {"krw": "750000", "usd": "270.00"}
        mv = {
            "amount": {"krw": "810000", "usd": "301.845"},
            "amountAfterCost": {"krw": "808500", "usd": "300.50"},
        }
        pl = {
            "amount": {"krw": "60000", "usd": "31.845"},
            "amountAfterCost": {"krw": "58500", "usd": "30.50"},
            "rate": "0.085",
            "rateAfterCost": "0.083",
        }
        dpl = {"amount": {"krw": "1000", "usd": "5.00"}, "rate": "0.0015"}
        items = [_us_holding_wire()]
    else:
        # Empty portfolio: krw "0", no usd bucket, empty items.
        total = {"krw": "0"}
        mv = {"amount": {"krw": "0"}, "amountAfterCost": {"krw": "0"}}
        pl = {
            "amount": {"krw": "0"},
            "amountAfterCost": {"krw": "0"},
            "rate": "0",
            "rateAfterCost": "0",
        }
        dpl = {"amount": {"krw": "0"}, "rate": "0"}
        items = []
    return {
        "totalPurchaseAmount": total,
        "marketValue": mv,
        "profitLoss": pl,
        "dailyProfitLoss": dpl,
        "items": items,
    }


def test_holdings_overview_with_holdings_roundtrip() -> None:
    wire = _overview_wire(with_holdings=True)
    ov = HoldingsOverview.model_validate(wire)
    # Aggregate uses currency buckets — no FX mixing.
    assert ov.total_purchase_amount.krw == Dec("750000")
    assert ov.total_purchase_amount.usd == Dec("270.00")
    assert ov.market_value.amount.usd == Dec("301.845")
    # Whole-portfolio rate is server-supplied (KRW-converted), not recomputed.
    assert ov.profit_loss.rate == Ratio("0.085")
    assert len(ov.items) == 1
    assert ov.items[0].symbol == "AAPL"
    assert ov.model_dump(by_alias=True, exclude_none=True) == wire


def test_holdings_overview_empty_usd_none_krw_zero() -> None:
    wire = _overview_wire(with_holdings=False)
    ov = HoldingsOverview.model_validate(wire)
    assert ov.items == []
    assert ov.total_purchase_amount.krw == Dec("0")  # krw always present, "0"
    assert ov.total_purchase_amount.usd is None  # usd None when no overseas
    assert ov.market_value.amount.usd is None
    assert ov.daily_profit_loss.amount.usd is None
    assert ov.model_dump(by_alias=True, exclude_none=True) == wire


def test_holdings_overview_rejects_extra_key() -> None:
    wire = _overview_wire(with_holdings=False)
    wire["unexpected"] = "boom"
    try:
        HoldingsOverview.model_validate(wire)
    except Exception as exc:  # pydantic ValidationError
        assert "unexpected" in str(exc)
    else:
        raise AssertionError("extra key should be forbidden")


# ── order-support figures ─────────────────────────────────────────────────────


def test_buying_power_roundtrip() -> None:
    wire = {"currency": "USD", "cashBuyingPower": "1500.25"}
    bp = BuyingPowerResponse.model_validate(wire)
    assert bp.currency == Currency.USD
    assert bp.cash_buying_power == Dec("1500.25")
    _roundtrip(bp, wire)


def test_sellable_quantity_roundtrip() -> None:
    wire = {"sellableQuantity": "3.25"}
    sq = SellableQuantityResponse.model_validate(wire)
    assert sq.sellable_quantity == Dec("3.25")  # fractional
    _roundtrip(sq, wire)


def test_commission_with_dates_roundtrip() -> None:
    wire = {
        "marketCountry": "KR",
        "commissionRate": "0.00015",
        "startDate": "2024-01-01",
        "endDate": "2024-12-31",
    }
    com = Commission.model_validate(wire)
    assert com.market_country == MarketCountry.KR
    assert com.commission_rate == Ratio("0.00015")
    assert com.start_date == date(2024, 1, 1)
    assert com.end_date == date(2024, 12, 31)
    dumped = com.model_dump(by_alias=True, mode="json")
    assert dumped == wire


def test_commission_no_dates() -> None:
    wire = {"marketCountry": "US", "commissionRate": "0.0025"}
    com = Commission.model_validate(wire)
    assert com.start_date is None
    assert com.end_date is None
    assert com.model_dump(by_alias=True, exclude_none=True, mode="json") == wire


def test_decimal_no_truncation() -> None:
    # A long fractional value must round-trip with no precision loss.
    wire = {"sellableQuantity": "0.12345678901234567890"}
    sq = SellableQuantityResponse.model_validate(wire)
    assert sq.sellable_quantity.value == Decimal("0.12345678901234567890")
    assert sq.model_dump(by_alias=True)["sellableQuantity"] == "0.12345678901234567890"
