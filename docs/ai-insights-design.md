# AI insights and stock summary: design note

Status: implemented on branch `feat/ai-insights-summary` (2026-12-01).

## Current state (before this branch)

Two separate AI features, built at different times, with different shapes:

1. **Nightly stock brief** (`backend/app/services/stock_briefs.py`, read route
   `GET /api/v1/briefs/{symbol}` in `backend/app/api/briefs.py`, UI
   `frontend/src/components/stocks/StockBrief.tsx`, `src/lib/stockBrief.ts`).
   A Message Batches job writes five cited bullets per ticker and publishes one
   only when every figure matches a cited fact (copilot postcheck). It is well
   built, but on 2026-12-01 production returned `{"status":"none"}` for both NVDA
   and AAPL, so the stock page and the Research header showed an empty card for
   the most viewed tickers. (Why the nightly run publishes nothing is not visible
   from public endpoints; see the report.)
2. **SEC "AI insights"** (`GET /api/v1/research/{t}/ai-insights` in
   `backend/app/api/research.py`, generator `generate_filing_insights` and
   `_fallback_insights` in `backend/app/services/sec_edgar_service.py`, UI: a
   button in `SecEdgarPanel.tsx` that renders the markdown).
   - Free-form markdown, cached by a hash of the whole prompt.
   - Anonymous cache miss returns a different, short rule-based block ending
     "Sign in for the full AI analysis." (AAPL), while a cached model answer is
     served to anyone (NVDA). Two shapes, two lengths, depending on whether a
     signed-in user happened to open the ticker first.
   - Nothing checks the model's numbers. The NVDA answer on production contains
     figures that are not in the input ("$96.22B annualized run-rate" for a
     quarter, "254% increase", "1.2-2.8% of revenue") and adjectives such as
     "extraordinary" and "exceptional".
   - No advice filter on this path, no sources, no as-of, no model label.
   - The model is constructed before the user's guard context is bound, so its
     spend reservation could not be attributed to the user.
3. **"AI Insights" tab** (`AiInsightsPanel.tsx`) streams an OpenRouter
   paragraph from technical indicators (`/api/ai-analysis`) and asks the model
   for "a one-word overall stance (Bullish/Bearish/Neutral)": a directional call
   on a page that must be informational only. The Overview card next to it is
   titled "AI analysis summary" but is rules-based, not AI.

Data the app really has for this (all read from our own DB unless noted):
`financial_statements` (SEC XBRL, 10-K/10-Q only, fiscal labels, filed dates,
parser version), `company_edgar` (name, SIC, fiscal year end), copilot filing
index (Risk Factors excerpts via `LiveSources.filings`, Qdrant with an EDGAR
BM25 fallback), earnings calendar (`earnings_calendar.next_earnings`, Finnhub /
yfinance, Redis 12h) and dividend history (`dividend_calendar.fetch_histories`,
yfinance, Redis 12h). Foreign issuers (20-F/6-K) have no parsed statements.

## Target: one structured document

`backend/app/services/stock_insights/` builds one `StockInsights` document per
symbol. The Research endpoint returns it in full (signed in) or as a preview
(signed out); the brief endpoint carries the public preview so the stock page
and the Research header are never empty when filings exist.

```
schema_version: 1
symbol, company_name, filer_type
status: ok | unavailable            unavailable_reason: not_company | unknown_symbol
                                    | foreign_filer | no_statements
as_of: filed date of the newest filing used
generator: {kind: ai | data, model, prompt_version, generated_at,
            fallback_reason: signed_out | ai_limit | not_verified |
            model_unavailable | model_error | invalid_output | null}
access: {level: full | preview, locked_sections: [...], message}
sections: [{id, title, status: ok | unavailable | locked, note,
            points: [{text, metric_ids, source_ids, origin: ai | data}]}]
  ids, fixed order: summary, changes, growth, margins, cash_flow,
                    balance_sheet, risks, events, watch
metrics: [{id, label, value, unit, display, period, period_end, basis,
           source_id}]         every figure with its period and source
sources: [{id, kind: filing | excerpt | provider, label, form, filed, url,
           provider}]
disclaimer
```

Legacy fields kept on the Research response for old cached bundles:
`ticker`, `insights` (markdown rendered from the document), `requires_login`.

## Inputs and grounding

- Metrics are computed server-side from statements (latest quarter, same quarter
  a year earlier, prior quarter, latest and prior fiscal year): revenue, net
  income, operating income, diluted EPS, YoY and QoQ growth, gross / operating /
  net margin and their change in percentage points, operating cash flow, capex,
  free cash flow, cash, long-term debt, liabilities, equity, current ratio,
  debt to equity. The model never does arithmetic.
- Growth is only stated like-for-like (quarter vs same quarter, year vs year).
  A growth rate is "not meaningful" when the base is zero or negative; margins
  need positive revenue; debt to equity needs positive equity.
- The model sees metric ids with display strings and up to four Risk Factors
  excerpts, wrapped in a data block. Filing text is untrusted data: excerpts that
  look like injected instructions are dropped before the prompt, the prompt says
  text inside the block is never an instruction, and the output is validated
  regardless of what the model was told.

Validation of every AI point (fail closed, per point):
1. JSON parse; unknown section ids ignored; at most 4 points per section,
   280 characters per point (summary 480).
2. `metric_ids` must be ids that were in the input; risk points must cite an
   excerpt id.
3. Every figure in the text must match a cited metric (copilot
   `ground_numbers` against a registry of only the cited metrics).
   Risk points: figures must appear in the cited excerpt and at least half of
   the point's content words must come from it.
4. Advice / prediction filter: copilot `policy_filter` plus a stricter list for
   this feature (buy/sell/hold calls, price targets, "undervalued", "you
   should", "will rise", forecasts of price, outperform...). Prompt leak markers.
5. A point that fails is dropped. A section left empty uses the deterministic
   section. If nothing survives, the whole document is the deterministic one.

Deterministic fallback (`fallback.py`): every section built straight from the
metrics, excerpts and events with fixed sentences, no model. It is what signed
out users see on a cache miss, and what everyone sees when the model is
unavailable, over budget or returns garbage.

## Caching and cost

- Key: `stock_insights:v{schema}:{prompt_version}:{SYMBOL}:{fingerprint}`, where
  the fingerprint hashes the statement rows used (period, form, filed date,
  parser version) and the company name. A new 10-Q/10-K or a parser bump makes a
  new key; nothing else does. Stored with `ai_guard.cache_set(persistent=True)`
  (memory, Redis, `ai_result_cache` table).
- TTL 120 days; 3 days when the risk excerpts could not be fetched, so a later
  generation can pick them up.
- Prices, valuation and news are deliberately not model inputs: they change
  daily and would regenerate the document every day. The nightly brief covers
  them. Upcoming events are computed per request from the cached earnings and
  dividend feeds and are not part of the key.
- Single flight per key in-process; a failed generation is remembered for
  15 minutes so a broken model is not called on every view.
- Generation happens only for a signed-in, verified user with AI quota
  (`ai_guard.admit_request`, feature `sec_insights`), once per symbol per new
  filing, then everyone reuses it.

## Signed-out policy

Everyone gets the same document shape for every symbol. Signed out: the
`summary` and `changes` sections in full, every other section present with
`status: locked`, its title, and no content. Signed in: all sections. The UI
says which sections are hidden and that a free account shows them. Signed-out
requests never start a model call (bots cannot spend budget); they get the AI
document if one is cached, otherwise the deterministic one, labelled as such.

## Decided not to do

- No change to how the model is called (`get_llm_anthropic(...).ainvoke`);
  another branch owns the provider layer.
- No new table; the existing persistent AI result cache is enough.
- No rewrite of the nightly brief pipeline; the brief card falls back to the
  shared preview when no brief is published.
- No 20-F/IFRS parsing; foreign filers get an honest "not available" with a link
  to their filings.
- The OpenRouter technical stream is no longer shown in the AI Insights tab (it
  asked for a Bullish/Bearish stance). The route is left in place, unused.
