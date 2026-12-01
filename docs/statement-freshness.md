# Financial statement freshness and nightly AI briefs: operations notes

## Statement refresh job (`app/services/statement_refresh.py`)
- Runs hourly at :20 wherever the scheduler runs (API container when `SCHEDULER_MODE=embedded`,
  scheduler container when `separate`), once thanks to the leader lease and the `qt:job:statement_refresh` lock.
  Admin "Run jobs now" > "Refresh SEC financial statements" uses the same lock and stops after 20 minutes.
- One company at a time; every SEC request goes through `app/services/sec_http.py`: 7 requests/s for the whole
  process, and after an HTTP 403/429 no SEC request is made for at least 10 minutes (Retry-After honoured;
  state also in Redis key `qt:sec:blocked_until`). Companyfacts downloads are capped at 40 MiB decoded
  (largest of 12 filers measured: 9.1 MB). Full syncs are skipped (state `deferred`) while the process RSS is
  above `STATEMENT_REFRESH_MAX_RSS_MIB` (default 1000).
- Admin: Data page card "Financial statement freshness" (`GET /admin/data/statements`).

## `STATEMENT_COREGISTRANT_MERGE` (repository variable, default off)
For combined 10-Qs (utilities, REITs with an operating partnership) SEC's companyfacts files the newer
filings under a co-registrant's CIK (NextEra under Florida Power & Light, Prologis under Prologis, L.P.).
With the variable unset or blank those tickers are recorded as `sec_lag` with the co-registrant CIKs in the
reason and only the issuer's own facts are stored. Set it to `1` to read them. The merge is strict: at least 6
overlapping anchor facts (revenue, net income, assets, equity, EPS) with zero differences, only periods newer
than the issuer's newest, never replacing an existing value. Turn it on only after checking NEE, PLD, DUK, CEG,
PEG and BXP against their filings.

## Nightly AI briefs
- A build writes a heartbeat into the run note at every chunk; a `building` run with no heartbeat for 20
  minutes is marked `failed` (never one with a fresh heartbeat). A reaped build stops without submitting.
- Catch-up is its own scheduler job (`stock_briefs_catchup`, every 15 min, weekdays after 22:40 UTC) and takes
  the submit job's lock; it is not reachable from the admin console.
- Unclosable window: a crash between Anthropic accepting a batch and our commit of its id leaves queued rows
  without a batch id. The reaper errors them and its note names the custom-id range (`brief-N..brief-M`) so the
  batch can be found in the Anthropic console; spend is bounded by `STOCK_BRIEF_NIGHTLY_BUDGET_USD`.
