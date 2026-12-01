# AI insights and stock summary: report

Resumed work: this branch was finished by a second agent. The first agent had already written the whole backend package (`backend/app/services/stock_insights/`), the endpoint changes, the advice filter and the design note, but no tests for the new package and no frontend. This pass added the tests, the whole frontend, a small advice-filter fix, and the checks below.

## Outcome

The stock "AI summary" and the SEC "AI insights" now share one structured, checked document per symbol: nine fixed sections, every figure tied to a period and a source, an as-of date, an AI-generated or generated-from-data label, and a disclaimer. Model output is validated point by point against the numbers we pass in; anything that fails is replaced by a sentence built straight from the data, so the panel is never empty or erroring. Signed-out visitors get the summary and "what changed" sections and a clear list of what a free account adds; signed-in users get all sections. The desktop and mobile Research page, the AI Insights tab and the public /stocks page all use one shared component.

Pull request: opened against `main`, not merged (link in the final message).

Not done: nothing was run against production or a real model. The nightly brief pipeline was not changed (why it publishes nothing in production is not visible from outside; see "Needs the owner").

## Decisions made for the owner

- Generate only for signed-in, verified users with AI quota, once per symbol per new filing; everyone then reuses it. Cost if wrong: a signed-out first visitor sees the deterministic version until a signed-in user opens that symbol.
- Signed-out sees `summary` and `changes`; other sections are present but `locked`. Cost if wrong: less content for anonymous visitors (and for crawlers on the SEC panel, which is client-rendered anyway).
- Prices, valuation and news are not model inputs, so the cache key only changes with new filings. Cost if wrong: the document does not mention price moves; the nightly brief covers those.
- Upcoming dates come only from calendar feeds (never estimates or model text).
- Removed the streamed Bullish/Bearish technical read from the AI Insights tab (a directional call). The `/api/ai-analysis` route is left in place, unused. The rules-based "Technical snapshot" card on Overview keeps its trend pill; rename or remove it if you want no directional wording at all.
- Foreign filers (20-F/6-K), funds, crypto, unknown symbols: honest "not available" with a reason, no parsing added.
- Stricter advice filter (`ADVICE_RE` in `copilot/postcheck.py`) is opt-in for this feature; the Copilot's own filter is unchanged. This pass widened one pattern ("shares are poised to climb").
- Model call path unchanged: `get_llm_anthropic(max_tokens=...)` and `.ainvoke`, built after the spend-guard context is bound. For the LLM-provider branch: the only touchpoints are `default_llm_factory()` and `generate_doc()` in `stock_insights/service.py`.

## Schema

Top level: `schema_version, symbol, company_name, filer_type, status (ok|unavailable), unavailable_reason, message, as_of, generator{kind ai|data, model, prompt_version, generated_at, fallback_reason}, access{level full|preview, locked_sections, message}, sections[], metrics[], sources[], disclaimer`.
Sections in fixed order: summary, changes, growth, margins, cash_flow, balance_sheet, risks, events, watch. Each has `status ok|unavailable|locked`, `note`, and `points[{text, metric_ids, source_ids, origin ai|data}]`. Metrics carry `id, label, value, unit, display, period, period_end, basis, source_id`. Legacy `ticker`, `insights` (markdown) and `requires_login` are still returned. The brief endpoint now also returns `insights` (signed-out preview or null).

## Cost per symbol

Measured on a realistic fixture (56 metrics): about 2.6k input tokens, up to about 0.9k more with four risk excerpts, output capped at 1,024 (typically 500 to 800). Roughly 3.5k in and 0.8k out per generation. At Haiku-class prices (assumed $1 / $5 per million tokens, not verified against the configured model) that is under 1 cent; at Sonnet-class ($3 / $15) about 2 cents. Generated once per symbol per new 10-Q or 10-K (about four times a year), then served from cache; failed generations are remembered for 15 minutes. Signed-out traffic never calls the model.

## Tests run (all pass unless listed)

- `cd backend && python -m pytest tests/stock_insights -q`: 52 new tests (inputs, grounding, adversarial advice outputs, prompt-injection excerpts, fallback, cache, quota, API).
- `python -m pytest tests/stock_insights tests/test_ai_guard.py tests/test_stock_briefs.py tests/test_research_figures.py tests/test_research_sec_filer.py tests/services tests/copilot tests/test_async_routes_no_blocking_db.py tests/test_cache_control_headers.py -q`: 882 passed, 1 skipped, 1 failed.
- The one failure, `tests/copilot/test_site_kb.py::test_nav_allowlist_matches_frontend`, fails the same way without this branch's changes (checked by stashing); not caused here.
- `tests/public_data` cannot be collected in this environment (`defusedxml` not installed); unrelated.
- Full backend suite (`python -m pytest tests --ignore=tests/public_data -q`): 2732 passed, 2 skipped, 4 failed. All 4 failures also fail on the base commit c7395a9 in a clean checkout (checked): `test_site_kb::test_nav_allowlist_matches_frontend`, `agentic/test_claude_55_upgrade::test_opus_55_deep_direct_api`, `community_bots/test_bot_runner::test_register_bot_jobs_one_cron_per_slot_in_eastern_time`, `linked/test_linked_api::test_sync_exception_keeps_short_cooldown`.
- `cd frontend && npx vitest run`: 125 files, 1165 tests passed. `npx tsc --noEmit`: clean. (No ESLint config exists in the repo, so lint was not run.)

Test changes: removed `tests/services/test_fallback_insights.py` and `test_sec_insights_cached_so_refresh_does_not_rebill` in `tests/test_ai_guard.py`; they tested the deleted markdown generator. Their behavior (like-for-like growth, cache once per input, no model call when signed out) is covered by `tests/stock_insights`.

## Not verified

- No real model output was seen: validation is tested with recorded and adversarial fake outputs only. Check the first live generations for how many points are dropped (`generator.validation.dropped` in the document, and the `stock_insights` log lines).
- No browser run: the UI is covered by render tests and type checks. Open /research?symbol=AAPL signed out and signed in at 390 px and desktop widths.
- Risk excerpts depend on the filing index (Qdrant or EDGAR fallback); if it is down the risks section uses the deterministic text and the document is cached for 3 days instead of 120.

## Needs the owner

- Review and merge the PR; deploy is not done.
- Find out why the nightly brief publishes `{"status":"none"}` for NVDA and AAPL in production (job disabled, budget, or every brief failing the grounding check). Until then the stock page shows the filing preview.
- Confirm which model id the provider branch will use; the cost line above assumes Haiku-class.
- Decide whether to keep the "Bullish/Bearish" trend pill on the rules-based Technical snapshot.
- Old cache entries (`sec_insights:v1:*`) are simply never read again; they expire on their own.

## Review fixes (PR 210 review)

- I1 grounding: direction words must agree with the sign of cited signed metrics (up/down, loss/profit); every period label (Q# FY#, FY#, ISO date) in a point must be a period of the cited metrics, and a figure must belong to a period the text names (comparisons "a year earlier", "versus", "from" are exempt); hyphenated ranges ("$100-$120 billion") are now figure-checked (`copilot/postcheck.py` `NUM_RE`, `_inside_token`). Prompt now says to copy display values verbatim and let the sign pick the verb.
- I2/I3 advice filter: new patterns (entry points, cheap/expensive verdicts, screaming/strong buy, consider buying, "may want to", analysts expect, stock may rally) and a forward-looking fundamentals check ("will/should/expected to grow..."), applied to every non-risk section. Risk points use a reduced set (ratings, targets, directives), so "guaranteed senior notes" and "stock price will decline if..." pass. `watch` points must start with Whether / How / If / The direction of...; prompt and deterministic text changed to match. Points containing a URL or e-mail are dropped (M5). Regression lists are in `tests/stock_insights/test_insights_review.py`.
- I4 failure memo: persisted per filing fingerprint. `invalid_output` cached 24 h, at most 3 attempts until the fingerprint changes; `model_error` 15 min, 15 min, then 6 h.
- I5: the trend pill is now "Above its moving averages / Below its moving averages / Mixed signals"; MACD reads "MACD above/below signal"; predictive clauses removed; `TechnicalAnalysisGauge` uses "Mostly positive / Leaning positive / Mixed / Leaning negative / Mostly negative" and the caption "Rules-based indicators. Informational only, not investment advice."; dead route `app/api/ai-analysis/route.ts` deleted. Tests changed: `researchTechnicals.test.ts` (labels); new `noDirectionalLabels.test.ts`. `reserveAiQuota` in `lib/server-auth.ts` is left (it has its own tests in `proxy-guards.test.ts`); it is now unused by any route and can be removed in a follow-up.
- I6: Redis `SET NX EX` lease (120 s) around generation, waiters poll the cache; per-process lock now refcounted so it is never dropped while someone waits. Test: four concurrent requests make one model call.
- Real spend guard test (one `sec_insights` event, attributed to user 42, none on the cached second view) and signed-in API tests for 403, 429 and 503 returning the deterministic document.
- M1 client built once per generation; M2 risk-index outage cached 1 h (3 days only when the filing truly has no risk excerpts); M5 above; M8 friendly model name ("Claude Haiku 4.5", unknown ids are not shown); M9 react-query key includes sign-in state; M12 `generator.validation` removed from the signed-out preview.
- Not done: M3, M4, M6, M7, M10, M11 (not in the fix list). Side change: `get_insights` and `generate_doc` now resolve the model factory and loaders at call time instead of at import, so tests (and the provider branch) can replace `default_llm_factory`.
- Known limit: a figure for another period slips through only if the text also uses a comparison word ("versus", "from", "a year earlier"), because periods are matched per figure, not per clause.
