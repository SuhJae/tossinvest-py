# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). While on `0.x`, minor
versions may contain breaking changes.

## [0.1.0] - 2026-06-16

Initial alpha release of the `tossinvest` package — a Python port of
[`tossinvest-rust`](https://github.com/SuhJae/tossinvest-rust). Targets Python 3.11+,
pydantic v2, and httpx.

### Added
- **Model (L0)** — pure, runtime-free data types for the Toss Securities Open API:
  unknown-tolerant open enums, exact decimals (`Decimal`, never `float`),
  status-split response envelopes, typed errors, and the order FSM types.
- **Rate (L0.5)** — per-endpoint-group rate-limiting policy: the TPS table plus the
  09:00–09:10 KST peak-window schedule over a hand-rolled GCRA limiter registry, and a
  dynamic AIMD controller that adapts to server throttling (header-authoritative).
- **Client (L1–L3)** — async REST client: OAuth2 client-credentials auth with
  single-flight proactive refresh, a mockable `Transport` seam, an
  auth/account/rate-limit/retry request pipeline, the full typed endpoint surface
  (market data, stock info, market calendars, accounts, holdings, orders), and typed
  errors. An account-scoped client handle makes the `X-Tossinvest-Account` header
  unforgettable.
- **State (L4)** — stateful, observable layer: a single-writer reconciler holding live
  order/holdings/market state with snapshot + delta-stream subscriptions, optimistic
  order rows, adaptive polling cadence, and demand-gated leases.
- **Control (L5)** — control plane: on-demand `refresh` targets that resolve at
  fold-time, budget-clamped `reconfigure`, and cross-resource invalidation.

[0.1.0]: https://github.com/SuhJae/tossinvest-py/releases/tag/v0.1.0
