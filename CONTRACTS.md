# tossinvest-py — Implementation Contracts (read before writing any module)

Python port of `tossinvest-rust`. The Rust reference is at `/Users/suhjae/Developer/tossinvest-rust`
(`DESIGN.md` = architecture; `crates/*/src/*.rs` = reference implementation). Port behavior faithfully,
but use idiomatic Python — do NOT transliterate Rust. Target **Python 3.11+**, **pydantic v2**, **httpx**.

These contracts are FROZEN. Every module must conform so the layers compose. If you believe a contract
is wrong, implement it as written and add a `# CONTRACT-NOTE:` comment; do not silently deviate.

## Package layout (src layout)
```
src/tossinvest/
  __init__.py            # public exports (TossClient, AccountClient, errors, key models)
  model/                 # L0 — pure data, NO http/asyncio. pydantic + Decimal only.
    __init__.py          # re-exports every public model symbol
    scalar.py            # OpenStr base, Dec, Ratio, Percent, IntQty
    newtype.py           # Symbol, OrderId, ClientOrderId, Cursor, RequestId, IsinCode, AccountSeq
    enums.py             # Currency, MarketCountry, Side, OrderType, TimeInForce, RateChangeType, OrderStatus, AccountType, LifecycleGroup
    envelope.py          # ApiResponse[T], ErrorResponse
    error.py             # ErrorCode, ErrorData, ApiError (model), ErrorKind
    market_data.py       # Orderbook/Price/Trade/PriceLimit/Candle + page responses
    market_info.py       # ExchangeRate, KR/US market calendars
    stock.py             # StockInfo, KrMarketDetail, StockWarning
    account.py           # Account, HoldingsOverview, HoldingsItem, Price(krw/usd), buying-power/sellable/commission
    order.py             # OrderCreateRequest (+ classmethods), OrderModifyRequest, Order, OrderExecution, OrderResponse, OrderOperationResponse, PaginatedOrderResponse
  rate/                  # L0.5 — rate limiting. May import model.enums only.
    __init__.py
    groups.py            # RateLimitGroup enum + TPS table + KST peak-window effective_tps()
    limiter.py           # GCRA async limiter + RateLimiterRegistry (per-group buckets)
    dynamic.py           # DynamicLimiter (AIMD), Feedback, RateLimitHeaders
  client/                # L1-L3 — async client. Imports model + rate.
    __init__.py
    config.py            # ClientConfig (base_url, credentials, timeouts)
    errors.py            # TossError hierarchy (exceptions): TossApiError(wraps model.ApiError), TransportError, AuthError
    transport.py         # Transport Protocol + HttpxTransport + (test) MockTransport
    auth.py              # TokenManager (OAuth client_credentials, single-flight, proactive refresh)
    api.py               # one async fn per operationId; call(...) does status-split decode
    client.py            # TossClient (L3) + AccountClient (account-scoped handle)
tests/                   # pytest; mirror module names: test_scalar.py, test_order.py, ...
```

## Cross-cutting rules (from DESIGN.md §1)
1. **Decimals are strings on the wire** → `Decimal`, never `float`. Serialize to JSON string, parse from string. Forbid float coercion.
2. **Open enums tolerate unknowns** → unknown wire value is preserved verbatim, never raises, never dropped. (NOT stdlib StrEnum.)
3. **Envelope split by HTTP status** → 2xx decodes `ApiResponse[T]`; 4xx/5xx decodes `ErrorResponse`. Decode by status; do not try both.
4. **Nullable is meaningful** → only specific fields are `X | None`. Required fields have no default. Use `model_config = ConfigDict(extra="forbid")` on response models. Do NOT blanket-Optional.

## FROZEN naming & signatures

### model/scalar.py
- `class OpenStr` — base for open enums. Subclasses define `_KNOWN: frozenset[str]` and class-constant members.
  - (de)serializes as a **bare JSON string** via `__get_pydantic_core_schema__`.
  - `.value: str` (raw), `.is_known -> bool`, `__eq__`/`__hash__` by value, `__str__ -> value`.
  - Construct from any str without raising. Known constants exposed as class attributes (e.g. `Currency.KRW`).
- `class Dec` — pydantic `RootModel`-style wrapper over `Decimal`, wire = string. Exposes `.value: Decimal`,
  arithmetic via the underlying Decimal where convenient, `__str__`, comparisons. `Dec.parse(str)` / accepts str|int|Decimal (NOT float).
- `class Ratio(Dec)` and `class Percent(Dec)` — distinct subclasses (ratio `0.1077` = 10.77%, percent = published rate). Keep them distinct types.
- `class IntQty` — non-negative integer, wire = string. Validator rejects negative / non-integer. `IntQty.from_int(n)`. Frozen.
- All scalar wrappers are immutable (frozen).

### model/newtype.py
- Opaque string ids — implement as `OrderId`, `ClientOrderId`, `Cursor`, `RequestId`, `IsinCode` as **`typing.NewType('X', str)`** (mypy-only distinctness, transparent serde). `AccountSeq = NewType('AccountSeq', int)`.
- `Symbol` and `ClientOrderId` need validation when CONSTRUCTED BY THE USER → provide validating constructors/`Annotated` constrained types:
  - `Symbol` pattern `^[A-Za-z0-9.\-]+$`; `ClientOrderId` pattern `^[A-Za-z0-9_\-]+$`, max length 36.
  - For request bodies, use `Annotated[str, StringConstraints(...)]`. For response fields, plain `str` (server is source of truth).

### model/enums.py (all open via OpenStr unless noted)
- `Currency` {KRW, USD} · `MarketCountry` {KR, US} · `OrderType` {LIMIT, MARKET} · `TimeInForce` {DAY, CLS, OPG} · `RateChangeType` {UP, EQUAL, DOWN} · `AccountType` {BROKERAGE}
- `Side` {BUY, SELL} — closed is fine (spec doesn't mark open), but still implement via OpenStr for uniformity.
- `OrderStatus` — open enum, 10 known values: PENDING, PARTIAL_FILLED, PENDING_CANCEL, PENDING_REPLACE, FILLED, CANCELED, REJECTED, REPLACED, CANCEL_REJECTED, REPLACE_REJECTED. Methods: `.is_open()`, `.is_terminal()`, `.group() -> LifecycleGroup | None` (None for unknown — don't guess).
- `LifecycleGroup` {OPEN, CLOSED} — distinct type, used by `GET /orders?status=` filter.

### model/error.py
- `ErrorCode(OpenStr)` — all documented codes (see `tossinvest-rust/crates/tossinvest-model/src/error.rs`) + unknown-preserving.
- `ErrorData` — pydantic model, all fields optional (e.g. `retry_after_seconds: int | None`, `retry_after_at`, `tick_size: Dec | None`, ...), allow extra.
- `ApiError` — pydantic model: `request_id: RequestId | None`, `code: ErrorCode`, `message: str`, `data: ErrorData | None`. Add `.kind() -> ErrorKind` and `.is_retryable() -> bool`.
- `ErrorKind` — small enum: RATE_LIMITED, OPERATION_IN_PROGRESS, ALREADY_TERMINAL, ORDER_HOURS_CLOSED, RESTRICTED, OTHER. Map known codes; default OTHER (non-retryable).

### model/envelope.py
- `class ApiResponse(BaseModel, Generic[T]): result: T`
- `class ErrorResponse(BaseModel): error: ApiError`

### model/order.py
- `OrderCreateRequest` — public API is **classmethods** (the only happy-path constructors):
  - `OrderCreateRequest.limit(symbol, side, quantity, price, *, time_in_force=DAY, client_order_id=None, confirm_high_value_order=False)`
  - `OrderCreateRequest.market(symbol, side, quantity, *, ...)`
  - `OrderCreateRequest.market_amount(symbol, side, order_amount, *, ...)`  # US MARKET only, USD
  - Internally a discriminated union of QuantityBased | AmountBased with NO wire discriminator; serialize as the bare object; deserialize via a presence-based `Discriminator`. Cross-field `model_validator(mode="after")` enforces: LIMIT requires price; MARKET forbids price; amount-based is MARKET only.
  - `.to_wire() -> dict` producing the exact JSON body (omit None; omit `confirmHighValueOrder` when False is acceptable per server — keep it simple: include confirmHighValueOrder only when True).
- `OrderModifyRequest{ order_type, quantity?, price?, confirm_high_value_order }` — KR requires quantity; US forbids it (validate at call site / leave as runtime note).
- `Order`, `OrderExecution`, `OrderResponse{order_id, client_order_id?}`, `OrderOperationResponse{order_id}` (NEW id), `PaginatedOrderResponse{orders, next_cursor, has_next}`.

### JSON field naming
Wire uses **camelCase** (`accountSeq`, `clientOrderId`, `lastPrice`, `upperLimitPrice`). Python attributes use **snake_case**.
Bridge with pydantic: `model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")`
(import `from pydantic.alias_generators import to_camel`). Response models decode by alias; request bodies serialize by alias (`model_dump(by_alias=True, exclude_none=True)`).

### rate/groups.py
- `RateLimitGroup(Enum)`: AUTH, MARKET_DATA, MARKET_DATA_CHART, STOCK, MARKET_INFO, ACCOUNT, ASSET, ORDER, ORDER_HISTORY, ORDER_INFO.
- TPS table (DESIGN §0): AUTH=5, MARKET_DATA=10, MARKET_DATA_CHART=5, STOCK=5, MARKET_INFO=3, ACCOUNT=1, ASSET=5, ORDER=6, ORDER_HISTORY=5, ORDER_INFO=6.
- Peak window 09:00–09:10 **KST** (`zoneinfo.ZoneInfo("Asia/Seoul")`): ORDER and ORDER_INFO drop 6→3.
- `effective_tps(group, now_kst) -> int`.

### rate/limiter.py
- `class RateLimiterRegistry` — holds one limiter per group; `async def acquire(group)` waits for a permit (GCRA, burst=1). The implementation is a **hand-rolled GCRA** (`rate/limiter.py::GcraLimiter`), the chosen approach — `aiolimiter` is NOT a dependency. `set_rate(group, tps)` swaps the bucket (lock-guarded attribute reassignment is fine — single event loop). Preserve burst=1 + drain-on-decrease semantics (see `tossinvest-rust/crates/tossinvest-rate`).

### rate/dynamic.py
- `RateLimitHeaders` (parsed `X-RateLimit-Limit/Remaining/Reset`, `Retry-After`), `Feedback` (success/429/5xx/timeout + headers), `DynamicLimiter.apply_feedback(fb, now, now_kst)` AIMD — port the control law + tests from `tossinvest-rust/crates/tossinvest-rate/src/dynamic.rs` faithfully (header-authoritative, AIMD on undocumented 429, bounded [floor, documented_baseline], cooldown/hysteresis). Use `time.monotonic()` floats for Instant/Duration.

### client/transport.py
- `class Transport(Protocol): async def execute(self, request: httpx.Request) -> httpx.Response`
- `HttpxTransport` wraps `httpx.AsyncClient`. `MockTransport` for tests (or use respx in tests directly).

### client/auth.py
- `TokenManager(transport, config)` — `async def token() -> str`. OAuth `client_credentials` form POST to `/oauth2/token`.
  Proactive refresh (60s skew), **single-flight** via `asyncio.Lock` + double-check, reactive-401 invalidate via `invalidate()`.
  Secrets: store client_secret privately; never log it.

### client/api.py
- One `async def` per operationId taking a `caller`/transport + typed params, returning the typed model.
- `async def call(transport, token_manager, registry, method, path, group, *, params=None, json=None, response_model, account_seq=None, idempotent=True)`:
  acquires rate-limit permit for `group`, injects `Authorization: Bearer`, injects `X-Tossinvest-Account` when account_seq given,
  sends, then **status-split**: 2xx → `ApiResponse[response_model]`, else → `ErrorResponse` → raise `TossApiError`.
  Retry policy: on retryable (429 with Retry-After / 5xx) back off; **never auto-retry a non-idempotent POST /orders without clientOrderId**.

### client/client.py
- `TossClient(config)` — top-level. `async def __aenter__/__aexit__`. Stateless market/stock/market-info methods live here.
  - `client.account(seq: AccountSeq) -> AccountClient` returns a handle; account-scoped endpoints (holdings, orders, order-info) exist ONLY on `AccountClient`, which injects the account header centrally (so `account-header-required` is structurally unreachable).
- `AccountClient` methods: `holdings()`, `buying_power(...)`, `sellable_quantity(symbol)`, `commissions(...)`, `create_order(req)`, `modify_order(order_id, req)`, `cancel_order(order_id)`, `get_order(order_id)`, `get_orders(filter=..., cursor=...)`.

## Endpoint map (operationId → method, path, group, account?)
See DESIGN.md §0 table. Authoritative spec: `tossinvest-rust/.docs/openapi.json`. Reference impl: `tossinvest-rust/crates/tossinvest/src/api.rs` + `client.rs`.

## Testing
- Pure model tests: golden round-trip (parse wire JSON → model → re-serialize == wire) for scalars, envelopes, each domain. Cover: empty holdings, null usd, partial-fill-on-canceled, holiday calendar nulls, unknown enum preserved, decimal max-length no truncation.
- Rate tests: port the AIMD/burst tests from Rust.
- Client tests: use `respx` to mock httpx; assert status-split decode, account-header injection, single-flight token (concurrent burst → one token fetch), non-idempotent-create-not-retried.
- All async tests use `pytest-asyncio` (asyncio_mode=auto already set).
- The interpreter is at `./.venv/bin/python` (run `./.venv/bin/python -m pytest`, `-m ruff`, `-m mypy`).

---

# L4 / L5 — Stateful & Control Plane (read before writing state/)

Reference: `tossinvest-rust/DESIGN.md` §4 (stateful/observable) + §5 (control plane), and
`tossinvest-rust/crates/tossinvest-state/src/{lib.rs,runtime.rs,core/event.rs,core/state.rs,core/view.rs,core/mod.rs}`
+ `tests/{projection.rs,runtime.rs}`. KEY PORTING INSIGHT: under a single asyncio event loop the single-writer
guarantee is FREE — no arc-swap, no locks on the projection. A snapshot is an immutable reference; readers capture
it into a local first. Do NOT use `__del__` for leases — use explicit release + context managers.

## Package layout
```
src/tossinvest/state/
  __init__.py            # re-export StateHandle, SchedulerConfig, ProjectedState, OrderView, Lifecycle, DomainEvent, RefreshTarget, leases
  core/                  # runtime-AGNOSTIC, NO asyncio/httpx. pure & replay-testable.
    __init__.py
    event.py             # DomainEvent (union of frozen dataclasses) + Sequenced[E]
    view.py              # OrderView, Lifecycle (enum), ClosedReason, OrderKey, ProjectedState
    reconcile.py         # pure: Order/Price/Holdings snapshots + commands -> list[DomainEvent] (FSM rules from DESIGN §2/§4.7)
    project.py           # ProjectedState.apply(event) -> new state: PURE, idempotent, terminal-latched
    schedule.py          # Cadence tiers (Hot/Working/Idle/Stopped) + deadline math, Clock-driven, pure
    driver.py            # StateDriver: poll(now)->Due(work, deadline); ingest(WorkResult)->list[DomainEvent]. sync step-function.
    invalidate.py        # L5: InvalidationRules Protocol + DefaultRules + DirtySet (mark/coalesce/demand-gate). pure.
  runtime.py             # L4 asyncio: StateHandle, the single-writer pump, subscriber registry, watch/broadcast bridges, leases
  control.py             # L5: RefreshTarget/RefreshOutcome, SchedulerConfig/AppliedConfig + clamp math, CadenceHint
```

## FROZEN core types (DESIGN §4.5)
- `OrderKey` — `Local(LocalId) | Server(OrderId)`; optimistic rows start Local, rekey on confirm.
- `DomainEvent` — union of FACTS (frozen dataclasses), each carrying `seq` once sequenced via `Sequenced`. At minimum:
  `OrderSubmitted, OrderConfirmed, OrderObserved, OrderTransitioned, FillAdded, OrderFinalized, OrderEvicted, OpSubmitted, OpAccepted, CancelRejectedReverted, ReplaceRejectedReverted, ReplacedLinked, SubmitFailed, HoldingsUpdated, PriceTick, OrderbookTick, Stopped`.
- `Lifecycle` (enum the renderer matches on): `SubmittingPending, Working, Closing(kind), Closed(reason), UnknownStatus, SubmitRejected(retryable, message)`.
- `OrderView` — `key, server_id?, symbol, side, status: OrderStatus, lifecycle, quantity: IntQty, filled: Dec (=execution.filledQuantity), price?, pending_op?, links`.
- `ProjectedState` — `orders: dict[OrderKey, OrderView]`, `holdings: HoldingsOverview | None`, `prices: dict[str, PriceResponse]`, `orderbooks`, `generation: int`, `stopped: bool` (+ private server/op index for O(1) id resolution). `apply(event)` is PURE, idempotent, terminal-latched (`seq == generation`).

## FROZEN public handle (DESIGN §4.5 + §5.6) — `state/runtime.py`
```python
class StateHandle:
    @classmethod
    async def spawn(cls, account: AccountClient, config: SchedulerConfig | None = None) -> "StateHandle"
    def snapshot(self) -> ProjectedState                       # wait-free: returns current immutable state
    def subscribe(self, callback: Callable[[Sequenced[DomainEvent]], None]) -> Subscription  # runtime-free
    def events(self) -> AsyncIterator[Sequenced[DomainEvent]]   # asyncio broadcast (bounded, drop+mark-lagged)
    def watch(self) -> AsyncIterator[ProjectedState]            # latest-snapshot stream
    def watch_orders(self) -> OrdersLease                       # context manager; demand lease (explicit release)
    def watch_prices(self, symbols: list[str]) -> PricesLease   # N leases coalesce -> one batched prices poll
    async def create_order(self, req: OrderCreateRequest) -> SubmitToken  # optimistic provisional row now
    async def modify_order(self, order_id: OrderId, req: OrderModifyRequest) -> SubmitToken
    async def cancel_order(self, order_id: OrderId) -> SubmitToken
    def seed_orders(self, orders: list[Order]) -> None          # feed a one-shot result in, no extra network
    async def refresh(self, target: RefreshTarget) -> RefreshOutcome   # L5; resolves at fold-time (seq), coalesces in-flight
    def reconfigure(self, config: SchedulerConfig) -> AppliedConfig    # L5; returns as-applied (budget-clamped)
    async def shutdown(self) -> None                            # also via async context manager; cancels pump, emits Stopped
```
Leases are async context managers (`async with handle.watch_prices([...]) as lease:`), with an explicit `.close()`;
a `__del__` may emit a leak *warning* only, never the primary release. The pump is ONE asyncio task (single writer):
publish snapshot BEFORE notifying subscribers; `seq == snapshot.generation`.

## L5 control (DESIGN §5) — `state/control.py`
- `RefreshTarget`: `All | Orders | Order(id) | Holdings | BuyingPower | Sellable(sym) | Prices(syms) | Orderbook(sym)`.
- `RefreshOutcome{seq, admitted_after, coalesced, legs}`.
- `SchedulerConfig` (lane base/floor/ceil) → composed into the §4.6 cadence tiers; `AppliedConfig` is the as-applied (clamped) result. Clamp: `applied_floor = max(requested_floor, items_in_group / max(effective_tps - other_demand - headroom, MIN_AVAIL), HARD_MIN)`.
- Cross-resource invalidation via `core/invalidate.py`: `InvalidationRules.stale(cause) -> list[Resource]`; coalesced `DirtySet`; demand-gated (`dirty ∧ leased`); produces scheduling pressure (priority-2 work), never data.
- Priority within a group budget: 0 user-refresh/post-mutation kick → 1 op-resolution/terminal capture → 2 dirty invalidation → 3 periodic OPEN sweep → 4 market data. `headroom` reserve protects the sweep.

## Reconciler behavior that MUST be correct (DESIGN §4.1, §4.7)
- The `GET /orders?status=OPEN` sweep is the SOLE authority for "is open"; drop-from-sweep (set difference) is the ONLY terminal-fetch trigger (`status=CLOSED` 400s). Terminal is a MONOTONE LATCH (late/dup terminal snapshots are no-ops).
- Partial fills orthogonal to status; modify/cancel mint a NEW orderId; `*_REJECTED` spawns a sibling and the original REVERTS; `REPLACED` links original→replacement. Unknown status → `UnknownStatus`, kept polled, warn.
- Adaptive cadence: Hot (op in-flight or PARTIAL_FILLED) ~300-500ms floor / Working ~1-2s / Idle (suspend order lane) / Stopped (parked). AIMD + jitter. Market data is demand-driven via price leases.

## Also in this phase
- Wire the existing `rate/dynamic.py` `DynamicLimiter` AIMD feedback into `client/api.py` `call()`: build `Feedback` from each response (headers + status), feed the per-group `DynamicLimiter`, honor `parked_until`, and `registry.set_rate(group, dl.effective_tps())`. Keep the static GCRA acquire too. Preserve the non-idempotent-create-never-retried rule.
