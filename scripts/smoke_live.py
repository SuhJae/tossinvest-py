"""Read-only live smoke test against the Toss Securities Open API.

Credentials come from env (TOSSINVEST_CLIENT_ID / TOSSINVEST_CLIENT_SECRET).
This script ONLY calls read-only endpoints — it never creates, modifies, or
cancels an order. Run via scripts/smoke_live.sh (loads creds from the keychain).
"""

from __future__ import annotations

import asyncio
import os

from tossinvest import ClientConfig, TossClient
from tossinvest.model.enums import Currency


def _mask(s: str, keep: int = 4) -> str:
    s = str(s)
    return s if len(s) <= keep else s[:keep] + "…" + f"({len(s)} chars)"


async def main() -> int:
    cid = os.environ.get("TOSSINVEST_CLIENT_ID")
    secret = os.environ.get("TOSSINVEST_CLIENT_SECRET")
    if not cid or not secret:
        print("ERROR: set TOSSINVEST_CLIENT_ID / TOSSINVEST_CLIENT_SECRET")
        return 2

    ok = 0
    fail = 0

    def check(name: str, fn):
        return (name, fn)

    async with TossClient(ClientConfig(client_id=cid, client_secret=secret)) as client:
        print(f"== auth (client_id {_mask(cid)}) ==")

        # 1. accounts (also proves the OAuth token flow works)
        try:
            accounts = await client.accounts()
            ok += 1
            print(f"[OK] accounts: {len(accounts)} account(s)")
            for a in accounts:
                print(f"      seq={a.account_seq} type={a.account_type} no={_mask(a.account_no, 3)}")
        except Exception as e:
            fail += 1
            accounts = []
            print(f"[FAIL] accounts: {type(e).__name__}: {e}")

        # 2. market data — last price (Samsung Electronics)
        try:
            prices = await client.prices(["005930"])
            ok += 1
            p = prices[0]
            print(f"[OK] prices 005930: last={p.last_price} {p.currency} ts={p.timestamp}")
        except Exception as e:
            fail += 1
            print(f"[FAIL] prices: {type(e).__name__}: {e}")

        # 3. stock reference data
        try:
            infos = await client.stocks(["005930"])
            ok += 1
            si = infos[0]
            print(f"[OK] stocks 005930: {si.name} / {si.english_name} mkt={si.market} status={si.status}")
        except Exception as e:
            fail += 1
            print(f"[FAIL] stocks: {type(e).__name__}: {e}")

        # 4. exchange rate USD->KRW
        try:
            xr = await client.exchange_rate(Currency.USD, Currency.KRW)
            ok += 1
            print(f"[OK] exchange_rate USD/KRW: rate={xr.rate} change={xr.rate_change_type}")
        except Exception as e:
            fail += 1
            print(f"[FAIL] exchange_rate: {type(e).__name__}: {e}")

        # 5. KR market calendar
        try:
            cal = await client.kr_market_calendar()
            ok += 1
            print(f"[OK] kr_market_calendar: today={getattr(cal.today, 'date', cal.today)!r}")
        except Exception as e:
            fail += 1
            print(f"[FAIL] kr_market_calendar: {type(e).__name__}: {e}")

        # 6. account-scoped read-only (holdings + buying power) for the first account
        if accounts:
            acct = client.account(accounts[0].account_seq)
            try:
                h = await acct.holdings()
                ok += 1
                n = len(h.items)
                mv = h.market_value.amount
                print(f"[OK] holdings: {n} position(s), mktValue krw={mv.krw} usd={mv.usd}")
            except Exception as e:
                fail += 1
                print(f"[FAIL] holdings: {type(e).__name__}: {e}")

            try:
                bp = await acct.buying_power(Currency.KRW)
                ok += 1
                print(f"[OK] buying_power KRW: {bp}")
            except Exception as e:
                fail += 1
                print(f"[FAIL] buying_power: {type(e).__name__}: {e}")
        else:
            print("[skip] account-scoped checks (no accounts)")

    print(f"\n== live smoke: {ok} ok, {fail} fail ==")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
