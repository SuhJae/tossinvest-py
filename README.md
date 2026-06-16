# tossinvest

Async Python client for the **Toss Securities (토스증권) Open API** — a faithful port of
[`tossinvest-rust`](https://github.com/SuhJae/tossinvest-rust).

- Pure REST client with OAuth2 `client_credentials` auth
- Exact decimals (`Decimal`, never `float`), unknown-tolerant open enums, status-split envelope decoding
- Per-group rate limiting (GCRA + adaptive AIMD) with the 09:00–09:10 KST peak-window awareness
- Account-scoped client handle so the `X-Tossinvest-Account` header is unforgettable

> Status: alpha. Stateless SDK (model → rate → client). Stateful/observable layer is planned.

## Install

```bash
pip install tossinvest
```

## Quickstart

```python
import asyncio
from tossinvest import TossClient, ClientConfig

async def main():
    async with TossClient(ClientConfig(client_id="...", client_secret="...")) as client:
        price = await client.price("005930")
        print(price.last_price, price.currency)

asyncio.run(main())
```

## License

Apache-2.0
