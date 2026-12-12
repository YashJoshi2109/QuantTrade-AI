# Brokerage Connect (read-only) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A signed-in user picks their broker, links it read-only, sees synced holdings and investment activity on desktop and mobile, and asks the Copilot to research their own holdings. Plaid is the live provider. SnapTrade is built behind a switch that stays off until the paid Launch plan.

**Architecture:**
- A provider-neutral `linked` module (`backend/app/services/linked/`) owns these things:
  - encrypted credentials;
  - normalized holdings and transactions;
  - sync;
  - webhooks;
  - deletion.
- Plaid and SnapTrade are adapters behind one `LinkedProvider` protocol.
- The backend broker catalog routes each broker to a provider and enforces a lifetime slot budget per provider (Plaid Trial: 10 Items, never freed).
- Linked data lives in its own tables, not in the manual portfolio ledger. The Copilot reads it through a per-user tool.

**Tech Stack:**
- Backend: FastAPI (sync SQLAlchemy, `create_all` plus `ensure_*` hooks, no Alembic), `plaid-python==47.0.0`, `snaptrade-python-sdk==13.4.13`, `cryptography` (Fernet), `python-jose` (ES256 webhook JWT), APScheduler plus Redis lease, pytest with in-memory sqlite.
- Frontend: Next.js 16 / React 18, `react-plaid-link@5.0.0`, `snaptrade-react@3.2.5` (dynamic import, `ssr:false`), React Query, vitest.

**Spec:** this plan. The research reports are summarized in "Decisions" below.

## Decisions (from research, 2026-11-30)

- **Plaid Trial:**
  - The limit is 10 Production Items, counted at `/item/public_token/exchange`. `/item/remove` never frees a slot.
  - One Link session at one institution is 1 Item.
  - `products:["investments"]` bills Holdings only. The first `/investments/transactions/get` adds the Transactions subscription.
  - Teams created after 2026-11-18 get 30 days of history at Link; the full history arrives with `HISTORICAL_UPDATE`.
- **SnapTrade:**
  - The free "Build" plan is "testing and personal use only", for one connected user. Real users need Launch ($100/mo plus $1/user Daily).
  - The adapter ships disabled (`SNAPTRADE_ENABLED=0`), and dev uses the SnapTrade sandbox only.
- **Routing (beta):** every supported broker routes to Plaid. When SnapTrade is enabled, Robinhood, IBKR, Webull, Public, tastytrade, Coinbase, Wealthsimple and Questrade prefer SnapTrade. The user never picks a provider (Hick's law); they pick a broker.
- **Scope:** read-only only. No notifications or pushes; SnapTrade's compliance policy requires analysis to be "pull-based". The Copilot answers only when asked.
- **Data sent to the LLM:** ticker, security name, quantity, market value, weight and cost basis only. Never account numbers, masks, institution account names or tokens.

## Global Constraints

- Never return `access_token`, `user_secret`, `item_id` secrets or provider IDs that act as credentials to the frontend.
- Credentials are encrypted at rest with `MultiFernet` keyed by `LINKED_TOKEN_KEYS` (comma-separated Fernet keys, the first one encrypts).
- No new module imported by `api/portfolios.py`, `services/portfolio_ledger.py` or `services/portfolio_pricing.py` may contain `broker` or `connect` in its name; `tests/test_portfolios_api.py:271` enforces this. All new code lives under `app/services/linked/` and `app/api/linked.py`.
- `client_user_id` sent to Plaid is `str(user.id)`, never an email.
- Plaid `redirect_uri`: `https://www.quanttrade.us/linked/oauth`. Webhook: `https://www.quanttrade.us/api/v1/linked/plaid/webhook`.
- Kill switches:
  - `LINKED_ENABLED` (default `1`);
  - `PLAID_ITEM_LIMIT` (default `10`);
  - `SNAPTRADE_ENABLED` (default `0`);
  - `LINKED_TRANSACTIONS_ENABLED` (default `0`, because it starts a second Plaid subscription after upgrade).
- Consent copy (exact): "QuantTrade AI uses {Plaid|SnapTrade}, a third-party service, to connect your brokerage account read-only. We can see holdings and activity. We cannot place trades or move money. Your holdings (tickers, quantities, values) are processed by our AI provider to answer your questions. Disconnect anytime to delete this data." Show it with an unchecked checkbox and an "Agree and Continue" button, and store a `link_consents` row.
- Desktop and mobile change together, through shared components in `frontend/src/components/linked/` and the client in `frontend/src/lib/linked.ts`.
- UI copy and disclaimers: "Read-only. Informational only, not investment advice." No "grow your money".
- Commits authored by Yash Joshi with no Co-Authored-By or "Generated with" lines.

## Review Focus

1. **The same broker is linked twice** (double tap, or a user re-links after an error). Expected: duplicate detected by `institution_id` before exchange, no slot spent, 409 "already linked, use Fix connection".
2. **Slot budget exhausted** (the 11th exchange attempt). Expected: link-token creation is refused up front with 409 `slots_full`, and the catalog marks Plaid brokers "Waitlist". Exchange re-checks inside a row lock, so two parallel users cannot both take slot 10.
3. **Holdings with null ticker** (cash, money market, mutual fund, 401k CIT, options, crypto with `unofficial_currency_code`). Expected: no crash. Cash is folded into `cash_value`. Options use `option_contract`. The display symbol falls back to name. The Copilot gets only rows with a ticker.
4. **Webhook forgery or replay.** Expected: 401 for a bad signature, wrong alg, `iat` older than 300 s or a body hash mismatch. Duplicate `webhook_id`/body hash is ignored, idempotently.
5. **User deletes their account or disconnects mid-sync.** Expected: provider remove is called best-effort, all linked rows are deleted, a sync job for a vanished connection exits quietly, and the slot counter is unchanged (Plaid).

---

## File map

```
backend/app/services/linked/
  __init__.py
  crypto.py          # seal()/open_() with MultiFernet
  models.py          # LinkedConnection, LinkedAccount, LinkedHolding, LinkedTransaction, LinkConsent, ProviderSlot
  types.py           # NormalizedAccount/Holding/Transaction dataclasses, LinkedProvider Protocol
  catalog.py         # BROKERS table + route_broker()
  slots.py           # reserve_slot()/slots_left() with row lock
  plaid_adapter.py   # Plaid client + normalize_* pure functions
  plaid_webhook.py   # ES256 JWT verification
  snaptrade_adapter.py   # disabled by default
  snaptrade_webhook.py   # HMAC verification
  sync.py            # sync_connection(), scheduled job
  delete.py          # remove_connection(), remove_all_for_user()
backend/app/api/linked.py
backend/app/services/copilot/linked_tools.py
backend/tests/linked/ (fixtures/*.json, test_*.py)
frontend/src/lib/linked.ts, frontend/src/lib/useLinked.ts, frontend/src/lib/linked.test.ts
frontend/src/components/linked/ BrokerPicker.tsx, ConsentStep.tsx, PlaidLinkButton.tsx, SnapTradePortal.tsx, LinkedAccountsPanel.tsx, LinkedHoldingsTable.tsx
frontend/src/app/linked/oauth/page.tsx
```

---

### Task 1: Encryption helper and config

**Files:**
- Create: `backend/app/services/linked/__init__.py`, `backend/app/services/linked/crypto.py`, `backend/tests/linked/test_crypto.py`
- Modify:
  - `backend/app/config.py` (add settings after `:73`);
  - `backend/requirements.txt` and `backend/requirements-production.txt` (pin `cryptography>=43`, `plaid-python==47.0.0`, `snaptrade-python-sdk==13.4.13`).

**Interfaces:**
- Produces:
  - `seal(plaintext: str) -> str`;
  - `open_(token: str) -> str`;
  - `class LinkedCryptoError(Exception)`.
- Settings:
  - `LINKED_ENABLED: bool=True`;
  - `LINKED_TOKEN_KEYS: str=""`;
  - `PLAID_CLIENT_ID: str=""`, `PLAID_SECRET: str=""`, `PLAID_ENV: Literal["sandbox","production"]="sandbox"`;
  - `PLAID_ITEM_LIMIT: int=10`;
  - `PLAID_WEBHOOK_URL: str=""`, `PLAID_REDIRECT_URI: str=""`;
  - `LINKED_TRANSACTIONS_ENABLED: bool=False`;
  - `SNAPTRADE_ENABLED: bool=False`, `SNAPTRADE_CLIENT_ID: str=""`, `SNAPTRADE_CONSUMER_KEY: str=""`.

- [ ] **Step 1: Write failing tests.**
  - `test_round_trip` checks `open_(seal("access-sandbox-x")) == "access-sandbox-x"`.
  - `test_ciphertext_differs_each_call`.
  - `test_rotation`: a value sealed under key A opens after `LINKED_TOKEN_KEYS="B,A"`.
  - `test_missing_keys_raises` raises `LinkedCryptoError` when `LINKED_TOKEN_KEYS=""`.
- [ ] **Step 2:** Run `cd backend && pytest tests/linked/test_crypto.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement `crypto.py`. Build `MultiFernet([Fernet(k) for k in keys])` lazily from settings, re-reading on each call so tests can monkeypatch. Never log plaintext. Add the settings and pins.
- [ ] **Step 4:** Run the tests again. Expected: PASS.
- [ ] **Step 5:** Commit `feat(linked): encrypted credential helper and settings`.

### Task 2: Data model

**Files:**
- Create: `backend/app/services/linked/models.py`, `backend/tests/linked/test_models.py`
- Modify: `backend/app/main.py:68-130` (import the models so `create_all` registers them)

**Interfaces:** Produces these SQLAlchemy models on `app.db.database.Base`:
- **`LinkedConnection`** (`linked_connections`):
  - `id` (UUID string PK), `user_id` (FK users ON DELETE CASCADE, indexed), `provider` (`plaid|snaptrade`);
  - `provider_item_id` (unique per provider), `credential_enc` (Text);
  - `institution_id`, `institution_name`, `broker_slug`;
  - `status` (`active|login_required|pending_disconnect|revoked|error`);
  - `history_ready` (bool), `last_synced_at`, `last_error_code`, `created_at`.
  - Unique `(user_id, provider, institution_id)`.
- **`LinkedAccount`:** `id`, `connection_id` (FK CASCADE), `provider_account_id`, `name`, `type`, `subtype`, `currency`, `cash_value`, `total_value`, `updated_at`. No mask.
- **`LinkedHolding`:**
  - `id`, `account_id` (FK CASCADE);
  - `symbol` (nullable), `display_name`, `security_type` (`equity|etf|mutual_fund|option|crypto|fixed_income|cash|other`);
  - `quantity`, `price`, `market_value`, `cost_basis`, `currency`;
  - `option_underlying`, `option_type`, `option_strike`, `option_expiry`, `as_of`.
- **`LinkedTransaction`:** `id`, `account_id` (FK CASCADE), `provider_txn_id` (unique per account), `date`, `type` (`buy|sell|dividend|fee|transfer|cash|other`), `subtype`, `symbol`, `quantity`, `price`, `amount`, `currency`.
- **`LinkConsent`:** `id`, `user_id` (FK CASCADE), `provider`, `copy_version` (str), `accepted_at`, `ip_hash`.
- **`ProviderSlot`:** `provider` (PK), `used` (int), `limit` (int). It is NOT deleted on disconnect, and the Plaid count only grows.

- [ ] **Step 1: Write failing tests.**
  - `test_cascade_on_connection_delete`: deleting a connection removes its accounts, holdings and transactions.
  - `test_unique_user_provider_institution`: a second insert raises `IntegrityError`.
  - `test_provider_slot_survives_connection_delete`.
  Use the sqlite plus `StaticPool` pattern from `tests/test_portfolios_api.py:23-69`, with `PRAGMA foreign_keys=ON`.
- [ ] **Step 2:** Run `pytest tests/linked/test_models.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the models and register the import in `main.py`.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit `feat(linked): connection, account, holding, transaction, consent and slot tables`.

### Task 3: Broker catalog, routing and slot budget

**Files:**
- Create: `backend/app/services/linked/catalog.py`, `backend/app/services/linked/slots.py`, `backend/tests/linked/test_catalog.py`, `backend/tests/linked/test_slots.py`

**Interfaces:**
- `BrokerEntry(slug: str, name: str, plaid_institution_id: str | None, snaptrade_slug: str | None, prefer: Literal["plaid","snaptrade"])`.
- `BROKERS: tuple[BrokerEntry, ...]` contains robinhood ins_54, fidelity ins_12, schwab ins_11, vanguard, interactive-brokers, etrade, webull, public ins_138369, tastytrade, merrill, sofi, m1, coinbase, firstrade, tradestation, wealthsimple, questrade.
  - Look up the missing Plaid ids in Sandbox `/institutions/search` during this task and record them.
  - Set `prefer="snaptrade"` for robinhood, interactive-brokers, webull, public, tastytrade, coinbase, wealthsimple and questrade.
- `route_broker(slug: str, *, snaptrade_enabled: bool, slots_left: dict[str,int]) -> Literal["plaid","snaptrade"] | None`.
  - Use the preferred provider if it is enabled and has slots, otherwise the other one if it supports the broker and has slots, otherwise `None` (waitlist).
- `slots_left(db, provider) -> int`.
- `reserve_slot(db, provider) -> None`: `SELECT ... FOR UPDATE` on `ProviderSlot`. Raises `SlotsFullError` when `used >= limit`, otherwise increments `used`. The limit is seeded from `PLAID_ITEM_LIMIT`. SnapTrade's limit is `10**9` (paid per user).

- [ ] **Step 1: Write failing tests.**
  - `test_route_prefers_plaid_when_snaptrade_disabled("robinhood") == "plaid"`.
  - `test_route_snaptrade_when_enabled("webull") == "snaptrade"`.
  - `test_route_falls_back_when_preferred_full`.
  - `test_route_none_when_all_full`.
  - `test_reserve_until_limit_then_raises` (limit 2: two calls succeed, the third raises).
  - `test_every_broker_has_a_provider`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement both modules.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat(linked): broker catalog, routing, lifetime slot budget`.

### Task 4: Plaid adapter (normalizers and client)

**Files:**
- Create:
  - `backend/app/services/linked/types.py`, `backend/app/services/linked/plaid_adapter.py`;
  - `backend/tests/linked/fixtures/plaid_holdings.json` (Sandbox "John Smith Cash"-style: equity, ETF, cash with null ticker, option with `option_contract`, crypto with `unofficial_currency_code`, mutual fund with null ticker and a cusip);
  - `backend/tests/linked/fixtures/plaid_transactions.json` (buy, sell, qualified dividend, fee, deposit; sells carry negative amounts);
  - `backend/tests/linked/test_plaid_normalize.py`.

**Interfaces:**
- In `types.py`, frozen dataclasses `NormalizedAccount`, `NormalizedHolding` and `NormalizedTransaction` that mirror the Task 2 columns, plus:

  ```python
  class LinkedProvider(Protocol):
      name: str
      def create_link(self, user_id: str, *, broker: BrokerEntry, update_for: "LinkedConnection | None" = None) -> dict: ...
      def fetch_holdings(self, credential: str) -> tuple[list[NormalizedAccount], list[NormalizedHolding]]: ...
      def fetch_transactions(self, credential: str, start: date, end: date) -> list[NormalizedTransaction]: ...
      def remove(self, credential: str) -> None: ...
  ```

- In `plaid_adapter.py`:
  - `normalize_holdings(resp: dict) -> tuple[list[NormalizedAccount], list[NormalizedHolding]]`;
  - `normalize_transactions(resp: dict) -> list[NormalizedTransaction]`;
  - `class PlaidProvider(LinkedProvider)`, plus `exchange(public_token: str) -> tuple[str, str]` returning `(access_token, item_id)`;
  - `PlaidError(code: str, message: str)`, mapped from `plaid.ApiException` body `error_code`.

- [ ] **Step 1: Write failing tests.**
  - `test_cash_rows_fold_into_account_cash` (no `cash` holding row; `cash_value` equals the sum).
  - `test_option_uses_option_contract`: symbol is `None` and `option_underlying`, type, strike and expiry are set; quantity stays as given.
  - `test_null_ticker_falls_back_to_name`.
  - `test_crypto_currency_from_unofficial_code`.
  - `test_sell_amount_sign_normalized_positive_with_type_sell`.
  - `test_unknown_subtype_maps_to_other`.
  - `test_link_token_request_shape`: monkeypatch the client. It asserts `products == ["investments"]`, `country_codes == ["US"]`, `client_user_id == "42"`, and that webhook and redirect_uri come from settings. Update mode passes `access_token` and omits `products`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
  - SDK calls are synchronous; callers run them via `run_in_threadpool`.
  - Map `security.type`: `mutual fund`→`mutual_fund`, `derivative`→`option`, `cryptocurrency`→`crypto`, `fixed income`→`fixed_income`, null→`other`.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat(linked): Plaid adapter and normalizers`.

### Task 5: Sync and deletion services

**Files:**
- Create: `backend/app/services/linked/sync.py`, `backend/app/services/linked/delete.py`, `backend/tests/linked/test_sync.py`, `backend/tests/linked/test_delete.py`
- Modify:
  - `backend/app/main.py` (register the job in `_start_scheduler` next to `portfolio_daily_snapshots` at `:289-317`);
  - `backend/app/services/account_delete_service.py:22` (call `remove_all_for_user` before `db.delete(user)`).

**Interfaces:**
- `sync_connection(db, connection_id: str, *, provider: LinkedProvider | None = None, include_transactions: bool | None = None) -> SyncResult(holdings: int, transactions: int, status: str)`.
  - Replaces accounts and holdings for the connection inside one transaction.
  - Upserts transactions by `(account_id, provider_txn_id)`.
  - Fetches transactions only when `LINKED_TRANSACTIONS_ENABLED` is on and `history_ready` (Plaid), using the last 30 days or the full 24 months on the first ready sync.
  - Maps `ITEM_LOGIN_REQUIRED` to `status="login_required"` and `PRODUCT_NOT_READY` to a holdings-only sync.
  - Exits quietly if the connection is gone.
- `sync_all(db) -> int`: a daily cron at 22:30 UTC with id `linked_daily_sync`, using `max_instances=1, coalesce=True` and the Redis guard. It skips non-active connections.
- `remove_connection(db, connection_id: str, user_id: int) -> None`: calls provider `remove` best-effort (logging the error code only), then deletes the row (cascade). It does not touch `ProviderSlot`.
- `remove_all_for_user(db, user_id: int) -> int`.

- [ ] **Step 1: Write failing tests** with a fake provider.
  - `test_sync_replaces_holdings_not_duplicates` (run twice, same count).
  - `test_transactions_skipped_when_disabled`.
  - `test_transactions_upsert_idempotent`.
  - `test_login_required_sets_status`.
  - `test_sync_vanished_connection_is_noop`.
  - `test_remove_calls_provider_then_deletes`.
  - `test_remove_survives_provider_error`.
  - `test_account_delete_removes_linked` (call `delete_user_account` and assert no rows remain).
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement and wire the scheduler and account deletion.
- [ ] **Step 4:** Run `pytest tests/linked -v`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(linked): sync, daily job, disconnect and account-delete cleanup`.

### Task 6: Plaid webhook

**Files:**
- Create: `backend/app/services/linked/plaid_webhook.py`, `backend/tests/linked/test_plaid_webhook.py`

**Interfaces:**
- `verify_plaid_webhook(raw_body: bytes, jwt_header: str | None, *, key_lookup: Callable[[str], dict], now: float) -> None`. It raises `WebhookAuthError` on failure.
  1. The header must be present.
  2. The unverified header `alg == "ES256"`.
  3. The JWK is looked up by `kid` (a cache keyed by kid, filled from `/webhook_verification_key/get`).
  4. Verify with `jose.jwt.decode(..., algorithms=["ES256"])`.
  5. `iat >= now - 300`.
  6. `hmac.compare_digest(sha256(raw_body).hexdigest(), claims["request_body_sha256"])`.
- `handle_plaid_event(db, payload: dict) -> str`. Find the connection by `item_id`, then:
  - `HOLDINGS/DEFAULT_UPDATE` → enqueue sync;
  - `INVESTMENTS_TRANSACTIONS/HISTORICAL_UPDATE` → `history_ready=True` and sync;
  - `ITEM/ERROR` with `ITEM_LOGIN_REQUIRED` → `login_required`;
  - `ITEM/PENDING_DISCONNECT` → `pending_disconnect`;
  - `ITEM/LOGIN_REPAIRED` → `active`;
  - `USER_PERMISSION_REVOKED|USER_ACCOUNT_REVOKED` → delete stored data (`remove_connection` without the provider call).
  - It returns the action name. An unknown `item_id` returns `"ignored"`.

- [ ] **Step 1: Write failing tests.** Generate a P-256 key in the test and sign with `jose`.
  - `test_valid_signature_passes`.
  - `test_wrong_alg_rejected` (HS256).
  - `test_stale_iat_rejected` (now = iat + 301).
  - `test_body_hash_mismatch_rejected` (one byte changed).
  - `test_missing_header_rejected`.
  - `test_key_cached_by_kid` (lookup called once for two events).
  - `test_revoked_deletes_data`.
  - `test_historical_update_marks_ready`.
  - `test_unknown_item_ignored`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat(linked): verified Plaid webhook handler`.

### Task 7: Linked API routes

**Files:**
- Create: `backend/app/api/linked.py`, `backend/tests/linked/test_linked_api.py`
- Modify: `backend/app/main.py` (`app.include_router(linked_api.router, prefix="/api/v1")` after `:814`)

**Interfaces:** Router prefix `/linked`. Every route except the webhooks uses `require_auth` (`app/api/auth.py:306`). It returns 404 when `LINKED_ENABLED` is off.
- `GET /linked/brokers` → `[{slug, name, provider: "plaid"|"snaptrade"|None, status: "available"|"linked"|"waitlist"}]`
- `POST /linked/consent {provider, copy_version}` → 204. Writes a `LinkConsent` with `ip_hash = sha256(ip + SECRET_KEY)`.
- `POST /linked/link {broker_slug, connection_id?}` → `{provider, link_token? , portal_url?}`.
  - Requires a consent row for the provider (otherwise 428 `consent_required`).
  - New links: 409 `already_linked` if the user has a connection at the broker's institution, and 409 `slots_full` if `slots_left == 0`.
  - `connection_id` means update mode (no slot check).
- `POST /linked/plaid/exchange {public_token, institution_id, institution_name, broker_slug}` → `{connection_id}`.
  1. Duplicate check again by `(user, institution_id)` BEFORE exchanging. On a duplicate, return 409 and do not exchange.
  2. `reserve_slot` and the exchange run in one DB transaction. Persist the sealed `access_token` immediately.
  3. Sync holdings in a background task.
- `GET /linked/connections` → `[{id, provider, broker_slug, institution_name, status, last_synced_at, history_ready}]`
- `POST /linked/connections/{id}/sync` → `SyncResult`. Rate limit: 1 per 10 minutes per connection (Redis key `linked:sync:{id}`), else 429.
- `DELETE /linked/connections/{id}` → 204 (owner only, else 404).
- `GET /linked/holdings` → `{accounts:[...], holdings:[...], totals:{market_value, cash_value, by_type}}`. Aggregated across the user's connections; no credentials or provider IDs.
- `GET /linked/transactions?days=90` → list.
- `POST /linked/plaid/webhook`: no auth. Reads `await request.body()` raw, verifies, then runs `asyncio.to_thread(handle_plaid_event)`. Returns 200 `{ok:true}`, or 401 on a verify failure.

- [ ] **Step 1: Write failing tests** with `dependency_overrides` and a fake `PlaidProvider`.
  - `test_link_requires_consent` (428).
  - `test_duplicate_institution_409_and_exchange_not_called`.
  - `test_slots_full_409`.
  - `test_exchange_reserves_slot_and_stores_sealed_token` (the DB column is not equal to the raw token, and the API response has no token).
  - `test_other_user_cannot_delete` (404).
  - `test_holdings_response_has_no_credentials` (asserts the JSON has no `access`, `secret` or `item_id` keys).
  - `test_sync_rate_limited` (429).
  - `test_disabled_flag_404`.
  - `test_webhook_bad_signature_401`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. Call sync SDK functions via `run_in_threadpool`.
- [ ] **Step 4:** Run `pytest tests/linked tests/test_portfolios_api.py -v`. Expected: PASS, including the no-broker-import guard.
- [ ] **Step 5:** Commit `feat(linked): API for brokers, consent, link, exchange, holdings, disconnect`.

### Task 8: Copilot reads linked holdings (pull-based)

**Files:**
- Create: `backend/app/services/copilot/linked_tools.py`, `backend/tests/linked/test_copilot_linked.py`
- Modify:
  - `backend/app/services/copilot/engine.py:422` (add plugins next to `site_tools.site_plugins`);
  - `backend/app/services/copilot/tools.py:135` (add the tool to `PORTFOLIO_TOOLS`);
  - `backend/app/services/copilot/planner.py:152-154` (the portfolio regex also matches "my holdings|my portfolio|my account|what do I own").

**Interfaces:**
- `linked_plugins(user_id: int, db_factory) -> list[ToolPlugin]`, registering `get_my_linked_holdings` with no args.
  - Returns at most 50 holdings with a ticker: `{symbol, name, type, quantity, market_value, weight_pct, cost_basis}`, plus `totals`, `as_of` and `connected: bool`.
  - Adds a `LinkedHoldingsFact(Fact)` per holding to the FactRegistry (pattern: `AccountFact` at `site_tools.py:40`), so numbers stay grounded.
- `analyze_portfolio_risk` keeps its 10-ticker cap. The tool description tells the planner to pass the top 10 by weight.
- Output goes through the existing `postcheck.policy_filter` unchanged. No buy/sell instructions.

- [ ] **Step 1: Write failing tests.**
  - `test_tool_returns_only_current_users_holdings`.
  - `test_tool_payload_excludes_account_names_and_ids`.
  - `test_not_connected_returns_connected_false`.
  - `test_weights_sum_to_100`.
  - `test_planner_routes_my_holdings_to_portfolio_profile`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run `pytest tests/linked backend/tests -k copilot -v`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(copilot): read-only tool for the user's linked holdings`.

### Task 9: Frontend client and connect flow (desktop and mobile)

**Files:**
- Create:
  - `frontend/src/lib/linked.ts`, `frontend/src/lib/useLinked.ts`, `frontend/src/lib/linked.test.ts`;
  - `frontend/src/components/linked/BrokerPicker.tsx`, `ConsentStep.tsx`, `PlaidLinkButton.tsx`, `LinkedAccountsPanel.tsx`, `LinkedHoldingsTable.tsx`;
  - `frontend/src/app/linked/oauth/page.tsx`.
- Modify:
  - `frontend/package.json` (`react-plaid-link@5.0.0`);
  - `frontend/src/app/settings/page.tsx` (new `SettingsCard id="brokerage"` before notifications `:583`);
  - `frontend/src/lib/copilot-actions.ts:31` (add `'brokerage'` to `SETTINGS_SECTIONS`);
  - `frontend/src/components/portfolio/PortfolioDesktop.tsx` and `PortfolioMobile.tsx` (a "Linked accounts" section rendering `LinkedHoldingsTable`);
  - CSP in `frontend/next.config.js` (`script-src`/`frame-src https://cdn.plaid.com`).

**Interfaces:**
- `linkedApi = { brokers(), consent(provider, copyVersion), link(brokerSlug, connectionId?), exchange(body), connections(), sync(id), remove(id), holdings(), transactions(days) }`. It uses `apiUrl` with `credentials:'include'`, following `lib/portfolio.ts:101-113`.
- `linkedKeys` mirrors `portfolioKeys`.
- `CONSENT_COPY_VERSION = "2026-11-30"` and `consentCopy(provider)` return the exact Global Constraints text.
- Flow:
  1. BrokerPicker: a searchable list, with linked brokers marked and "Waitlist" disabled.
  2. ConsentStep: unchecked checkbox plus "Agree and Continue".
  3. Provider widget.
  4. On success, invalidate queries, then show the holdings.
  - BrokerPicker shows the 6 most-used brokers first (Robinhood, Fidelity, Schwab, Vanguard, E*TRADE, Webull), then "All brokers" with search (Hick and frequency).
  - Rows are at least 44px tall (Fitts).
- `PlaidLinkButton` is `'use client'` and uses `usePlaidLink`.
  - `onSuccess(public_token, md)`: if `public_token` is null, show an error. Otherwise POST exchange with `md.institution`.
  - `onExit`: refetch the token on `INVALID_LINK_TOKEN`.
- The OAuth page passes `receivedRedirectUri: window.location.href`.
- Status chips: `login_required` and `pending_disconnect` show a "Fix connection" button that calls `link(slug, connectionId)`.
- Mobile: the flow opens in the existing `BottomSheet` (`components/motion/BottomSheet.tsx`). Desktop uses a dialog (`components/ui/DialogSheet.tsx`). Both render the same step components.

- [ ] **Step 1: Write failing vitest tests.**
  - `consentCopy("plaid")` contains "read-only" and "cannot place trades".
  - `sortBrokers` puts the frequent six first and then alphabetical.
  - A waitlist broker is disabled.
  - `linkedApi.exchange` never sends fields named `access_token`.
  - A `LinkedHoldingsTable` render test: a null symbol shows `display_name`, and an option shows "AAPL 150C 2027-01-15".
- [ ] **Step 2:** Run `cd frontend && npx vitest run src/lib/linked.test.ts src/components/linked`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run `npx vitest run && npx tsc --noEmit`. Expected: PASS and clean.
- [ ] **Step 5:** Visual check in Brave at 1440 and 390 with Plaid Sandbox (`user_good`/`pass_good`, First Platypus Bank) using `PLAID_ENV=sandbox` locally: connect, holdings appear on Portfolio (desktop and mobile), disconnect removes them.
- [ ] **Step 6:** Commit `feat(linked): connect brokerage flow on settings and portfolio, desktop and mobile`.

### Task 10: SnapTrade adapter (built, disabled)

**Files:**
- Create:
  - `backend/app/services/linked/snaptrade_adapter.py`, `backend/app/services/linked/snaptrade_webhook.py`;
  - `backend/tests/linked/fixtures/snaptrade_positions.json`, `snaptrade_transactions.json`;
  - `backend/tests/linked/test_snaptrade.py`;
  - `frontend/src/components/linked/SnapTradePortal.tsx`.
- Modify:
  - `backend/app/api/linked.py` (add `POST /linked/snaptrade/complete {connection_id_from_portal, broker_slug}` and `POST /linked/snaptrade/webhook`);
  - `frontend/package.json` (`snaptrade-react@3.2.5`).

**Interfaces:**
- `SnapTradeProvider(LinkedProvider)`:
  - `create_link` registers the user on first use (`registerSnapTradeUser`, with `userSecret` sealed into a per-user `LinkedConnection` placeholder or a `snaptrade_users` column on the connection), then `loginSnapTradeUser(connectionType="read", broker=entry.snaptrade_slug, reconnect=update_for.provider_item_id if update)` → `{portal_url}`, which expires in 5 minutes.
  - `fetch_holdings` uses `/accounts/all` and `/accounts/{id}/positions/all`, splitting by `instrument.kind`.
  - `fetch_transactions` uses `/accounts/{id}/transactions` with limit 1000 and offset paging.
  - `remove` calls `DELETE /connection/{id}`. Account delete calls `deleteSnapTradeUser`.
- `verify_snaptrade_webhook(raw_body: bytes, signature: str | None, *, consumer_key: str, now: float) -> dict`: base64 HMAC-SHA256 over `json.dumps(json.loads(raw_body), sort_keys=True, separators=(",",":"))`, constant-time compare, and reject `eventTimestamp` older than 300 s.
- The frontend `SnapTradePortal` is loaded with `dynamic(() => import('snaptrade-react'), { ssr:false })`. It handles `SUCCESS`/`ERROR`/`CLOSE_MODAL`/`ABANDONED`, and on SUCCESS posts `/linked/snaptrade/complete`.
- Every SnapTrade route returns 404 unless `SNAPTRADE_ENABLED`. The catalog only routes to SnapTrade when it is enabled.

- [ ] **Step 1: Write failing tests.**
  - `test_positions_normalize_options_by_kind`.
  - `test_webhook_hmac_valid`, `test_webhook_hmac_tampered_rejected`, `test_webhook_stale_rejected`.
  - `test_routes_404_when_disabled`.
  - `test_user_secret_sealed`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run `pytest tests/linked -v` and the frontend vitest. Expected: PASS.
- [ ] **Step 5:** Commit `feat(linked): SnapTrade adapter behind SNAPTRADE_ENABLED (off)`.

### Task 11: Production wiring and launch checklist

**Files:**
- Modify:
  - `.github/workflows/deploy.yml:245` (env list) and the `write_env` block `:257-361`: add `LINKED_TOKEN_KEYS`, `PLAID_CLIENT_ID`, `PLAID_SECRET`, `PLAID_ENV`, `PLAID_WEBHOOK_URL`, `PLAID_REDIRECT_URI`, `SNAPTRADE_ENABLED`, `SNAPTRADE_CLIENT_ID`, `SNAPTRADE_CONSUMER_KEY`;
  - `frontend/src/app/privacy/` page: a "Linked brokerage accounts" section with providers, data collected, AI processing, retention, deletion and links to the Plaid and SnapTrade privacy pages;
  - `docs/` runbook `docs/linked-accounts.md`.

- [ ] **Step 1:** The owner (not the agent) does these:
  - creates the Plaid team on the Trial plan;
  - adds the redirect URI and webhook in the Plaid Dashboard;
  - checks the OAuth institutions page for Fidelity;
  - generates `LINKED_TOKEN_KEYS` with `python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"` and stores it in the GitHub Secrets and AWS Secrets Manager `quanttrade/backend`.
  The agent never handles the values.
- [ ] **Step 2:** Write the runbook, covering:
  - slot accounting ("10 lifetime, never freed");
  - how to raise `PLAID_ITEM_LIMIT` after upgrade;
  - key rotation (prepend the new key);
  - incident steps, including SnapTrade's 24-hour breach notice;
  - the two open questions to send in writing: Plaid and SnapTrade use of an LLM processor, and whether Fidelity is on the Trial.
- [ ] **Step 3:** Measure prod memory before deploy, via SSM `docker stats --no-stream` (from the memory note: a t3.small at a 1.92 GB budget). The sync job runs in the backend scheduler, with no new container.
- [ ] **Step 4:** Run the full suites: `cd backend && pytest -q` and `cd frontend && npx vitest run && npx tsc --noEmit`. Expected: all pass.
- [ ] **Step 5:** Commit `chore(linked): deploy env, privacy section, runbook`, then open a PR to `main`. The owner merges.

---

## Self-review notes

- **Spec coverage:** connect (T7, T9), read-only data (T4, T5), dual provider with routing (T3, T10), slot safety (T3, T7), Copilot research on holdings (T8), disconnect and deletion (T5, T6), desktop and mobile (T9), compliance copy and consent (Global Constraints, T7, T9, T11), no notifications (Decisions).
- **Review Focus mapping:** 1→T7 `test_duplicate_institution...`; 2→T3/T7 slot tests; 3→T4 normalizer tests and T9 table test; 4→T6 webhook tests; 5→T5 delete tests.
- **Open items the plan cannot decide:** the Plaid ids for brokers without a documented id (resolved in T3 via Sandbox institution search), Fidelity on Trial, and LLM-processing confirmation from Plaid and SnapTrade (T11).
