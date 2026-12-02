# QuantTrade AI codebase audit (static read of /home/user/QuantTrade-AI, 2026-12-02)

All citations are repository paths (line numbers where load-bearing). Nothing was run, installed or modified. No credential values were found in tracked files (regex scan for Stripe/AWS/OpenAI/GitHub/private-key patterns matched only `xxx` placeholders in `README_DEPLOY.md`, `deploy/docker-setup-ec2.sh:45-46` and `.env.development.template`).

## What is the overall architecture, and how big is each top-level folder?

### Takeaway
A Python/FastAPI monolith plus a Next.js 16 App Router frontend, deployed as Docker containers on a single EC2 host behind nginx and Cloudflare, with RDS Postgres (pgvector), ElastiCache Redis and AWS Secrets Manager. Several folders (`rag/`, `godot_ashmarket/`, `doc/`, much of `docs/`, Celery tasks, the AWS ML pipeline) are legacy, dark, or aspirational rather than part of the running product.

### Cited Findings
| Folder | Files | LOC (code+md+yaml) | What it is | Status |
|---|---|---|---|---|
| `backend/` | 902 | 189,665 | FastAPI app: `app/api` 65 routers (28,630 LOC), `app/services` ≈82,700 LOC recursive, `app/models` 41 files (3,868), `app/tasks` Celery (1,556), `ml/` 40 files (10,941), `scripts/` 56 files (6,392), `tests/` 183 files (41,862) | Live |
| `frontend/` | 790 | 156,981 | Next.js 16 / React 18 / TS; `src/app` 70 `page.tsx` routes + 18 `route.ts` BFF endpoints; `src/components` 348 files (68,426); `src/lib` 229 files (37,038) | Live |
| `docs/` | 105 | 36,716 | 64 md + diagrams/PDF/PNG; many stale "COMPLETE/SUCCESS" docs; `docs/superpowers/plans|specs` are Claude-Code implementation plans | Mixed |
| `rag/` | 21 | 4,674 | Standalone ChromaDB RAG + LSTM "prediction_server"; not imported by `backend/app` (grep: 0 imports) | Legacy |
| `workers/` | 10 | 2,989 (2,699 is a lockfile) | Two Cloudflare Workers: `live-visitors` (KV heartbeat) and `ml-inference` (KV cache in front of `/api/v1/predictions`) | Live / dark |
| `infra/` | 16 | 2,545 | CloudFormation: `rds-stack.yaml`, `monitoring-stack.yaml`, `ml-pipeline-stack.yaml`, `ml-runner-cf.yaml`, `bedrock-access.yaml`; 3 Lambdas with tests | ML parts dark |
| `doc/` | 12 | 2,364 | "Master blueprint" for an agent social network (floors, A2A, CrewAI) – a different product | Aspirational |
| `godot_ashmarket/` | 11 | 999 | Godot 4.3 project "Ashmarket — QLife" (`project.godot`); never referenced by the web build | Dead |
| `nginx/` | 2 | 489 | `nginx.conf`: TLS, microcache, rate zones, SSE/WS passthrough | Live |
| `deploy/` | 4 | 204 | EC2 runbook, env template, setup script | Live |
| `scripts/` | 5 | 317 | ML runner deploy, EC2 fixes, Cursor/Stripe MCP sync | Misc |
| root | – | 3,045 | `README.md` 1,298 lines; three compose files; `01_ARCHITECTURE.md`, `SEO-STRATEGY.md`, `GEO-ANALYSIS.md` | – |

- Backend framework: FastAPI + SQLAlchemy 2 + Pydantic v2 (`backend/requirements.txt`); gunicorn with one uvicorn worker by default (`backend/Dockerfile`, `ENV WEB_CONCURRENCY=1`, comment: two workers OOM on a 2 GB host).
- Production topology: compose services `nginx`, `frontend`, `backend` (4096M cap), `news-worker` (2048M), optional `scheduler` (profile) and optional `celery-worker` (profile, **off by default**) — `docker-compose.prod.yml`; Redis is ElastiCache (hostname hardcoded in compose), DB is RDS Postgres 17 + pgvector (`deploy/EC2_DEPLOYMENT_GUIDE.md`).
- Background jobs run inside the API process via APScheduler with a Redis leader lease (`backend/app/main.py:180-421`, `app/services/scheduler_guard.py`): universe sync, watchlist/price alerts, EOD ingest/verification, linked-account sync, Ideas Lab rescoring, community bots, public datasets, stock briefs, SEC statement refresh.
- Celery beat schedules Global Monitor ingestion (GDELT/USGS/OpenSky/NASA), Reddit sync, news auto-post, ML drift (`backend/app/tasks/celery_app.py:36-78`) — but the only container that runs Celery is behind `profiles: ["celery"]` (`docker-compose.prod.yml`, comment: crash-looped 2026-11-25, "Disabled by default").
- Frontend is Next.js (`frontend/package.json`: `next ^16.1.6`, `react ^18.2.0`); `README.md:929-948` tech-stack table is accurate on this point.

### Inferences
- The effective production architecture is: one API container (1 worker) + one news-worker + Next.js SSR, all on one VM. Horizontal scaling is not possible today because rate limiting (`app/middleware/rate_limit.py`, in-memory), passkey challenges (`app/api/auth.py:884`, module dict) and parts of ai_guard fall back to process memory.
- `01_ARCHITECTURE.md` and `doc/*` describe a pivot that was never built (Vercel/Railway/ECS, CrewAI, LangSmith, R2); they should not be read as documentation of this codebase.

### Gaps
- Could not verify what is actually running on the host (e.g., whether `COMPOSE_PROFILES=scheduler` is set); only defaults in `deploy.yml` (`SCHEDULER_MODE` default `embedded`) are visible.

## README feature walk: implemented, partial, mocked, or missing?

### Takeaway
Core research surfaces (markets, quotes, copilot, SEC filings, backtesting, screener, calendars, community CRUD, Stripe billing, auth) are genuinely implemented and wired. The README overstates the AI/ML layer (LangGraph "6 agents", HyDE, 500K-filing Qdrant corpus, nightly LSTM training, FinBERT on every post) and the security layer (RS256/KMS, refresh rotation, CodeQL), and the Global Monitor has been retired to dashboard cards whose Celery ingestion does not run by default.

### Cited Findings
| README feature | Verdict | Evidence |
|---|---|---|
| Markets & Data (indices, movers, universe, snapshot modal) | **Implemented** | `app/api/market.py` (882), `quotes.py`, `app/services/quote_cache.py` fallback chain Yahoo direct → yfinance → Finnhub → TradingView (`quote_cache.py:1-27`), canonical quote contract v3 (`app/services/canonical_quote.py:1-50`), universe seed `scripts/seed_global_universe.py` (1,000 LOC). "No fake data" is true for quotes; **but** the nav "Live" visitor pill renders a simulated 95–180 count when GA data is absent (`frontend/src/components/ui/live-visitor.tsx:79-94`). |
| Research Copilot (tool calling, quotes/news/SEC/watchlist) | **Implemented** | SSE pipeline `app/services/copilot/engine.py:1-25` (resolver → router lanes → context packs → Claude tool-use loop → numeric-grounding postcheck); 38 tools / profiles (`copilot/tools.py`); requires sign-in **and verified email** (`app/api/ai_quota.py:65-73`); 24 test files in `tests/copilot/`. |
| Agentic RAG: LangGraph supervisor, 6 agents, HyDE, Cohere rerank, 500K+ filings in Qdrant, Titan v2 | **Overstated / partial** | `langgraph` appears nowhere in `backend/app` or any `requirements*.txt` (grep 0). `app/services/agentic/` contains only `bedrock_client.py`. `copilot/retrieval.py:20`: "No HyDE / multi-query". Filing retrieval is in-memory BM25 over live EDGAR with optional Qdrant hybrid RRF fusion (`copilot/filings_rag/index.py:1-17`); `copilot/vector_health.py:1-16` records the Qdrant Cloud cluster failing every call in prod 2026-11 with BM25 fallback. Rerank defaults **off** and pro/admin-only (`.github/workflows/deploy.yml`: `COPILOT_RERANK` default `off`). No corpus-size evidence found. |
| Strategy & Risk: backtesting, VaR/beta, watchlist | **Implemented (backtest), partial (risk)** | Event-driven engine with next-bar fills, slippage, stops, Monte Carlo, walk-forward (`app/services/backtesting/engine.py:1-22`, `limits.py`), 7 test files; risk math real (`app/services/quant/risk.py`); **but** `GET /risk/portfolio` returns a hardcoded placeholder "coming in Phase 3" (`app/api/risk.py:34-46`). |
| Global Monitor: 12-layer intelligence, 3D globe, AI threat classification | **Retired / mostly dark** | Commit `9600f9b` "retire Global Monitor"; `/monitor` redirects to `/#market-intelligence` (`frontend/next.config.js` redirects); `frontend/src/app/monitor` no longer exists; under-construction banner (#184). Routers still mounted (`app/api/global_monitor.py` 547, `monitor_extended.py` 2,745 LOC). Event ingestion + Groq threat classification live in Celery tasks (`app/tasks/global_monitor_tasks.py`, `app/services/threat_classification.py:1-4`) → not running by default. No `globe.gl`; Three.js is used only by the game (`frontend/src/components/game/world/*`). Dashboard "intelligence cards" are live Guardian/GDELT/FRED/Yahoo/Polymarket fetches with SWR cache (`monitor_extended.py:1-40`). |
| Community (8 communities, posts, comments, Wilson sort, AI moderation, FinBERT, search, WS, bans, ingestion) | **Implemented, with two inaccuracies** | Models `app/models/community.py` (426); routers posts/comments/community/bookmarks/reactions/bans/moderation/search/messages/ws all mounted (`main.py:816-847`); 3-stage moderation with Claude Haiku, fire-and-forget (`app/services/moderation_service.py:1-10`, `app/api/posts.py:315-374`). **FinBERT does not score posts in the API**: `app/services/sentiment_service.py:4-6` says models are disabled in the API process so posts get a keyword rule; ONNX FinBERT runs only in the news-worker. Reddit ingestion/auto-post are Celery tasks (off) and query `User.role` (`app/tasks/community_sync.py:27,64,103`) though `User` has no `role` column (`app/models/user.py`) → would raise if ever run. Community bots (rule-based, no LLM) do run via APScheduler (`app/services/community_bots/base.py:1-11`, `main.py:381-389`). |
| MLOps: nightly LSTM training on 804 stocks, AWS Batch, registry, drift, 14-endpoint operator API | **Built but not producing anything** | Code exists (`backend/ml/` 40 files; `infra/ml-pipeline-stack.yaml`; `app/api/ml_runs.py` 1,287; 8 ML workflows). Nightly cron is commented out: "the LSTM has never passed the 10-condition walk-forward promotion gate and shows no edge over the ARIMA(0,1,0) random walk" (`.github/workflows/ml-train-nightly.yml:4-14`). `app/services/ml_promotion_status.json` verdict `NOT_READY` (IC 0.029 vs 0.03 threshold). `/api/v1/predictions` returns `not_ready` (`tests/test_predictions_not_ready.py`). File-backed registries are wiped each deploy so `/mlops` is empty in prod (`app/services/mlops_status.py:1-11`). What *is* live: statistical forecasting ARIMA/ETS/Theta + GARCH bands (`app/api/forecast.py` 953 LOC, `main.py:900-902`). |
| Auth: WebAuthn passkeys, "RS256 JWT, refresh rotation", OTP, Google OAuth, Turnstile | **Implemented, but RS256/refresh claims false** | Passkeys via `webauthn` lib (`app/api/auth.py:876-897`), OTP (`auth.py:442-517`), Google id_token verification (`auth.py:701-834`; insecure legacy endpoint removed), Turnstile (`auth.py:520-540`). JWT is **HS256** with a shared `SECRET_KEY` (`app/auth/jwt.py:16`, `app/api/auth.py:68`). No refresh-token endpoint; revocation uses a session-version claim `sv` (`app/auth/dependencies.py:45-52`). |
| Brokerage / Plaid linking | **Implemented, dark-launched** | `app/api/linked.py` (1,051), `app/services/linked/*` (Plaid + SnapTrade adapters, Fernet-encrypted tokens `linked/crypto.py`), 17 test files (5,454 LOC). Gated: `LINKED_ENABLED` default `0` (`deploy.yml`), production access admins-only/allowlist (`linked/access.py:50-66`), 10 global Plaid items / 2 per user. Read-only; no order routing (`main.py:852-858`). |
| Nightly AI brief | **Implemented; only just switched on** | `app/services/stock_briefs.py` (1,451): Anthropic Message Batches, cited bullets, postcheck. Default off in code (`stock_briefs.py:4-6`); `deploy.yml` comment: "nothing wrote them, so the feature never ran" — now `STOCK_BRIEFS_ENABLED=1` with a **$0.50/night** budget. |
| Billing / Stripe | **Implemented** | See monetization section. |

### Inferences
- About 60% of README bullets are true as written; the rest describe either a prior design (LangGraph/HyDE), a paused experiment (LSTM), or a retired surface (Global Monitor). The owner has started correcting public claims (#221 "correct public tech stack and drop stale claims"; `/pricing` rebuilt to "state only what the code enforces", #193), but `README.md` and `SECURITY.md` lag.
- The product as built today is: a free AI stock-research dashboard (quotes, SEC-grounded copilot, statistical forecasts, screener, calendars, backtester, community) with a thin Pro tier, plus a financial-literacy game ("CoinRealm"/QuantTrade Life, `frontend/src/app/game/*` ≈6,700 LOC, ElevenLabs voices, fal.ai images).

### Gaps
- Whether a Qdrant index with any filings currently exists in prod cannot be determined from code (health probe only).

## Is there monetization in the code? Tiers, prices, gating, trials?

### Takeaway
Yes: Stripe subscriptions with a single paid tier ("QuantTrade Pro", $29.99/month or $299/year with a 10-day trial on yearly) whose only enforced benefits are higher AI quotas, email alerts, the "deep" model lane and filing rerank; every tool is otherwise free.

### Cited Findings
- Prices and limits are defined once in `frontend/src/lib/pricing.ts:13-24` (`PRO_MONTHLY = 29.99`, `PRO_YEARLY_TOTAL = 299`, `PRO_YEARLY_TRIAL_DAYS = 10`; free 20 AI req/day, 5/min, 5 images, 3k TTS chars; pro 200/day, 15/min, 50 images, 30k chars; shared: 10 watchlists × 100, 50 alerts, 10 portfolios, 2,000 MC runs) and mirrored in `backend/app/services/copilot/site_kb/plan_facts.py:13-21`; parity enforced by `tests/test_pricing_parity.py`.
- Enforcement lives in `app/services/ai_guard.py:134-152` (`_TIER_DEFAULTS` free/pro/admin) and `app/api/ai_quota.py:43-58` (`resolve_tier`: admin > admin override > Stripe entitlement > free).
- Stripe: Checkout (`app/api/billing.py:352-418`), Customer Portal (`:526-629`), cancel (`:631-702`), signature-verified webhook (`:704-754`), idempotent `billing_events` (`app/services/billing_service.py:118-139`); entitlement includes `trialing` and `past_due` (`billing_service.py:142-156`). Payment Links + promo code `QUANTTRADE` are baked into the frontend image at build (`deploy.yml` build-args). Welcome promo email worth "$15" (`app/services/welcome_promo_email_service.py`, `PricingClient.tsx:36`).
- Pro-only code paths: email alerts (`billing_service.py:166-172`), copilot `deep` tier (`copilot/router.py:27`), rerank tiers (`COPILOT_RERANK_TIERS` default `pro,admin`).
- Also present but product-irrelevant: Stripe Connect "live-ready sample" (`app/api/connect.py:1-10`, `ConnectedAccount` model) — no UI uses it.
- Analytics for revenue: admin console `/admin/revenue` page exists (`frontend/src/app/admin/revenue`).

### Inferences
- Pro's value proposition is almost entirely "10× AI quota". With a free user's worst-case AI cost capped at ~$1.60/day and typical ~$0.35–0.55/day (`ai_guard.py:68-78` docstring), margins depend on free users not maxing quotas; the global $5/day breaker (`ai_guard.py:171`) would pause AI for *all* users well before revenue scales.
- No usage-based billing, no team/enterprise tier, no paywalled data features, no free-trial on monthly.

### Gaps
- Live Stripe prices/trial settings are configured in the Stripe dashboard (payment links), not in code; cannot confirm they match `pricing.ts`.

## Data layer: providers, free vs paid, caching, rate limiting, cost structure; LLM providers and cost bounds

### Takeaway
The data layer is a free-tier/unofficial-source mosaic (Yahoo scraping, Finnhub free, FMP 250/day, Alpaca, Public.com, TradingView scanner, Finviz scraping, SEC EDGAR, FRED) held together by multi-layer caching, breakers and a passive provider meter; there is no licensed market-data contract. LLM spend is tightly bounded by `ai_guard` (default $5/day global) with a Bedrock-first provider layer that, per the repo's own audit, cannot serve from this AWS account yet.

### Cited Findings
- Provider inventory (files referencing, `backend/app`): yfinance 49, finnhub 38, fred 37, alpaca 29, bedrock 24, anthropic 22, fmp 17, qdrant 15, openai 14, finviz 13, public.com 10, openrouter 9, alpha_vantage 9, robinhood 7, twelvedata 5, groq 5, cohere 5; polygon 0.
- Quote chain and TTLs: Postgres `quote_snapshots` cache, 60 s market hours / 300 s extended / 600 s closed (`app/services/quote_cache.py:1-27,120-124`).
- Guards: FMP free key 250/day, budget 240 with Redis-shared breaker and negative cache (`app/services/fmp_guard.py:1-37`); yfinance concurrency 4, 20 s timeout, breaker after 5 failures (`app/services/yf_guard.py:23-26`); Finnhub "60 calls/minute with caching" (`app/services/finnhub_fetcher.py:5`); passive per-host meter publishing to Redis (`app/services/provider_meter.py:1-20`).
- HTTP caching layers: Redis GET-response cache with market-hours TTLs (`app/middleware/redis_cache.py:23-40`), `Cache-Control`/SWR headers (`main.py:674-721`), nginx microcache 120 s with `proxy_cache_lock` and cookie bypass (`nginx/nginx.conf:193-220`).
- Unofficial/ToS-sensitive sources: Yahoo direct endpoints and yfinance (`quote_cache.py:5-7`), TradingView scanner (`provider_meter.py` host list), Finviz HTML (`requirements.txt` lxml comment), Robinhood via username/password/MFA env vars (`docker-compose.prod.yml` ROBINHOOD_*).
- Frontend `FMP_API_KEY` is deliberately blanked so Next routes cannot burn the backend's quota (`docker-compose.prod.yml` frontend env comment).
- LLM layer: `app/services/llm/service.py:1-30` (Bedrock tiers → global profile → smaller tier → direct Anthropic → unavailable), per-model circuit breaker (`llm/breaker.py`), per-feature USD budgets (`llm/budget.py`). Bedrock is **off** unless `LLM_BEDROCK_ENABLED=1`; `docs/llm-provider.md:9-28` (verified 2026-12-01) says the account has zero Bedrock token quota, 5.x models lack agreements, and the EC2 role has no `bedrock:*` → direct Anthropic serves today.
- Cost bounds: global `LLM_DAILY_BUDGET_USD` 5.0, hourly 1.5, system jobs 1.0, evals 0 (`ai_guard.py:169-178`); per-user/IP caps; fail-closed to 0.5× limits if Redis is down (`ai_guard.py:28-31`); every call persisted to `ai_usage_events`. Image (fal.ai) and TTS (ElevenLabs) go through the same guard (`app/api/ai_image.py`, `app/api/voice.py`). Groq used for threat classification (dark).
- Other provider spend references: Global Monitor template estimates $0 free / $50–100 prod / $200–500 enterprise per month (`backend/.env.global-monitor.template`, "Estimated Monthly Costs").

### Inferences
- Likely monthly cost at today's scale (estimate, not from code): one t3.xlarge (per #217) + db.t4g.micro + cache.t4g.micro ≈ low hundreds USD; LLM ≤ $150/month at default breakers; data APIs $0 (all free tiers). Scaling to thousands of DAU would first break on Yahoo/Finnhub/FMP quotas and on the $5/day AI breaker, not on compute.
- The provider sprawl (≥15 sources, 3 scrapers) is the largest operational-fragility surface; the repo's own incident notes (`canonical_quote.py:3-10` AMD price mismatch; `quote_cache.py` TradingView null handling) show it.

### Gaps
- No pricing figures for infra are in the repo; the above are inferences. Actual Anthropic/Finnhub/Qdrant plan levels are unknown.

## Quality and maturity: tests, CI/CD, error handling, logging, migrations, typing, linting, docs

### Takeaway
Test volume is high (≈2,500 backend test functions, ≈1,000 frontend unit tests) but **no CI workflow runs them**; schema changes are done with `create_all` plus ad-hoc scripts executed during deploy; observability is home-grown (no Sentry/OTel); documentation is voluminous and partly stale.

### Cited Findings
- Tests: 183 backend test files, 2,512 `def test_` (README claims 213 — undercount); 86 frontend `*.test.ts(x)` files, 1,001 `it/test(` cases; **18** Playwright tests in 4 specs (`frontend/e2e/*.spec.ts`) vs README's "32 tests".
- CI: `.github/workflows/` has 10 workflows; `ml-tests.yml` runs only `backend/tests/ml` and `rag/tests`; `docker-build-check.yml` builds the backend image on PR with an import smoke test; `deploy.yml` has **no pytest/vitest/tsc/lint step** before deploying. No `codeql.yml` exists despite `CONTRIBUTING.md` and `SECURITY.md` ("CodeQL scanning on every push"). `dependabot.yml` is thorough (7 ecosystems, grouped).
- Deploy: push-to-main → GHCR build → SSH → write `.env` from ~100 GitHub secrets → `compose up --wait` → nginx reload → 10 idempotent column/table scripts (`deploy.yml:617-663`). Concurrency group prevents overlapping deploys. Rollback = retag `:latest` manually (`README_DEPLOY.md`).
- Migrations: `alembic==1.12.1` in requirements but no `alembic/` directory; `Base.metadata.create_all` at startup (`main.py:149`) plus `scripts/add_*_column.py` / `create_*_tables.py` (20+ files in `backend/scripts/`).
- Typing/lint: `backend/pyrightconfig.json` basic mode, `pythonVersion: 3.14`, `pythonPlatform: Darwin` (Docker uses 3.11 — `backend/Dockerfile`); no ruff/flake8/mypy config; `frontend/tsconfig.json` `strict: true`; no ESLint config file in `frontend/` (only `next lint` script).
- Error handling: 943 `except Exception` in `backend/app` (72 immediately `pass`/`continue`); global handlers hide tracebacks and SQL (`main.py:647-670`); 257 `print(` lines vs 202 `logging.getLogger` sites; `hide_parameters=True` on the engine (`app/db/database.py`).
- Observability: zero hits for sentry/prometheus/structlog; one OpenTelemetry mention (doc only); CloudWatch dashboard/alarms stack (`infra/monitoring-stack.yaml`); in-house status collector + provider meter + admin console metrics (`app/services/system_status.py`, `system_probes.py`, `admin_metrics.py`); `PYTHONFAULTHANDLER=1` after worker segfaults (#215).
- Reliability engineering present: readiness gate `/health/ready` with bounded warm-up (`main.py:998-1005`), exactly-once scheduler leases, statement timeout, pool fail-fast, SSRF-safe fetcher (`app/services/net_safety.py`), extensive incident-derived docstrings.
- Docs: `docs/` 64 md files incl. stale Global Monitor/installation docs; `docs/FEATURE_GAPS.md` (2026-11-26) is an honest self-assessment; `docs/llm-provider.md` is a verified AWS audit; `README.md` and `01_ARCHITECTURE.md` conflict with code.

### Inferences
- The test suite is a real asset but is currently only a local discipline; a broken test can reach production. Given one worker and `create_all`, a failed column script is swallowed (`|| echo ⚠️`) and surfaces as runtime 503s.
- Hygiene items: `backend/dump.rdb` (empty Redis dump) and `backend/nohup.out` (local uvicorn log with a macOS path) are committed; `backend/netlify.toml`, `frontend/netlify.toml`, `frontend/vercel.json` are unused deploy targets.

### Gaps
- Could not run coverage; "coverage" here is file/function counts only.

## Security posture

### Takeaway
Solid application-level hygiene for a solo project (httpOnly cookies, bcrypt, Turnstile, verified Google tokens, admin 404-cloaking with audit log, SSRF guard, secrets in GitHub/Secrets Manager, Stripe signature checks, encrypted Plaid tokens), but the documented crypto story is inflated (HS256, not RS256/KMS), several controls are process-local, and some config paths (Robinhood credentials, `NEXT_PUBLIC_OPENROUTER_API_KEY`) are risky leftovers.

### Cited Findings
- JWT: HS256 with `SECRET_KEY` (`app/auth/jwt.py:16`, `app/api/auth.py:68`); if unset, an ephemeral random key is generated with a warning (`app/config.py:261-267`) — safe against forgery but silently invalidates sessions per restart. `SECURITY.md` claims "ECDSA P-256 JWT (AWS KMS)"; README claims RS256 + refresh rotation — neither is in code.
- Cookies: `httponly=True, secure=True, samesite=lax`, 7-day max-age (`app/auth/jwt.py:53-67`); frontend uses `credentials: 'include'`, no localStorage token (`frontend/src/lib/api.ts:5,457-470`).
- Admin: `ADMIN_EMAILS` + verified email; non-admins get 404; every action audited (`app/api/admin.py:1-16,39-46`). Internal ML callbacks require `X-ML-Callback-Secret` from env/Secrets Manager (`app/api/ml_runs.py:37-47`); nginx restricts `/api/v1/internal/ml/` (`nginx.conf:134`).
- Rate limiting: in-memory per-user/IP middleware trusting `CF-Connecting-IP` only from Cloudflare/proxy CIDRs (`app/middleware/rate_limit.py:1-80`); nginx zones 30 r/s API, 60 r/s general (`nginx.conf:99-102`).
- CORS: origins from `ALLOWED_ORIGINS` with `allow_credentials=True`, methods/headers `*` (`main.py:745-756`).
- Input validation: Pydantic models throughout; upload type/size checks 5 MB (`app/api/uploads.py:19,59-66`); `DB_STATEMENT_TIMEOUT_MS` 60 s.
- Secrets: deploy writes `.env` from GitHub Secrets; `DATABASE_URL` only from Secrets Manager (`deploy.yml` comments); `.gitignore` covers env/keys. Templates contain placeholders only.
- Concerns: (1) `DEBUG: bool = True` default with `echo=settings.DEBUG` SQL logging (`app/config.py:241`, `app/db/database.py`) — compose overrides to false; (2) passkey challenges in a module dict (`auth.py:884`) and in-memory rate limiter → only correct with one worker; (3) Robinhood username/password/MFA env plumbing (`docker-compose.prod.yml`, `app/services/robinhood_client.py`); (4) `NEXT_PUBLIC_OPENROUTER_API_KEY` is written to `.env` and passed to the frontend container (`deploy.yml`, compose) — unused in `frontend/src` (grep 0) but a public-prefixed secret would ship to browsers if ever used; (5) cloud identifiers in repo: Cloudflare account/KV/zone IDs (`workers/*/wrangler.toml`, compose), AWS account id and EC2 Elastic IPs (`deploy/EC2_DEPLOYMENT_GUIDE.md`, `README_DEPLOY.md`), ElastiCache hostname — low severity; (6) a past cache-leak bug: nginx microcache served a logged-in user's `/mlops` response to anonymous callers until cookie bypass was added (`app/api/mlops.py:16-25`); (7) `tests/test_security_audit.py` exists but is not run in CI.

### Inferences
- The threat model is reasonable for current scale; the main gap is drift between claimed and actual controls and the lack of automated security testing (no CodeQL, no dependency audit step, no `pytest` in CI).

### Gaps
- Cannot assess the live AWS IAM/Secrets Manager configuration beyond what `docs/llm-provider.md` reports.

## Frontend: routes, UX surface, mobile, design system, performance, onboarding, analytics

### Takeaway
A large, polished Next.js 16 surface (70 pages) with a dedicated mobile shell and motion system, GA4-only analytics, no product analytics (PostHog/Mixpanel absent), heavy visual dependencies (Three.js, Remotion, framer-motion, recharts, lightweight-charts), and no first-run onboarding outside the game.

### Cited Findings
- Pages (`frontend/src/app/**/page.tsx`): `/` dashboard, `/markets(/movers)`, `/research`, `/stocks/[symbol]` (ISR + JSON-LD, #169), `/copilot`, `/screener`, `/backtest(/classic)`, `/compare`, `/earnings`, `/dividends`, `/outlook`, `/ideas-lab`, `/portfolio`, `/watchlist`, `/alerts`, `/notifications`, `/community/*` (14 routes incl. messages, moderation, bots), `/game/*` (8 routes), `/mlops`, `/pricing`, `/billing/{success,cancel}`, `/settings(/profile,/notifications)`, `/connect`, `/linked/oauth`, `/admin/*` (10 routes), `/auth(/forgot-password)`, `/status`, `/methodology`, `/glossary(/[term])`, `/help`, `/about`, `/legal`, `/privacy`, `/terms`.
- BFF routes (`route.ts`, 18): quotes (chart/earnings/indices/movers/ticker), finnhub proxy, search, exchange heatmap/universe, copilot stream relay, fal, og, logo, newsletter, stats, currencies, `/llms-full.txt`.
- Mobile: `MobileLayout`, `BottomNav`, `MobileAppBar`, per-section `Mobile*` views (14 files, 4,260 LOC, `frontend/src/components/layout/`); safe-area viewport, dark default on phones (`frontend/src/app/layout.tsx:36-47,118-120`); recent PRs #175/#176/#180/#207 focus on mobile motion and a11y.
- Design system: Tailwind + Radix primitives + CVA (`package.json`), `components/ui` 40 files; `styled-components` also present (dual styling stacks); custom motion lib `components/motion` + Remotion brand intro gated to first visit (`components/BrandIntroGate.tsx`, loaded via `next/dynamic`).
- Performance: Three.js/R3F only on `/game/world`; 12 `next/dynamic` imports; GA4 `lazyOnload`; self-hosted fonts; AVIF/WebP image config; CSP/HSTS headers (`next.config.js`). `GEO-ANALYSIS.md` (2026-04-10) notes most pages are `'use client'` and invisible to crawlers; `/stocks/[symbol]`, `/methodology`, `/glossary`, `llms.txt` were added since (#169, #171).
- Onboarding: `/auth` register requires OTP (when email provider configured) + Turnstile; `User` collects DOB/gender for the game (`app/models/user.py:24-26`); AI needs verified email; only the game has an onboarding route (`/game/onboarding`). No product tour or empty-state onboarding found.
- Analytics: GA4 via `NEXT_PUBLIC_GA_MEASUREMENT_ID` (`layout.tsx:106-116`); GTM id baked but "carried no tags"; `VisitorHeartbeat` to a Cloudflare Worker; admin Traffic page reads GA4 Data API/Search Console (`app/config.py` GA4/GSC settings). No PostHog/Mixpanel/Amplitude/Sentry (grep 0).

### Inferences
- There is no instrumentation to answer growth questions (activation, feature adoption, copilot usage funnels) beyond GA4 pageviews and `ai_usage_events`.
- Bundle risk is concentrated in `/game/world` and the Remotion intro; the dual styled-components/Tailwind stack and `unicornstudio-react` add weight without clear need.

### Gaps
- No bundle analysis artifacts in repo; sizes are inferred from dependencies.

## What does git history say about velocity, focus, and team size?

### Takeaway
A solo project with a rewritten history: 50 commits by one author between 2026-11-28 and 2026-12-02, starting from a 1,587-file / 375,011-line import, followed by 49 merged PRs numbered #169–#221 in five days — extremely high, AI-assisted velocity concentrated on copilot/LLM plumbing, data correctness, brokerage linking and mobile UX.

### Cited Findings
- `git shortlog -sne`: 50 commits, 1 author (Yash Joshi). First commit 2026-11-28 is a bulk import (1,587 files, +375,011). Branches: `main` only (plus this session's branch); no tags.
- PR numbers in subjects run #169→#221; `SEO-STRATEGY.md`/`GEO-ANALYSIS.md` dated 2026-04-10 and `docs/superpowers/plans/2026-04-26…2026-05-10` imply ≥8 months of prior work squashed into the import.
- Post-import churn by area: `backend/app/services` +15,949/−1,340; `frontend/src/components` +10,365/−5,475; `frontend/src/lib` +7,166; `backend/tests/linked` +5,595; `backend/app/api` +2,764; `backend/tests/copilot` +2,472; `backend/ml` PIT features ~+1,500.
- Most-touched files: `frontend/src/app/globals.css` (11), `backend/app/main.py` (9), `app/services/system_probes.py` (8), `.github/workflows/deploy.yml` (8), `docker-compose.prod.yml` (6), `app/api/admin.py` (6).
- Themes of the last 50 commits: LLM provider layer/Bedrock (#211, #220), quote freshness (#218, #216), nightly briefs/SEC freshness (#214), Plaid linking + admin (#208, #213), memory limits/OOM/segfault ops (#198, #209, #215, #217), mobile/motion/theme UX (#175–#207), SEO (#169–#172), ML PIT gate (#179), pricing honesty (#193), retire Global Monitor (#187).
- AI-assisted development evidence: `.claude/` skills, `.cursor/rules`, `docs/superpowers/plans`, `.github/copilot-instructions.md` (claude-mem), commit attribution to Claude sessions.

### Inferences
- Velocity is far above a typical solo cadence (≈10 PRs/day) and is sustainable only with AI agents; review is effectively self-review, which explains the doc/claim drift and the number of ops-incident fixes landing in production first.
- Recent focus is correctness and operability of the core research product, not the aspirational ML/Global Monitor layers — consistent with a pivot toward "honest AI stock research".

### Gaps
- Pre-import history (issues, earlier PRs, prior authors if any) is unavailable locally.

## Largest technical debt/risk and the 10 highest-leverage improvements

### Takeaway
The single largest risk is breadth-without-guardrails: ~350K lines spanning a research terminal, community, game, geopolitics, MLOps and brokerage, operated by one person on one VM with one API worker, with no automated test gate or migration tool, and public documentation that promises more than the code does.

### Cited Findings (supporting the ranking)
- No test/lint step before deploy (`.github/workflows/deploy.yml`); `create_all` + ad-hoc scripts (`main.py:134-177`, `deploy.yml:617-663`); single worker (`backend/Dockerfile` `WEB_CONCURRENCY=1`); in-memory limiter/passkey state (`rate_limit.py`, `auth.py:884`).
- Dark subsystems still compiled into the image: Celery tasks (`app/tasks/*`, off by default), Global Monitor routers (3,292 LOC), LSTM/AWS Batch stack, Stripe Connect, Robinhood client, `rag/`, `godot_ashmarket/`, legacy `enhanced_endpoints.py` (1,467 LOC) alongside newer routers.
- Claim drift: README vs code on LangGraph, 500K corpus, RS256/KMS, refresh tokens, CodeQL, FinBERT on posts, 32 e2e tests, nightly training.
- Free-tier/scraper dependence: `quote_cache.py`, `fmp_guard.py`, `yf_guard.py`, TradingView/Finviz/Robinhood paths.
- AI spend ceiling `$5/day` (`ai_guard.py:171`) vs a growth plan.

### Inferences — recommended improvements (ordered by leverage)
1. **CI gate**: run `pytest` (fast subset), `vitest`, `tsc --noEmit`, `next lint`/ruff on every PR and as a `needs:` for `deploy`; add the missing CodeQL workflow or drop the claim.
2. **Adopt Alembic** (already a dependency) and retire `create_all` + the 10 deploy-time scripts; make a failed migration fail the deploy.
3. **Prune or archive dead code**: `rag/`, `godot_ashmarket/`, Celery-only Global Monitor ingestion and `monitor_extended.py` surfaces not used by the dashboard, Stripe Connect, Robinhood client, `enhanced_endpoints.py` duplicates, netlify/vercel configs, `01_ARCHITECTURE.md`/`doc/`. Smaller image, fewer imports, faster boot, smaller attack surface.
4. **Truth-sync public docs**: rewrite `README.md` features/tech/security to match code (as `/about` and `/pricing` already were); fix `SECURITY.md`.
5. **Make the API horizontally safe**: move rate-limit counters, passkey challenges and ai_guard fallbacks fully to Redis; then raise `WEB_CONCURRENCY` or split `scheduler` (`SCHEDULER_MODE=separate` already exists) so background jobs cannot stall requests.
6. **Observability**: add an error tracker (Sentry or equivalent) and structured JSON logging; replace `print(`; wire the existing status collector into alerts.
7. **Licensed primary data source** for US quotes/bars (replace Yahoo/TradingView/Finviz scraping on the hot path); keep `canonical_quote` as the contract. This is the biggest growth blocker after AI budget.
8. **Auth hardening to match claims**: asymmetric JWT (ES256/RS256) or document HS256; add refresh tokens; remove `NEXT_PUBLIC_OPENROUTER_API_KEY` and Robinhood credential plumbing.
9. **Monetization depth + product analytics**: add PostHog (or similar) events for activation/retention; make Pro meaningful beyond quotas (brokerage linking, nightly briefs, deep lane, alerts) and raise/segment the global AI budget as revenue allows.
10. **Decide ML scope**: either ship the statistical forecast as the product and delete the LSTM/AWS Batch/Lambda/Worker stack, or fund the PIT research to a passing gate; today it costs maintenance and credibility while serving `not_ready`.

### Gaps
- Prioritization assumes the growth goal is paying research users; if the game or community is the strategic bet, items 3 and 9 change.

## Dead or unexplained components

### Takeaway
Several top-level artifacts are leftovers from earlier directions and are safe to archive.

### Cited Findings
- `godot_ashmarket/`: Godot 4.3 project "Ashmarket — QLife" (`godot_ashmarket/project.godot`), GDScript autoloads/UI/world (999 LOC); the web game instead uses React Three Fiber (`frontend/src/components/game/world/AshmarketScene.tsx`); nothing imports or exports Godot assets.
- `GEO-ANALYSIS.md`: a "Generative Engine Optimization" audit of quanttrade.us dated 2026-04-10 (score 52/100; CSR-gated content, no citable blocks, llms.txt fixes).
- `SEO-STRATEGY.md`: SaaS SEO plan dated 2026-04-10 (competitor DA table, keyword clusters); partially executed by #169–#172.
- `rag/`: standalone FastAPI RAG service with ChromaDB and an LSTM `prediction_server.py`, own `requirements.txt`, two tests run by `ml-tests.yml`; not imported by `backend/` and superseded by `app/services/copilot/*`.
- `doc/` + `01_ARCHITECTURE.md`: blueprint for an "agent identity / floors / A2A" social product (CrewAI, Alpaca, Railway, R2) — unbuilt.
- `workers/live-visitors`: Cloudflare Worker KV heartbeat feeding the "Live" pill; `workers/ml-inference`: KV cache in front of `/api/v1/predictions` (which returns `not_ready`).
- `backend/netlify.toml`, `frontend/netlify.toml`, `frontend/vercel.json`: unused alternative hosting configs (prod is Docker/EC2 per `deploy.yml`).
- `backend/dump.rdb`, `backend/nohup.out`: accidental commits (88 and 141 bytes).
- `scripts/sync-cursor-stripe-mcp.py`, `.claude/`, `.cursor/`: AI-tooling configuration, not product code.

### Inferences
- None of these affect runtime, but they inflate repo size, dependency scanning noise (Dependabot tracks `rag/` and `workers/`), and reader confusion about what the product is.

### Gaps
- Whether the Cloudflare Workers are still deployed cannot be confirmed from code.
