# Copilot v2: router, site assistant, semantic answer cache, nightly data verification

Date: 2026-11-29. Owner request: the Copilot must answer every financial question and every
question about the QuantTrade website (walkthroughs, account, subscription), perform safe
in-app actions ("turn on light mode"), route each message to the right model, reuse answers
only when it is sure they are equivalent and fresh, and every P&L / trade / ticker must be
verified after each US close.

Current state (research 2026-11-29, see PR description for file:line references):
- Engine: `backend/app/services/copilot/engine.py` (resolver -> canned gates -> context packs ->
  tool loop -> postcheck -> citations -> done). Non-finance messages get `OFF_TOPIC_REPLY`.
- Models: one answer chain (Bedrock Sonnet 5 -> Sonnet 4.6 -> Anthropic -> OpenAI) plus an
  optional deep model for pro/admin; a Haiku factory exists but the Copilot does not route to it.
- No answer cache, no UI-action event, no product knowledge, pgvector not used, no Copilot tests
  in CI, nothing verifies P&L or end-of-day bars.

## 1. Router (`services/copilot/router.py`)

Decides, per message, a **route** = (lane, model tier, tool profile, cache policy). Deterministic
first (regex + resolver output + conversation state), an LLM classifier only when ambiguous.

| Lane | Examples | Model tier | Tools | Cache policy |
|---|---|---|---|---|
| `canned` | greetings, empty, abuse | none | none | n/a |
| `site_help` | "how do I reset my password", "where is billing" | `fast` (Haiku) | `site_help` KB | shared, long TTL |
| `site_action` | "turn on light mode", "open my watchlist" | none (rule) or `fast` | `ui_action` | never |
| `account` | "what plan am I on", "when does my trial end" | `fast` | `account_status` (read-only) | per-user, 60s |
| `education` | "what is a covered call", "explain P/E" | `fast` | glossary/methodology | shared, long TTL |
| `market_lookup` | "AAPL price", "NVDA market cap" | `fast` | core tools | shared, TTL = data freshness |
| `analysis` | "is MSFT overvalued", "compare AMD vs NVDA" | `standard` (Sonnet) | full | shared when no personal data, TTL by data |
| `deep` | multi-step valuation, options strategy, portfolio risk | `deep` (pro/admin) else `standard` | full + planner | shared when no personal data |
| `portfolio` | "how is my portfolio doing" | `standard` | portfolio profile | per-user, never shared |

Live signals adjust the choice: provider circuit-breaker state and recent error rate (fall back
a tier), per-user tier and remaining budget (`ai_guard`), and a hard rule that any answer whose
numbers must be exact (prices, P&L, option greeks) is grounded by tools regardless of tier.
Every decision is logged (`copilot_route_events`: lane, tier, model, reason, latency, tokens,
cost, postcheck result, cache hit/miss, user feedback) so routing accuracy and cost per lane
are measurable. The router emits a new SSE `route` event (lane + model label) for transparency.

## 2. Site assistant

- **Knowledge base**: `backend/app/services/copilot/site_kb/` as versioned Markdown articles
  (front matter: id, title, intents/synonyms, route, steps, last_reviewed). Sources of truth:
  real routes and endpoints (password reset `/auth/forgot-password`, billing portal, settings,
  alerts, watchlist, portfolio import, theme, passkeys, plans from `frontend/src/lib/pricing.ts`).
  Retrieval: BM25 over the KB (small, in-process, no embeddings needed) + synonym table.
  Answers are step-by-step walkthroughs with deep links; never invent a feature.
- **UI actions** (new SSE event `action`): allowlist only.
  `set_theme{light|dark}` (executes immediately; reversible, toast offers Undo),
  `navigate{path}` (path must be in the site route allowlist; rendered as a button the user taps),
  `open_settings{section}`. Never: billing changes, deletions, trades, sending messages.
  Frontend executes via `chooseTheme()` (marks an explicit choice) and the router.
- **Account answers**: `account_status` tool returns plan, renewal/trial dates, AI quota used,
  from billing/ai_quota; read-only. Cancel/upgrade -> link to the billing portal, not executed.

## 3. Semantic answer cache (`services/copilot/answer_cache.py`)

Goal: same question asked differently reuses a stored answer only when it is provably the same
question over the same data. Freshness beats caching.

- **Store**: Postgres + pgvector (`CREATE EXTENSION vector`), table `copilot_answer_cache`
  (embedding vector(1536) HNSW, normalized_query, lane, entities jsonb {tickers, dates, numbers,
  option legs}, scope 'shared'|'user:<id>', data_versions jsonb (quote bucket, filing accession,
  bars date, kb version), model, prompt_version, answer, citations jsonb, as_of, expires_at,
  confidence, hits, last_hit_at). Embeddings via the existing guarded `EMBED_MODEL`
  (text-embedding-3-small) with its 30-day embedding cache.
- **Lookup** (only for cacheable lanes): ANN top-5 with cosine >= 0.92 (tunable per lane), then a
  deterministic **equivalence gate**: same lane; identical ticker set; identical dates/periods,
  numbers, option legs (strike, expiry, call/put); no negation flip; same scope; every
  data_version still current; not expired; prompt_version and model family current. Any doubt
  -> miss. Hits re-emit stored citations and as_of, plus a `cache` field in `done`.
- **Write**: only answers that passed postcheck with all numbers grounded; never personal data
  into shared scope; never `site_action`.
- **Invalidation**: data_versions bump (new quote bucket / filing / KB version), TTL per lane,
  prompt_version bump, explicit purge per ticker.
- **Measured**: an eval set of paraphrase pairs (must hit) and near-miss pairs (must miss:
  different ticker, quarter, strike, expiry, negation) with a precision target of 100% on
  near-misses before enabling; hit rate and tokens saved reported from `copilot_route_events`.
- **Materialized views**: `mv_copilot_daily_stats` (route/cache/cost by day) and portfolio
  verification summaries are refreshed after the close; used by the admin console.

## 4. GraphRAG decision

Not now. The question mix is single-entity finance, product help and account questions,
best served by structured tools + hybrid retrieval + the KB. A knowledge graph helps
multi-hop relationship questions (supplier/customer exposure); revisit if route logs show
those exceed ~5% of analysis traffic. Captured as a measurable trigger, not built speculatively.

## 5. Nightly verification (`services/eod_verify/`)

After every NYSE trading day (holiday- and early-close-aware via `market_calendar`), at
22:15 UTC (after `portfolio_daily_snapshots`):
1. **Bars**: ensure the session bar exists for every listed and every held ticker (scheduled
   ingest), cross-check close vs a second provider (tolerance 0.5%), flag missing sessions,
   split breaks, and stale/delisted tickers (`ticker_lifecycle`).
2. **Portfolios**: replay every ledger; compare realized P&L per sell, positions, cash and the
   day's snapshot (value, P&L, return) against the replay; flag unpriced holdings and holdings in
   retired tickers; never silently value at cost.
3. Results in `eod_verification_runs` / `eod_verification_issues`, a system-status probe
   (`data_integrity`), an admin page, and an alert when critical issues exist.
Also: skip the snapshot job on NYSE holidays; populate position mark-to-market fields.

## 6. Delivery

Separate PRs, each with tests and live verification:
A. Nightly verification (backend only).  B. Router + site assistant + UI actions.
C. Semantic cache module + eval set.  D. Integration of C into the engine behind a flag, CI job
for `backend/tests/copilot`, admin stats view.
