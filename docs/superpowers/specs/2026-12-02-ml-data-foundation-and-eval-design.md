# ML rebuild, Phases 1 and 2: data foundation and evaluation harness

Date: 2026-12-02. Status: design, not implemented. Implementation plan:
`docs/superpowers/plans/2026-12-02-ml-data-foundation-and-eval.md`.

## 1. Goal

Phase 1 builds a survivorship-free, point-in-time US equity research dataset from Alpaca SIP daily
bars (2016-01-04 onward), keyed by a stable security identity, with corporate actions, exit values
for delisted names, a monthly point-in-time liquidity universe, loud data-quality checks and a
dataset version hash.

Phase 2 builds an evaluation harness that judges any cross-sectional model on that dataset with a
label that includes delisting returns and is never filtered by its own value, next-session
execution, a spread and impact cost model, a gate fixed in a committed pre-registration file before
any new model runs, seed-averaged predictions, a trial registry with a multiple-testing haircut, a
baseline suite, and a single promotion authority.

Later phases, out of scope here: new models or features, the volatility/range forecaster, any
user-facing surface, retiring the LSTM.

## 2. Constraints

- Facts verified against the real Alpaca account on 2026-12-02 (by the owner) are inputs to this
  design and are not re-tested: SIP daily bars from 2016-01-04 with `adjustment=raw|split|all`;
  nothing before 2016; delisted names return bars (TWTR to 2022-10-27, FRC to 2023-04-28 with last
  close 3.51, SIVB to 2023-03-09, ATVI to 2023-10-13, SPLK to 2024-03-15, VMW to 2023-11-21, XLNX
  to 2022-02-11); `asof` selects the company that held a ticker on that date (FB default is an ETF
  with last close 44.07; FB with `asof=2021-06-01` is Meta, last close 633.47; BBBY with
  `asof=2022-06-01` ends 2023-05-02 at 0.0751); NVDA around its 10-for-1 split: raw 1208.88 then
  121.79, split 120.89 then 121.79, all 120.35 then 121.25; `/v1/corporate-actions` returns
  `forward_splits`, `cash_dividends`, `cash_mergers` (ATVI rate 95 effective 2023-10-13, TWTR 54.2
  effective 2022-10-28); the assets list has 14,466 active and 19,137 inactive US equities and the
  inactive list is incomplete (of the seven names above only XLNX is in it).
- Not verified: Alpaca rate limits for a bulk backfill; completeness of corporate actions before
  2020; corporate-action types other than the three above; licence terms for displaying derived
  scores. Section 13 lists every assumption the design makes about these.
- The production `price_bars` table (77,656 bars, 332 symbols, mixed providers and adjustments) is
  not a research input and is never read by this work.
- Research and backfill jobs never run in the web process (single EC2 t3.xlarge). They run on
  GitHub Actions (manual dispatch) or the owner's machine, and store data in the existing offline
  store `ml.pit_store.PitStore` (local parquet, mirrored to
  `s3://quanttrade-ml-artifacts-208638972407/pit-store/`). No new AWS resources.
- No module under `backend/app/` imports `ml.foundation` or `ml.eval`.
- Every test runs without network. Alpaca and EDGAR responses come from small JSON/CSV fixtures
  under `backend/tests/ml/fixtures/` served by fakes behind thin interfaces.
- Credentials: Alpaca keys come from the environment variables `ALPACA_API_KEY` and
  `ALPACA_SECRET_KEY` (repository secrets of the same names already exist, used by
  `.github/workflows/deploy.yml`). They are never logged or written to disk.
- Nothing in these phases displays anything to users.

## 3. Defects removed

| # | Defect today | Where | Removed by |
|---|---|---|---|
| 1 | Survivor-only prices | `ml/pit_backfill.py:379` (yfinance) | Section 6-7: Alpaca SIP bars for every security found by the probe union, including delisted names |
| 2 | `clean_panel` drops rows with abs(20-day forward log return) > 1.0 | `ml/phase9_ic.py:155-162`, called at `ml/pit_panel.py:171` | Section 8.2: no row is ever removed or altered on its label; outliers handled by per-date feature winsorising and per-date clipping of the training target only |
| 3 | Fill at the signal close, 15 bps per side, no slippage | `ml/phase9_ic.py:463-513`, `gate_pipeline.py:108,145` | Section 8.1, 8.5, 8.6: signal at close t, fill at close t+1, spread plus impact cost per name, drifted-weight turnover |
| 4 | Variant chosen by highest cumulative return; gate 3 passes on survivor prices | `ml/phase9_ic.py:621`, `gate_pipeline.py` `run_pipeline` | Section 8.9-8.10: no selection among variants inside a run; each configuration is a registered trial judged alone against a pre-registered all-must-pass gate, net of costs, against an equal-weight universe benchmark on survivorship-free data |
| 5 | Seed instability (IC 0.0227 to 0.0324 over 15 re-runs) | `gate_pipeline.py:505-615` | Section 8.4: the unit judged is the mean prediction of 5 fixed seeds; seed dispersion is a gate |
| 6 | Two promotion rules (10-gate file and Lambda `ml-auto-promote-production`) | `infra/lambdas/ml_auto_promote/handler.py:21-22,75` | Section 8.11: Lambda registers staging only; the API refuses production from it |
| 7 | No trial count or multiple-testing correction in the gate | `gate_pipeline.py:687` (reported only) | Section 8.8: trial registry; deflated Sharpe with the registry count is a gate |

## 4. Architecture

```
Alpaca Trading API (assets) ─┐
Alpaca /v1/corporate-actions ─┤
existing universe symbols ────┼─> probes (symbol, asof) ─> /v2/stocks/{symbol}/bars (raw, all)
13F cusips -> OpenFIGI ───────┘          │
                                         v
                       fingerprint dedupe -> security master (security_id)
SEC EDGAR (FSDS sub, listed tickers, form.idx, 13F) -> CIK link, type, independent counts
                                         │
          bars/raw  corp_actions  exits  universe  qc  version manifest   (PitStore: foundation/)
                                         │
Phase 2: TRI (point in time) -> features (existing compute_features) -> labels (t+1 fill, exits)
          -> purged walk-forward, 5-seed mean -> costs + 20-offset backtest -> baselines
          -> trial registry + DSR -> gate v3 (pre-registered) -> ml_promotion_status.json
```

Code layout:

- `backend/data/providers/alpaca/client.py`: thin HTTP client (`AlpacaSource` protocol, `AlpacaResearchClient`).
- `backend/ml/foundation/`: `corp_actions.py`, `edgar.py`, `openfigi.py`, `secmaster.py`, `bars.py`, `backfill.py`,
  `version.py`, `adjust.py`, `exits.py`, `universe.py`, `quality.py`, `acceptance.py`,
  `record_fixtures.py`, `schema.py`.
- `backend/ml/eval/`: `labels.py`, `panel.py`, `costs.py`, `backtest.py`, `walkforward.py`,
  `baseline_suite.py`, `trials.py`, `prereg.py`, `gate.py`, `harness.py`, `prereg/gate_v3.json`.
- Reused unchanged: `ml.pit_store.PitStore` (storage, manifest, S3 mirror),
  `ml.pit_backfill.make_fetcher` and `sec_listed_tickers` (SEC fair access),
  `ml.pit_features.norm_name`, `map_cusip_to_cik`, `sector_from_sic`, `winsorize_by_date`,
  `ml.gate_pipeline.compute_features` and `LGBM_PARAMS`, `ml.phase9_ic.generate_folds`,
  `daily_spearman`, `nonoverlap_tstat`, `ml.gate_stats.deflated_sharpe`, `holm`,
  `app.services.backtesting.robustness.pbo_cscv`.

## 5. Storage layout

All paths are under `<PitStore root>/foundation/` (default root `backend/ml/data_cache/pit_store`,
override `$ML_PIT_STORE`). Parquet, zstd, written atomically by `PitStore.write_parquet`.
Resumability uses the existing manifest (`_manifest/foundation.json`). Columns typed `date` below
are tz-naive `datetime64[ns]` at midnight, meaning the America/New_York session date. Timestamps are
UTC.

## 6. Phase 1 data model

### 6.1 `assets/<YYYYMMDD>.parquet` (snapshot of the Trading API assets list)

| field | type | notes |
|---|---|---|
| asset_id | string | Alpaca `id` (UUID) |
| symbol | string | |
| name | string | |
| exchange | string | NASDAQ, NYSE, AMEX, ARCA, BATS, OTC, ... |
| status | string | active / inactive |
| cusip | string, nullable | 9 characters |
| tradable | bool | |
| fetched_at | timestamp[UTC] | excluded from digests |

### 6.2 `corp_actions/<YYYY>Q<q>.parquet` (normalized, one file per calendar quarter of request window)

| field | type | notes |
|---|---|---|
| ca_id | string | Alpaca `id` if present, else first 16 hex of sha256 of the record's canonical JSON |
| ca_type | string | one of `CA_TYPES` (section 7.5) |
| symbol | string, nullable | the affected symbol (`symbol`, `old_symbol` or `acquiree_symbol`) |
| cusip | string, nullable | affected cusip (`cusip`, `old_cusip` or `acquiree_cusip`) |
| new_symbol | string, nullable | name changes |
| new_cusip | string, nullable | name changes |
| acquirer_symbol | string, nullable | mergers |
| acquirer_cusip | string, nullable | mergers |
| ex_date | date, nullable | splits, dividends |
| effective_date | date, nullable | mergers, worthless removals |
| process_date | date, nullable | name changes and as given |
| event_date | date | `ex_date`, else `effective_date`, else `process_date` |
| new_rate | float64, nullable | splits |
| old_rate | float64, nullable | splits |
| rate | float64, nullable | cash per share (dividends, cash mergers) |
| acquirer_rate | float64, nullable | stock mergers |
| acquiree_rate | float64, nullable | stock mergers |
| cash_rate | float64, nullable | stock-and-cash mergers |
| raw_json | string | full record, canonical JSON |
| fetched_at | timestamp[UTC] | excluded from digests |

### 6.3 `probes.parquet`

| field | type | notes |
|---|---|---|
| probe_key | string | `"{symbol}@{asof or 'none'}"` |
| symbol | string | |
| asof | date, nullable | |
| source | string | `alpaca_active`, `alpaca_inactive`, `ca_cash_merger`, `ca_stock_merger`, `ca_name_change_old`, `ca_name_change_new`, `ca_worthless`, `existing_universe`, `figi_13f`, `sweep` |
| source_ref | string | asset_id or ca_id or file name |
| status | string | `ok`, `empty`, `error` |
| n_bars | int32 | |
| first_bar | date, nullable | |
| last_bar | date, nullable | |
| fingerprint | string, nullable | section 7.2 |
| security_id | string, nullable | |

### 6.4 `securities.parquet` (one row per security)

| field | type | notes |
|---|---|---|
| security_id | string | `"S" + fingerprint[:15]`, primary key |
| fingerprint | string | 64 hex |
| fetch_symbol | string | symbol of the probe used to fetch bars |
| fetch_asof | date, nullable | asof of that probe |
| first_bar | date | |
| last_bar | date | |
| name | string, nullable | Alpaca asset name, else EDGAR name at last bar |
| cik | string, nullable | 10 digits |
| cik_method | string | `listed_ticker`, `cusip_13f`, `name_fsds`, `none` |
| sic | int32, nullable | latest FSDS SIC for the CIK |
| security_type | string | `operating`, `operating_no_cik`, `fund_trust`, `non_common` |
| alpaca_asset_id | string, nullable | |
| exchange_last | string, nullable | |

### 6.5 `identifiers.parquet`

| field | type | notes |
|---|---|---|
| security_id | string | |
| id_type | string | `cusip`, `alpaca_asset_id`, `cik` |
| value | string | |
| valid_from | date, nullable | |
| valid_to | date, nullable | |
| source | string | `asset`, `ca`, `edgar` |

### 6.6 `ticker_ranges.parquet`

| field | type | notes |
|---|---|---|
| security_id | string | |
| symbol | string | |
| valid_from | date | inclusive |
| valid_to | date | inclusive |
| source | string | `name_change` (hard), `probe` (soft), `inferred_boundary` (soft, clipped) |

Invariant: for one symbol, ranges of different securities never overlap.

### 6.7 `bars/raw/<security_id>.parquet` and `bars/vendor_all/<security_id>.parquet`

Raw (as traded, `adjustment=raw`): `date` date, `open`, `high`, `low`, `close` float64, `volume`
float64, `vwap` float64 (nullable), `trade_count` int64 (nullable), `fetched_at` timestamp.
Vendor-adjusted check copy (`adjustment=all`): `date`, `close_all` float64, `fetched_at`. The
vendor copy is used only by quality checks, never by features or labels, and is excluded from the
dataset version.

### 6.8 `adj_events.parquet` (derived)

`security_id` string, `date` date (session on which the event applies), `split_factor` float64
(product of `new_rate/old_rate`, 1.0 if none), `dividend` float64 (cash per share, 0.0 if none),
`ca_ids` string (comma-joined).

### 6.9 `exits.parquet`

| field | type | notes |
|---|---|---|
| security_id | string | |
| last_bar_date | date | |
| exit_date | date | first session after `last_bar_date` |
| exit_type | string | `cash_merger`, `stock_merger`, `failure`, `unknown` |
| exit_value | float64 | per share, raw price units of the last bar |
| exit_value_conservative | float64 | equals `exit_value` for mergers; `raw_close_last x 0.70` for failure and unknown |
| ca_id | string, nullable | |
| evidence | string | human-readable reason, e.g. `cash_mergers effective 2022-10-28 rate 54.2` |

### 6.10 `universe/<universe_version>.parquet`

`formation_date` date (last session of the month), `security_id` string, `rank` int32 (1 = most
liquid), `med_dv` float64 (USD), `close_raw` float64 (raw close on the formation date), `cik`
string nullable. Membership applies to sessions after `formation_date` up to and including the next
formation date.

### 6.11 `qc/<dataset_version>.json` and `versions/<dataset_version>.json`

QC: list of `{check, severity, value, threshold, detail}`. Version manifest: `data_end`,
`schema_version`, per-file `{path, rows, digest}`, `dataset_version`.

## 7. Phase 1 algorithms

### 7.1 Probe planning (which (symbol, asof) requests are made)

A probe is a bars request `GET /v2/stocks/{symbol}/bars?timeframe=1Day&feed=sip&adjustment=raw&limit=10000&start=2016-01-01&end=<data_end>[&asof=<date>]`,
paginated by `next_page_token`. The client sends `end` as `data_end + 1 day` (a date-only `end` may be
read as midnight UTC, which would drop the last daily bar) and drops bars whose ET session date is
after `data_end`. Alpaca resolves `symbol` as of `asof` to one asset and returns that
asset's whole history, across later renames (verified with FB/Meta).

Probe sources, in this order, de-duplicated on `(symbol, asof)`:

1. Every active asset: `(symbol, None)`, source `alpaca_active`.
2. Every inactive asset: `(symbol, None)`, source `alpaca_inactive`.
3. Every corporate action with an affected symbol: `(symbol, event_date - 1 calendar day)`. Source
   `ca_cash_merger` for `cash_mergers` (`acquiree_symbol`), `ca_stock_merger` for `stock_mergers`
   and `stock_and_cash_mergers` (`acquiree_symbol`, and `acquirer_symbol` at `effective_date`),
   `ca_name_change_old` for `name_changes` (`old_symbol`), `ca_name_change_new` (`new_symbol` at
   `process_date`), `ca_worthless` for `worthless_removals`.
4. Existing universe: every key of `<PitStore root>/prices/*.parquet` and every ticker of
   `<root>/sec_listed_tickers.csv`, with `-` replaced by `.`: `(symbol, None)`, source
   `existing_universe`.
5. 13F cusips mapped to tickers (owner decision O8): every cusip in the 13F store (`f13`) for
   periods 2016Q1 onward with `holders >= 10`, whose 13F issuer name does not match the fund
   pattern of 7.4 rule 3, and that is not already a cusip of a probed asset, is sent to the
   OpenFIGI mapping API (`idType=ID_CUSIP`, `exchCode=US`). Each returned ticker gives
   `(ticker, last 13F period end holding the cusip)`, source `figi_13f`. Reason: the inactive
   assets list is incomplete (FRC, TWTR, SIVB, ATVI, SPLK, VMW are missing although their bars
   exist), and institutional 13F holdings are an independent record of which listed securities
   existed each quarter. Skipped when `--no-openfigi` is set or `OPENFIGI_API_KEY` is absent; the run
   report then says so.
6. Sweep: for every symbol whose probe from source 2, source 3 (except `ca_name_change_new` and
   acquirer probes, which are expected to reach the current holder) or source 5 returned no bars, or returned the same
   fingerprint as the `(symbol, None)` probe of an active asset with the same symbol (the symbol now
   belongs to someone else and the probe did not reach the earlier holder), add
   `(symbol, YYYY-01-15)` for each year from 2016 to the year of `data_end`, source `sweep`.

Probes run in this order: sources 1-4 for exchange-listed assets (`exchange != "OTC"`) first, then
OTC assets, then sweeps. SIP does not carry OTC trades, so an OTC asset returns bars only for the
period it was exchange-listed; an empty result is recorded as `status=empty`.

Bars endpoint errors: HTTP 404 and 422 for a bars request are recorded as `status=empty` (assumed
"unknown symbol", see assumption A4); every other non-200 after retries is `status=error` and fails
the backfill run at the end (the run finishes the other probes first, so it is resumable).

SEC EDGAR cannot add a security: bars are requested by symbol and the EDGAR sources used here carry
no historical tickers. EDGAR supplies CIK, point-in-time names, SIC, filing history, delisting
filings and independent counts (7.4, 7.11).

### 7.2 Identity: fingerprint and security_id

`fingerprint(bars)` = sha256 hex of the UTF-8 text formed by the first 20 raw bars in date order
(all bars if fewer than 20), one line per bar:
`f"{date:%Y-%m-%d}|{o:.4f}|{h:.4f}|{l:.4f}|{c:.4f}|{v:.0f}"`, joined with `"\n"`. `None` for no
bars.

Rule: two probes with the same fingerprint are the same security. `security_id = "S" +
fingerprint[:15]`. The id depends only on the security's first 20 raw bars, so every engineer and
every rebuild from the same vendor data produces the same ids, and adding identifiers later never
changes an id. If Alpaca restates one of the first 20 raw bars the id changes; the quality check
`raw_bar_restated` (7.11) fails the run in that case.

Raw bars returned by a probe that creates a new security are stored as that security's raw bars;
the probe becomes its `fetch_symbol`/`fetch_asof`. Later probes with the same fingerprint add
identifiers and ticker points only.

### 7.3 Ticker ranges

Inputs: probe points `(security_id, symbol, point_date)` with `point_date = min(asof or data_end,
last_bar)`; name-change events mapped to securities (7.5 mapping); each security's
`[first_bar, last_bar]`.

1. Hard ranges from name changes: for a name change mapped to security X with `old_symbol=A`,
   `new_symbol=B`, `process_date=d`: X holds A until the session before `d` and B from `d`. Chained
   changes are applied in date order. The first segment starts at `first_bar`, the last ends at
   `last_bar`. A segment with `valid_from > valid_to` (a rename processed after the last bar) is
   dropped.
2. Soft ranges: each security without a hard range for a probed symbol gets that symbol on
   `[first_bar, last_bar]`, source `probe`.
3. Conflicts on one symbol:
   - soft range overlapping a hard range of another security: the soft range is clipped to exclude
     the hard range (if two pieces remain, keep the piece containing the soft security's point date);
   - two soft ranges overlapping: boundary session `b` = the session at index
     `floor((i_A + i_B) / 2)` where `i_A` is the latest point date of the earlier security (the one
     with the earlier point date) and `i_B` the earliest point date of the later one; earlier keeps
     `[from, b - 1 session]`, later keeps `[b, to]`, both marked `inferred_boundary`;
   - two hard ranges overlapping: quality error `ticker_overlap`.

Ticker ranges are used to map symbol-only corporate actions to securities and for display in
reports. Bars are always fetched with the security's own `(fetch_symbol, fetch_asof)`, so an
inferred boundary never changes which company's bars are stored.

### 7.4 CIK linkage and security type

CIK, in priority order, recorded in `cik_method`:

1. `listed_ticker`: the security is active and its current symbol is in SEC
   `company_tickers_exchange.json` (`ml.pit_backfill.sec_listed_tickers`).
2. `cusip_13f`: a cusip of the security maps to a CIK through `ml.pit_features.map_cusip_to_cik`
   on the 13F store (`f13`) and FSDS names.
3. `name_fsds`: `norm_name(name)` equals `norm_name` of exactly one CIK's FSDS submission name
   filed within 400 days before the security's `last_bar`.
4. `none`.

If methods 1 and 2 give different CIKs, method 1 wins and the quality check records
`cik_conflict` (warning).

`security_type`, first matching rule:

1. CIK known and its SIC is 6221 or 6726: `fund_trust` (the Phase 11 exclusion,
   `ml/pit_panel.py:59`).
2. CIK known and it filed a 10-K, 10-Q, 20-F or 40-F (FSDS `sub`): `operating`.
3. Name matches (case-insensitive) `\b(ETF|ETN|FUND|PORTFOLIO|INDEX|ISHARES|SPDR|PROSHARES|DIREXION)\b`
   or contains `TRUST` with no CIK: `fund_trust`.
4. Name matches `\b(WARRANTS?|UNITS?|RIGHTS?|PREFERRED|PFD|DEPOSITARY|NOTES?|DEBENTURES?)\b` or
   `%`: `non_common`.
5. Otherwise: CIK known: `operating`; no CIK: `operating_no_cik`.

Rule 5 keeps companies that do not file with the SEC (for example banks that file with the FDIC,
such as First Republic Bank) in the universe. Requiring a CIK would remove exactly the kind of
failure this rebuild must include.

### 7.5 Corporate actions

`CA_TYPES = ("forward_splits", "reverse_splits", "cash_dividends", "cash_mergers",
"stock_mergers", "stock_and_cash_mergers", "name_changes", "worthless_removals")`. Requested for
2016-01-01 to `data_end` in calendar-quarter windows (assumption A3), all types per request,
paginated by `next_page_token`, `limit=1000`. Each quarter is one manifest key
(`corp_actions/<YYYY>Q<q>`), so a run resumes at the first missing quarter. Types the API does not
return are recorded in the run report (assumption A2); the design degrades as follows: no
`name_changes` means only soft ranges (7.3); no `reverse_splits` means reverse splits are caught by
the vendor split check (7.11) as errors; no `worthless_removals` means failures fall into
`unknown`.

Duplicates (same `ca_type`, `cusip`, `event_date`, rates) keep the smallest `ca_id`.

Mapping an action to a security: by cusip in `identifiers` (valid at `event_date` when ranges are
known); otherwise by `(symbol, event_date - 1 day)` in `ticker_ranges`; otherwise by the security
created by the probe whose `source_ref` is this `ca_id`. Unmapped actions are counted
(`ca_unmapped`, info).

### 7.6 Which adjustment is stored, and why

Stored: raw bars plus corporate actions. Adjusted series are derived point in time (7.7). The
vendor's `all`-adjusted close is stored separately for checking only.

Alternative considered: store `adjustment=all`. Rejected because an `all` series is rescaled
whenever a later split or dividend occurs, so its level on date t depends on events after t. Price
filters (price >= $3), dollar volume, and any feature that uses a price level (value ratios with
shares from filings, 52-week high/low relative to the filing-era price) would use information from
the future, and the stored history would change after every new event, breaking reproducibility.
Raw bars do not change after the fact; that is checked (7.11 `raw_bar_restated`).

### 7.7 Point-in-time total return index (TRI)

For a security with raw closes `C_t` on its bar sessions, split factor `S_t` and dividend `D_t`
(cash per share outstanding on the ex-date) from `adj_events`:

```
r_t   = S_t * (C_t + D_t) / C_{t-1} - 1        (first bar: r = 0)
TRI_t = C_first * prod_{u <= t} (1 + r_u)
a_t   = TRI_t / C_t                            (point-in-time adjustment factor)
```

`r_t` uses only events dated t, so `TRI_t` never depends on anything after t, and any ratio of TRI
values inside a window is a point-in-time total return. Split-adjusted OHLC for date u, when needed
(the spread estimator), is `O_u a_u`, `H_u a_u`, `L_u a_u`, `C_u a_u`. If a split ex-date is not a
session of the security, it applies on the security's next bar.

Check value (verified prices): NVDA 2024-06-07 raw close 1208.88, 2024-06-10 raw close 121.79,
`S = 10`: `r = 10 x 121.79 / 1208.88 - 1 = 0.0074615`. The vendor `all` series gives
`121.25 / 120.35 - 1 = 0.0074782`; the difference is the vendor's dividend treatment.

### 7.8 Exit values for delisted names

For each security, `L = last_bar_date`. If `L` is within the last 10 sessions before `data_end`
the security is treated as still trading: no exit row. Otherwise `exit_date` is the first session
after `L`, and the type is decided by the first rule that matches:

1. `cash_merger`: a `cash_mergers` action mapped to the security with `effective_date` in
   `[L, L + 10 sessions]` (earliest if several). `exit_value = rate`.
2. `stock_merger`: a `stock_mergers` or `stock_and_cash_mergers` action mapped to the security
   with `effective_date` in the same window, and the acquirer resolved to a security with a raw bar
   on or after `effective_date`. `exit_value = (acquirer_rate / acquiree_rate) x acquirer raw close
   on the first acquirer session >= effective_date + cash_rate` (cash_rate 0 when absent). If the
   acquirer cannot be priced the rule does not match and the evidence says so.
3. `failure`: a `worthless_removals` action mapped to the security with `effective_date` in
   `[L - 5 sessions, L + 30 sessions]`. `exit_value = C_L` (last traded price, as instructed).
4. `unknown`: anything else. `exit_value = C_L`.

`exit_value_conservative = exit_value` for mergers and `0.70 x C_L` for `failure` and `unknown`
(a -30% delisting return, in the range Shumway and Warther (1999) report for performance-related
delistings; literature report section 7). A merger action whose `effective_date` is before `L` is
not an exit; it is recorded as warning `merger_before_last_bar`.

Check values: TWTR `L = 2022-10-27`, cash merger effective 2022-10-28, `exit_value = 54.20`,
`exit_date = 2022-10-28`. ATVI `L = 2023-10-13` equals the effective date, `exit_value = 95.00`,
`exit_date = 2023-10-16`. FRC `L = 2023-04-28`, `exit_value = 3.51` (type `failure` if Alpaca has a
worthless removal, else `unknown`), `exit_value_conservative = 2.457`.

How exits enter the label: section 8.1.

### 7.9 Point-in-time universe (monthly)

`UniverseRule(top_n=1000, lookback=63, min_periods=50, min_price=3.0, min_history=252,
eligible_types=("operating", "operating_no_cik"))`. Sessions are SPY's raw bar dates (7.11 checks
them). Formation dates are the last session of each month that is followed by at least one session
on or before `data_end`. For each formation date F:

1. `dv_t = C_t x V_t` (raw close times raw volume: dollars actually traded).
2. `med_dv` = median of `dv` over the 63 sessions ending F, requiring at least 50 bars.
3. Eligible: `security_type` in `eligible_types`; a bar on F; `C_F >= 3.00`; at least 252 bars on or
   before F; `med_dv` defined.
4. One security per CIK: among eligible securities sharing a CIK keep the highest `med_dv`, ties to
   the smaller `security_id`. Securities with no CIK are each their own group.
5. Rank by `med_dv` descending, ties by `security_id` ascending; keep ranks 1..`top_n`.
6. Members apply to sessions in `(F, next F]`.

Nothing in steps 1-5 uses data after F, and a security that later delists is selected exactly like
one that survives. The first formation date with 252 bars of history is 2016-12-30, so the
universe starts in January 2017. `universe_version` = first 16 hex of sha256 of
`json.dumps(asdict(rule), sort_keys=True) + dataset_version`.

The universe is built from the union of all sources in 7.1 (Alpaca assets, corporate actions,
existing universe, 13F through OpenFIGI, sweeps) plus SEC EDGAR filer history: every source only
proposes probes, bars decide existence, EDGAR decides CIK and type (7.4) and supplies the
independent counts (7.11).

### 7.10 Reconciliation rules when sources disagree

| Question | Sources | Rule |
|---|---|---|
| Did a security trade on date d? | bars, asset status, EDGAR filings | Bars only. An "active" asset whose bars ended more than 10 sessions before `data_end` is warning `stale_active`; EDGAR filings never create or remove bars |
| Are two records the same security? | fingerprint, cusip, asset id, name | Fingerprint only. Same cusip with different fingerprints and overlapping bar dates is error `cusip_conflict`. Different cusips with one fingerprint (cusip change on rename) are both kept in `identifiers` |
| Which company held ticker X on date d? | name-change actions, probe points | 7.3 |
| When did a security exit? | last bar, merger date, Form 25/15 | Last bar. Merger dates classify the exit (7.8); EDGAR Form 25/15 dates are a cross-check only (`exit_edgar_mismatch`, info, when outside +/- 30 days) |
| Which CIK? | listed tickers, 13F cusip map, FSDS names | 7.4 priority |
| Same event reported twice | corporate actions | 7.5 duplicate rule |
| Split in actions but no jump in vendor series, or the reverse | corporate actions, vendor `all` | Quality error (7.11 `split_missing`, `split_mismatch`); never silently resolved |

### 7.11 Data quality checks (fail loudly)

`run_quality` returns a list of results; any `error` raises `DataQualityError` and the dataset
version is not written. Universe-scoped checks use member sessions only.

| check | computation | severity and threshold |
|---|---|---|
| `calendar` | SPY sessions vs `app.services.market_calendar.is_trading_day` for every weekday 2016-01-04..`data_end` | error on any mismatch outside the allow-list {2018-12-05, 2025-01-09} (market closures not in `market_calendar.holidays`, assumption A7) |
| `coverage_13f` | per calendar quarter q from 2016Q1: reference set = cusips in `f13` for period q with `holders >= 10` whose 13F issuer name matches neither the fund pattern (7.4 rule 3) nor the non-common pattern (7.4 rule 4); covered = reference cusips found in `identifiers` (or mapped by `map_cusip_to_cik` to a CIK that a security has) with at least one bar in the last month of q; ratio covered/reference | error if any quarter < 0.90; warning < 0.95 |
| `coverage_dying` | same, restricted to reference cusips absent from `f13` in each of the next 4 quarters (names that disappeared) | error if pooled ratio over all quarters < 0.80 |
| `month_counts` | count of `operating`+`operating_no_cik` securities with a bar in month m | error if any month changes by more than 5% from the previous month |
| `gaps` | for each security-month in the universe, the longest run of sessions without a bar between `first_bar` and `last_bar` | warning per security with a run > 5; error if > 1% of universe security-months have a run > 5 |
| `ohlc` | `low <= min(open, close)`, `max(open, close) <= high`, `close > 0`, `volume >= 0` | error if violating bars > 0.01% of universe bars; warning otherwise with the list |
| `split_missing` | vendor jump `J_t = K_{t-1} / K_t` with `K = close_all / close_raw`; `abs(ln J_t) > ln 1.25` and no split in `adj_events` on t | error, any |
| `split_mismatch` | split with factor `S_t != 1` and `abs(ln(J_t x S_t)) > ln 1.05` | error, any |
| `dividend_mismatch` | per security-year: abs(TRI return - vendor `all` return) > 0.005 | error if > 5% of universe security-years |
| `unexplained_jump` | `abs(ln(C_t / C_{t-1})) > ln 2.5` with no split, reverse split or dividend > 10% of price on t | warning with count (real crashes trigger it) |
| `duplicate_identity` | two securities with equal fingerprint; or one cusip on two securities with overlapping bar ranges | error, any |
| `ticker_reuse` | symbols held by more than one security (reported list); hard-range overlaps | info list; error on `ticker_overlap` |
| `raw_bar_restated` | incremental fetch overlap (7.12) differs from stored raw bars | error, any |
| `exit_unknown_share` | `unknown` exits / all exits | warning if > 0.25; reported always |
| `ca_unmapped`, `cik_conflict`, `stale_active`, `merger_before_last_bar`, `exit_edgar_mismatch` | counts | info or warning as stated above |

### 7.12 Backfill: rate limiting, resumability, idempotence, incremental updates

- Client pacing: one request start at most every `60 / requests_per_minute` seconds
  (default 150, override `ALPACA_RESEARCH_RPM`; assumption A1). HTTP 429: wait `Retry-After`
  seconds if the header is present, else 1, 2, 4, 8, 16 seconds; after 5 retries raise
  `AlpacaRateLimited`. HTTP 5xx and transport errors: same backoff. Other 4xx: raise `AlpacaError`
  at once (bars 404/422 become `empty`, 7.1).
- Resumability: each probe (`probe/<symbol>@<asof>`), each vendor copy
  (`vendor_all/<security_id>`), each corporate-action quarter and the assets snapshot is a manifest
  key marked `done` only after its file is written. A re-run skips done keys. A run interrupted at
  any point and re-run produces the same files and the same dataset version as an uninterrupted run.
- Idempotence: files are written sorted by key columns with fixed dtypes; digests exclude
  `fetched_at`.
- Incremental mode (`--mode incremental --data-end D2`, previous `data_end` D1): refresh assets and
  corporate actions for quarters overlapping `[D1 - 30 days, D2]`; probe only new symbols and new
  corporate-action symbols; for each security with `last_bar >= D1 - 10 sessions` fetch raw bars
  from `D1 - 10 sessions` to D2 with its `(fetch_symbol, fetch_asof)` and merge: overlapping dates
  must be equal (prices to 1e-6 relative, volume exactly), else `RawBarRestated`; refetch the vendor
  copy in full only for securities with a corporate action in `(D1, D2]`. A second incremental run
  with no new data writes nothing and leaves the dataset version unchanged.
- Request budget estimate (first full build, at 150 requests per minute): about 33,600 asset probes,
  a few thousand corporate-action and 13F-derived probes, up to about 22,000 sweep probes, and one vendor-copy
  request per security with bars (estimate 15,000): roughly 70,000 requests, about 8 hours, so two
  or three resumed runs of the 350-minute Actions job. Multi-symbol bars requests do not reduce
  this because each daily history already fills most of a page.
- Where it runs: `.github/workflows/ml-foundation-backfill.yml` (manual dispatch; pulls
  `pit-store/foundation/` from S3, runs, pushes back), or the owner's machine. Never in the web
  process.

### 7.13 Reproducibility

`frame_digest(df)` = sha256 of `"|".join(f"{col}:{dtype}" for sorted columns except fetched_at)`
followed by `pd.util.hash_pandas_object(df[cols], index=False).values.tobytes()` after sorting rows
by the table's key columns. `dataset_version` = sha256 hex of the lines
`f"{relpath}\t{frame_digest}"` for `securities.parquet`, `identifiers.parquet`,
`ticker_ranges.parquet`, `adj_events.parquet`, `exits.parquet`, every `corp_actions/*.parquet`
and every `bars/raw/*.parquet`, sorted by path, plus `f"data_end\t{data_end}"` and
`f"schema\t{FOUNDATION_SCHEMA_VERSION}"`, joined with `"\n"`. It is written to
`versions/<dataset_version>.json`, recorded in every panel meta, every trial record (8.8) and the
published status record (8.12). The vendor copy and QC files are excluded.

## 8. Phase 2: evaluation harness

### 8.1 Label

Horizon `h = 20` sessions, execution lag 1 session, fill at the close.

For a row (signal date t, security s) where s is a universe member on t and has a bar on t:

- Entry session `e` = next session after t. If s has no bar on `e`, the order is not filled: label
  `0.0` (capital stays in cash) and `entry_filled = False`. No row is removed.
- End session `x` = the session 20 sessions after `e`. If `x > data_end`: label `NaN` (window not
  closed; these rows are only at the end of the data).
- If s has a bar on or before `x` with no exit in `(e, x]`: label `ln(TRI_y / TRI_e)` where `y` is
  the last bar of s on or before `x` (a halt uses the last available bar).
- If s exits inside the window (`e <= L < x` and `exit_date <= x`): label
  `ln(TRI_L / TRI_e) + ln(exit_value / C_L)`. The proceeds are held as cash until `x`.
- If s stops trading inside the window but has no exit row (still within 10 sessions of
  `data_end`): label `NaN`.

`convention="conservative"` uses `exit_value_conservative`. IC uses the log label; portfolio
returns use `expm1(label)`.

Choice of fill at close t+1 rather than open t+1: the SIP daily close is the closing-auction print
for listed names and the most reliable consolidated price in daily bars, and spreads at the close
are narrower than at the open; a one-session delay fully separates the fill from the close that the
signal uses. The cost is one session of signal decay, which matters most for short-term reversal;
the reversal baseline (8.7) is measured under the same delay, so the comparison is fair.

### 8.2 Panel and outlier handling

Rows: every (t, security) with universe membership and a bar on t. Features: the existing 25 OHLCV
features from `ml.gate_pipeline.compute_features`, computed with `close = TRI` and raw volume,
keyed by `security_id` (its built-in `target_h20` column is dropped). Note: `amihud_20d` and
`dollar_volume_z60` use `TRI x volume`, which differs from traded dollars by the cumulative dividend
yield since the first bar; kept unchanged in Phase 2 so that differences from Phase 11 come from data
and evaluation, not features.

Outliers:

- No row is removed or altered because of its label, in training or evaluation.
  `ml.phase9_ic.clean_panel` is not called anywhere in `ml.eval`.
- Features are winsorised per date at the 1st and 99th percentile across that date's rows
  (`ml.pit_features.winsorize_by_date`, q = 0.01). This uses only same-date data.
- The training target is the label clipped per date to that date's 1st and 99th percentile, using
  training rows only (all realised before the test window starts). Rows are kept.
- Evaluation (IC, backtest) always uses the unclipped label.

### 8.3 Walk-forward

Expanding window as today (`train_min=756`, `test_days=63`, `step=63`, `embargo=5`,
`train_every=5`), with the purge gap widened for the execution lag: a training row on t uses
prices up to `t + 1 + 20`, so `train_end = test_start - 1 - (20 + 1 + 5)`. Implemented by calling
`ml.phase9_ic.generate_folds(n, 756, 63, 63, horizon=21, embargo=5)`. Example: with 1,000 sessions
the first fold is `train_end=729, test_start=756, test_end=818` and there are 3 folds.

### 8.4 Seeds

Seeds are fixed in the pre-registration: `(42, 1, 7, 13, 99)`. For each fold, one LightGBM
(`ml.gate_pipeline.LGBM_PARAMS`) is fitted per seed on the same rows; the prediction judged by the
gate is the mean of the five raw predictions. Per-seed predictions are kept to measure stability
(gate G9). Fold-offset re-runs (21, 42 sessions) are reported, not gated.

### 8.5 Cost model

Per name and rebalance, cost as a fraction of capital for a weight change `dw`:

```
cost = |dw| x (fee_bps + half_spread_bps + impact_bps) / 1e4
half_spread_bps = clip(0.5 x S x 1e4, 1.0, 200.0)
impact_bps     = 1e4 x k x sigma_daily x sqrt(|dw| x AUM / adv_usd)
```

- `S`: Abdi-Ranaldo (2017) close-high-low spread estimate on split-adjusted prices (7.7) over the 63
  sessions ending t: `eta_u = (ln H_u + ln L_u) / 2`, `c_u = ln C_u`,
  `S = sqrt(max(0, 4 x mean_{u=t-62..t-1} (c_u - eta_u)(c_u - eta_{u+1})))`, requiring at least 21
  pairs; otherwise the cross-sectional median of `half_spread_bps` on t.
- `sigma_daily`: standard deviation of daily log TRI returns over 63 sessions ending t (at least 40);
  otherwise the cross-sectional median.
- `adv_usd`: `med_dv` (7.9) computed on t.
- Pre-registered parameters: `fee_bps = 1.0`, `k = 1.0`, `AUM = 1,000,000` USD (reported also at
  10,000,000).

Inputs use data up to t only. The Abdi-Ranaldo estimator and the square-root impact law are not in
the literature report; they are standard and must be checked against their sources before the
pre-registration is frozen (assumption A9).

Check values: H = 101, L = 99, closes alternating 101 and 99 over 63 sessions give `S = 0.0200007`
and `half_spread_bps = 100.003`; constant close `sqrt(101 x 99)` gives `S = 0`. With
`sigma_daily = 0.02`, `|dw| x AUM = 50,000`, `adv_usd = 5,000,000`, `k = 1`: impact 20.0 bps.

### 8.6 Backtest

- Rebalance dates: test dates `[offset::20]`, for every `offset` in 0..19 (20 runs reuse the same
  predictions). Gate metrics aggregate over offsets: means for return and Sharpe, medians for
  drawdown, concentration and DSR.
- Strategy: long-only top 20 by prediction at t, equal weight, sector cap 25% (sector from SIC via
  `sector_from_sic`, `Unknown` without CIK). No Phase 5 frequency or consecutive-hold rules.
  Unfilled names earn 0 for the period and their weight is cash.
- Benchmark: equal-weight universe (all members with a bar on t), same costs, same rules otherwise.
- Turnover: drifted weights. After a period with simple returns `R_i`,
  `w_drift_i = w_i (1 + R_i) / sum_j w_j (1 + R_j)` (cash included with `R = 0`); traded per name
  `|w_new_i - w_drift_i|`. First rebalance: `dw = w_new`.
- Per period: gross `sum w_i R_i`, net = gross - sum of costs (8.5). Active = strategy net -
  benchmark net.
- Metrics per offset: annualised mean `x 252/20`, Sharpe `mean / sd x sqrt(252/20)`, max drawdown of
  the compounded net equity, per-symbol and per-sector share of gross contribution.

Check values (top 1 of 3 names, horizon 2, constant 10 bps, two periods with returns A +10%, B 0, C
-5%, then A 0, B +20%, C 0): strategy net 0.099 then 0.198; equal-weight net 0.0156667 then
0.0666120 with second-period turnover 0.0546448; active 0.0833333 then 0.1313880.

### 8.7 Baseline suite

Every report shows these next to the model, computed on the same rows, labels, costs and offsets:

| name | prediction at t |
|---|---|
| `random` | uniform random per row, `numpy.random.default_rng(seed)` with seeds from the pre-registration, averaged like the model |
| `mom_12_1` | feature `mom_12_1` = `ln TRI_{t-21} - ln TRI_{t-252}` |
| `st_reversal_20d` | `-momentum_20d` = `-(ln TRI_t - ln TRI_{t-20})` |
| `ew_universe` | the benchmark itself (active return 0 by definition; IC not defined) |

Baselines are registered with `kind="baseline"` and do not count as trials.

### 8.8 Trial registry and multiple testing

- A trial is one model configuration: model family and hyperparameters, feature list, target
  transform, label convention, universe version, dataset version, cost parameters.
  `trial_id` = first 16 hex of sha256 of the canonical JSON (`sort_keys=True`,
  separators `(",", ":")`) of that configuration. Seeds are fixed by the pre-registration and are
  not part of the configuration.
- Storage: one JSON file per trial, `<PitStore root>/trials/<trial_id>.json`, written atomically,
  mirrored to S3 with `PitStore.push("trials")`. The harness writes the record with
  `status="started"` before any model is fitted, so a run that crashes or is abandoned still counts.
  Completion adds the result and `status="completed"`.
- Count: `n_trials = historical_offset + number of distinct model trial ids`. `historical_offset =
  40`, the cumulative count stated in `docs/ML_PHASE11_GATE_REPORT.md:70` (assumption A10).
- Haircut: deflated Sharpe ratio (Bailey and Lopez de Prado 2014) of the per-period net active
  returns, `ml.gate_stats.deflated_sharpe(returns, n_trials, sr_var_trials)`, with `sr_var_trials`
  the variance of the per-period active Sharpe over completed model trials (default `1/T` when
  fewer than 2). The literature report saw this paper only as a search snippet [SNIPPET]; the
  implementation exists and was used in Phase 11 as a reported statistic.
- Already implemented and reused: `gate_stats.deflated_sharpe`, `gate_stats.holm` (Holm 1979),
  `gate_stats.one_sided_p`, `gate_stats.residual_ic` (FF5 residual IC);
  `app.services.backtesting.robustness.pbo_cscv` (probability of backtest overfitting by CSCV,
  Bailey, Borwein, Lopez de Prado, Zhu 2017, read in full by the literature report) and a second
  `deflated_sharpe` there. PBO across all completed trials of a pre-registration is reported, not
  gated. Harvey, Liu and Zhu (2016) motivate the t >= 3.0 hurdle in G2.

### 8.9 Pre-registration

File `backend/ml/eval/prereg/gate_v3.json`, committed by the owner after the Phase 1 dataset exists
and before any new model runs. Content (all keys required):

```json
{
  "prereg_id": "gate-v3",
  "dataset_version": "<64 hex, from the Phase 1 build>",
  "universe_rule": {"top_n": 1000, "lookback": 63, "min_periods": 50, "min_price": 3.0, "min_history": 252},
  "label": {"horizon": 20, "execution_lag": 1, "fill": "close", "conservative_exit_return": -0.30},
  "walk_forward": {"train_min": 756, "test_days": 63, "step": 63, "embargo": 5, "train_every": 5, "fold_offset": 0},
  "seeds": [42, 1, 7, 13, 99],
  "portfolio": {"top_k": 20, "max_sector_weight": 0.25, "offsets": 20},
  "costs": {"fee_bps": 1.0, "half_spread_floor_bps": 1.0, "half_spread_cap_bps": 200.0, "impact_k": 1.0, "aum_usd": 1000000, "window": 63},
  "trials": {"historical_offset": 40},
  "gates": {
    "ic_mean_min": 0.02, "ic_tstat_min": 3.0, "ic_positive_years_min": 0.70,
    "dsr_min": 0.95, "maxdd_slack": 0.05, "seed_ic_ratio_min": 0.5,
    "max_symbol_contribution": 0.20, "max_sector_contribution": 0.35
  }
}
```

Enforcement:

- The harness refuses to run (`DatasetMismatch`) unless the dataset's version equals
  `dataset_version`.
- The first model trial registered under a `prereg_id` pins the file's sha256 in its record. A
  later run whose file sha256 differs raises `PreregistrationChanged`. Changing the gate means a new
  file with a new `prereg_id`; the trial count is global, so a new pre-registration does not reset
  it.

### 8.10 Gate v3 (all checks required, no counting rule)

| id | check | computed on |
|---|---|---|
| G1 `ic_mean` | mean daily Spearman IC of seed-averaged predictions vs label >= 0.02 | all test dates |
| G2 `ic_tstat` | `nonoverlap_tstat(ic, 20)` >= 3.0 | every 20th date |
| G3 `ic_positive_years` | share of calendar years (with >= 120 IC dates) whose mean IC > 0 >= 0.70 | |
| G4 `net_active_return` | mean over offsets of annualised net active return > 0 | primary label |
| G5 `deflated_sharpe` | median over offsets of DSR of per-period net active returns >= 0.95, `n_trials` from 8.8 | |
| G6 `beats_baselines_return` | G4's metric > the same metric of `random`, `mom_12_1`, `st_reversal_20d` | |
| G7 `beats_baselines_ic` | G1's metric > the IC of `random`, `mom_12_1`, `st_reversal_20d` | |
| G8 `drawdown` | median over offsets of abs(max drawdown, net) <= median abs(max drawdown) of `ew_universe` + 0.05 | |
| G9 `seed_stability` | every single-seed IC > 0 and min single-seed IC >= 0.5 x G1's metric | |
| G10 `concentration` | median over offsets of max symbol share <= 0.20 and max sector share <= 0.35; fails if total gross contribution <= 0 | |
| G11 `delisting_sensitivity` | G4 recomputed with `convention="conservative"` (strategy and benchmark) > 0 | |

Verdict `READY` only if all 11 pass. The benchmark is the equal-weight universe, not SPY: the ranker
selects from that universe, and SPY (cap-weighted) mixes a size bet into the comparison. SPY
statistics stay in the report.

### 8.11 One promotion authority

Authority: the gate verdict written by the harness into
`backend/app/services/ml_promotion_status.json` (`research_candidate`), read by
`app.services.model_status`. Exact changes:

1. `infra/lambdas/ml_auto_promote/handler.py`: delete `DA_THRESHOLD`, `IC_THRESHOLD`,
   `CF_ACCOUNT_ID`, `CF_KV_NAMESPACE_ID`, `CF_API_TOKEN`, `HORIZONS` and `_kv_put`. The handler still
   fetches artifacts and computes `avg_da`, `avg_ic`, then always posts `promotion_status="staging"`
   and returns `{"promoted": False, "staged": True, "version", "avg_da", "avg_ic"}`. No Cloudflare
   KV write. Docstring states that production promotion is decided only by the gate verdict.
2. `backend/app/api/ml_runs.py`: `PromoteRunRequest.promotion_status` default becomes `"staging"`;
   `promote_run_model` returns HTTP 409 with detail `"production promotion is decided by the gate
   verdict in ml_promotion_status.json, not by this endpoint"` when `promotion_status !=
   "staging"`, before touching the database.
3. `infra/ml-pipeline-stack.yaml` (`AutoPromoteLambda`): remove the environment variables
   `PROMOTE_DA_THRESHOLD`, `PROMOTE_IC_THRESHOLD`, `CF_ACCOUNT_ID`, `CF_KV_NAMESPACE_ID`,
   `CF_API_TOKEN`. Applying the stack is an owner step; the code change alone already removes the
   behaviour, because `ml-lambda-deploy.yml` deploys the handler on push to `main`.
4. `infra/lambdas/tests/test_auto_promote.py`: replace the promotion tests with
   `test_never_promotes_to_production`; add `pytest infra/lambdas/tests` to
   `.github/workflows/ml-tests.yml` (today no workflow runs these tests, and they already disagree
   with the handler, see section 14).

Alternative considered: make the Lambda read the verdict from the API. Rejected: the Lambda only
sees LSTM training runs, which are never evaluated by the gate, so it would always read "not ready";
a network call that can only return one answer adds a failure mode and nothing else.

Residual: the admin endpoint `POST /internal/ml/models/versions/{version}/promote` can still label a
registry row "production". That label does not drive serving (serving reads
`ml_promotion_status.json`); whether to block it too is owner decision O6.

### 8.12 Status record

The harness publishes through `ml.gate_pipeline.publish` with: `gate_version "v3"`, `prereg_id`,
`prereg_sha256`, `dataset_version`, `universe_version`, `trial_id`, `n_trials`,
`gates_total 11`, `gates_required 11`, `gates_passed`, `verdict` (`READY` or `NOT_READY`),
`robust` (= verdict is READY), `robustness: {"min_gates": gates_passed, "method": "5-seed mean,
20 rebalance offsets"}`, `deployed false`, `scorecard`, `baselines` (their G1/G4 metrics). The
existing `model_status.ranker_servable()` reads these fields unchanged.

## 9. Decisions

| Decision | Alternative considered | Reason |
|---|---|---|
| Identity = fingerprint of first 20 raw bars | Alpaca asset id; cusip; CIK | Asset id is missing for delisted names not in the inactive list (6 of the 7 verified names); cusips change on renames; CIK is per issuer, not per share class, and missing for FDIC filers. The fingerprint exists for every security with bars and is deterministic |
| Store raw + corporate actions; derive TRI point in time | Store `all` | 7.6 |
| Keep vendor `all` copy for checks only | No vendor copy | Only independent way to catch splits missing from corporate actions before 2020 |
| Non-SEC filers kept (`operating_no_cik`) | Require CIK as Phase 11 did | Bank failures (FRC) would vanish |
| Add 13F cusips mapped by OpenFIGI as a probe source | Only the four named sources; brute-force probing of short symbols; EDGAR Financial Statement and Notes `txt` tables for `dei:TradingSymbol` | The four sources miss names that Alpaca serves (six of the seven verified names are not in the inactive list and need a corporate action to be found); brute force over 4-letter symbols is about 475,000 requests; the Notes data sets are hundreds of MB per quarter and cover SEC filers only. OpenFIGI is one batched API with a key the repo already has |
| Failure exit at last traded price, -30% reported and gated in G11 | Shumway -30% as primary | Owner instruction for primary; G11 prevents a result that only works with the optimistic convention |
| Fill at close t+1 | Open t+1 | 8.1 |
| Equal-weight universe benchmark | SPY | 8.10 |
| All 11 checks required | 8 of 10 | Phase 10 showed 8/10 reachable without forecasting signal |
| Seed mean as the unit | Best seed or primary seed | Defect 5 |
| One file per trial, started-before-run | Rows in `ml_experiments` via API | Works offline and in tests; S3 mirror gives one shared count; `ml_experiments` recording continues unchanged |
| 20 rebalance offsets | Offset 0 only | Removes an arbitrary choice that moves Sharpe and drawdown |
| Lambda staging-only + API 409 | Lambda reads verdict | 8.11 |

## 10. Open owner decisions

- O1 Licence: whether Alpaca's market data terms (free plan) allow (a) bulk storage of SIP history
  for research, (b) training models on it, (c) displaying derived scores publicly. The owner will
  ask Alpaca. Nothing in Phases 1-2 displays anything.
- O2 Pre-2016 history: whether to buy survivorship-free history before 2016 (for example Sharadar,
  EODHD, Norgate; literature report 04). Without it the out-of-sample period is about 2020-02 to
  2026-10 (about 84 non-overlapping 20-session periods), which limits the power of G2.
- O3 Gate thresholds and cost parameters in `gate_v3.json` (AUM, `k`, the 0.02/3.0/0.95 levels):
  owner signs them before the file is committed.
- O4 Conservative exit return (-30%).
- O5 Whether to delete existing Cloudflare KV keys `model:lstm_h1:production` and
  `model:lstm_h7:production` (written by the old Lambda; read by `workers/ml-inference`).
- O6 Whether to block "production" on the admin registry endpoint too.
- O7 Where the backfill runs (Actions with existing `ALPACA_*` secrets, or the owner's machine).
- O8 Whether to use OpenFIGI (source 5 in 7.1) with the existing `OPENFIGI_API_KEY`; its terms of
  use need the owner's reading. Without it, delisted names found only through 13F are missing and
  AC1 may fail for FRC.

## 11. Risks

- R1 Discovery gaps: a delisted name that is in neither assets list, nor any corporate action, nor
  the existing universe, and not caught by sweeps, is missing. Measured by `coverage_13f` and
  `coverage_dying`; the remaining bias is reported, not eliminated.
- R2 Corporate actions before 2020 may be incomplete (not verified). Missing splits are caught by
  `split_missing`; missing dividends understate TRI and are bounded by `dividend_mismatch`.
- R3 Rate limits unknown; the run may take longer than estimated. Resumability makes this a time
  cost only.
- R4 Name-based CIK matching can mis-link; misses fall to `operating_no_cik` (still in the universe,
  sector `Unknown`).
- R5 Short history: 2016 start means fewer folds and less power; a real signal may fail G2.
- R6 The `unknown` exit class may be large (FRC-like cases); the last-price convention is optimistic
  for failures; G11 guards the conclusion.
- R7 Hand-built fixtures could encode a wrong response shape until the owner records real ones
  (plan Task 3).
- R8 Licence (O1) could forbid public display of anything trained on this data; it does not block
  research.
- R9 Ticker ranges inferred by the midpoint rule can be wrong for display; bars are unaffected
  (7.3).

## 12. Acceptance criteria

Phase 1, computed by `python -m ml.foundation.acceptance --root <store> --data-end 2026-11-30`
(prints each check with its value, exits non-zero on any failure) plus the unit tests:

- AC1 For each of TWTR, FRC, SIVB, ATVI, SPLK, VMW, XLNX there is exactly one security whose
  `fetch_symbol` or ticker ranges contain that symbol and whose `last_bar` is 2022-10-27,
  2023-04-28, 2023-03-09, 2023-10-13, 2024-03-15, 2023-11-21, 2022-02-11 respectively.
- AC2 `exits`: TWTR `cash_merger`, `exit_value = 54.20`, `exit_date = 2022-10-28`; ATVI
  `cash_merger`, `exit_value = 95.00`; FRC `exit_type` in {`failure`, `unknown`},
  `exit_value = 3.51`, `exit_value_conservative = 2.457`.
- AC3 Ticker reuse: FB maps to exactly 2 securities with non-overlapping ranges; the probe
  `(FB, 2021-06-01)` and the probe `(META, none)` resolve to the same security, and the probe
  `(FB, none)` to the other. BBBY maps to at least 2 securities, one with `last_bar = 2023-05-02`
  and raw close 0.0751 on that date.
- AC4 Split: NVDA TRI return on 2024-06-10 equals 0.0074615 within 1e-6; `split_missing` and
  `split_mismatch` report zero errors.
- AC5 Universe has exactly 1,000 members at every formation date from 2016-12-30 to the last one.
- AC6 Universe membership contains TWTR's security for formation 2022-05-31, SIVB's and FRC's for
  2023-02-28, ATVI's and VMW's for 2023-05-31, SPLK's for 2023-11-30, XLNX's for 2021-05-28
  (assumption A8: all were top-1,000 by dollar volume then).
- AC7 Universe at formation 2019-05-31 contains at least 150 securities whose `last_bar` is before
  2026-06-01 (Phase 11's survivor-only data had 0 to 6 per year; assumption A8 explains 150).
- AC8 `coverage_13f` >= 0.90 for every quarter 2016Q1 to the last full quarter;
  `coverage_dying` >= 0.80 pooled.
- AC9 `run_quality` returns no `error`.
- AC10 Determinism: rebuilding all derived tables from the stored raw files yields the same
  `dataset_version` (unit test on fixtures; owner repeats once on the real store).
- AC11 Incremental idempotence: an incremental run with the same `data_end` writes no bar files and
  returns the same `dataset_version` (unit test; owner repeats once).
- AC12 Interruption: a fixture backfill stopped after N requests and resumed produces the same
  `dataset_version` as an uninterrupted run (unit test).
- AC13 `grep -rn "ml.foundation\|ml.eval" backend/app` returns nothing (test).

Phase 2, computed by unit tests and by the owner run (plan Task 17):

- AC14 No label filtering: a fixture row with label `ln 6 = 1.791759` is present in the evaluation
  panel; the panel row count equals the count of (member, bar on t) pairs; `NaN` labels occur only
  where the window end is after `data_end` or an exit is pending.
- AC15 Next-session: label for a TRI growing 1% per session equals `20 x ln 1.01 = 0.1990066`
  (entry t+1, not t); fold gap is 26 sessions (fold example in 8.3).
- AC16 Delisting in the label: a cash merger at 55 after a flat 50 TRI gives `ln 1.1 = 0.0953102`;
  the conservative unknown convention gives `ln 0.7 = -0.3566749`; a security without a bar on the
  entry session gets label 0 and `entry_filled = False`.
- AC17 Costs and backtest reproduce the check values in 8.5 and 8.6.
- AC18 Every report contains the 4-row baseline table and per-seed ICs.
- AC19 Registry: a trial record exists with `status="started"` when a fit raises; identical
  configurations count once; `n_trials = 40 + distinct model trials`; baselines do not count.
- AC20 Pre-registration: the harness raises `DatasetMismatch` for a wrong dataset version and
  `PreregistrationChanged` after the file is edited.
- AC21 Promotion: the Lambda handler never posts `production` and never calls Cloudflare; the API
  returns 409 for `promotion_status="production"`; `pytest infra/lambdas/tests` runs in
  `ml-tests.yml`.
- AC22 Owner run: `gate_v3.json` committed with the real `dataset_version` before the first model
  trial; baselines and the incumbent `pit_ohlcv` configuration evaluated; the status record
  published with `gate_version "v3"`, whatever the verdict.

## 13. Assumptions to verify

- A1 Alpaca market data rate limit for this account is at least 150 requests per minute (the
  client default). Owner measures from response headers during fixture recording (plan Task 3).
- A2 `/v1/corporate-actions` also returns `reverse_splits`, `stock_mergers`,
  `stock_and_cash_mergers`, `name_changes`, `worthless_removals` with the field names in 6.2.
  Verified in Task 3; 7.5 lists the degradation if not.
- A3 A calendar-quarter window is accepted by `/v1/corporate-actions` without symbols.
- A4 Bars for an unknown symbol return HTTP 404 or 422 (or 200 with no bars).
- A5 `asof` resolves through renames for all symbols as it does for FB/Meta and BBBY.
- A6 `cash_dividends.rate` is per share outstanding on the ex-date.
- A7 NYSE was closed on 2018-12-05 and 2025-01-09, and `market_calendar.holidays` does not list
  those days (it does not, by reading the code).
- A8 TWTR, SIVB, FRC, ATVI, VMW, SPLK, XLNX were each in the top 1,000 by 63-day median dollar
  volume at the formation dates in AC6; at least 150 of the 2019-05-31 top 1,000 stopped trading
  before 2026-06-01 (about 3% a year of large names leave through mergers and failures over 7 years).
  If the real build shows fewer, the owner checks AC7 against `coverage_dying` before changing it.
- A9 Abdi-Ranaldo estimator and square-root impact formulas as written in 8.5 match their sources.
- A10 40 is the right historical trial count (it excludes Phases 3-8, whose documents are not in the
  repo). The owner may raise it; raising it only makes G5 stricter.
- A11 The 13F data sets already in the PIT store (Phase 11) cover 2016Q1 onward.
- A12 OpenFIGI v3 mapping accepts 100 jobs per request with an API key, at about 25 requests per 6
  seconds, and returns a ticker for cusips of delisted securities. Unverified; the client paces to
  20 requests per 6 seconds and treats a cusip with no result as unmapped.
- A13 Each of the seven verified delisted symbols is proposed by at least one source (a corporate
  action, the inactive list, or a 13F cusip mapped to that symbol). The owner verified that the
  bars exist, not how the symbols would be discovered. AC1 measures this.

## 14. Existing code that contradicts the verified facts

- `backend/app/services/alpaca_client.py:7` says "No rate limit on historical data (free tier)".
  Alpaca rate limits are not verified; the research client paces and retries.
- `alpaca_client.get_daily_history_sip` (`:288`) has no `asof` parameter. For reused tickers it
  returns the current owner (FB returns the ETF). It is used by
  `app/services/backtesting/data.py:147` and `app/services/valuation/data.py:95`, so a user backtest
  on a historical window for a reused ticker gets the wrong company's prices.
- `alpaca_client._data_get` (`:77`) returns `None` for every non-200 response, including 429, so a
  rate-limited request looks like "no data". The research client does not reuse it.
- `infra/ml-pipeline-stack.yaml:491-492` sets `PROMOTE_DA_THRESHOLD: '0.54'` and
  `PROMOTE_IC_THRESHOLD: '0.05'` for the Lambda, while `handler.py:21-22` defaults to 0.51 and
  -0.05. The deployed thresholds depend on which configuration the live function has; the repo
  cannot show it. `infra/lambdas/tests/test_auto_promote.py` expects KV writes for `lstm_h30`
  (`HORIZONS` is `[1, 7]`) and a 0.54 boundary, so those tests fail against the handler; no workflow
  runs them.
- `docs/ML_PIT_FEATURES.md` section 3 says delisted names need a licensed source such as CRSP; Alpaca
  SIP covers delisted names from 2016 (owner verified).
- `backend/app/api/forecast.py:8,60` and `deploy/EC2_DEPLOYMENT_GUIDE.md:11` describe a 2-vCPU or
  t3.small host; `docker-compose.prod.yml:102` and the owner say t3.xlarge.
