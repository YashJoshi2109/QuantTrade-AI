# Phase 11: point-in-time SEC features, PIT universe, gate ops

Status: research only. The served model is unchanged and `/api/v1/predictions`
stays `not_ready`. No variant below passes the pre-registered gate.

## 1. Offline PIT store and backfill

Nothing here writes to the production database. Data lives in a parquet store
(`ml/pit_store.py`, default `backend/ml/data_cache/pit_store`, not in git),
mirrored to `s3://quanttrade-ml-artifacts-208638972407/pit-store/` with
`python -m ml.pit_backfill push --sub <dir>`.

Every SEC request goes through `app.services.public_data.http.LiveFetcher`:
the declared User-Agent (`EDGAR_USER_AGENT` setting), the shared EDGAR throttle
(`COPILOT_EDGAR_MIN_INTERVAL_S`, default 0.12 s, so at most about 8 requests a
second, with back-off on 403/429/503) and the disk cache. Each source period is one
resumable unit in `_manifest/<dataset>.json`. Re-running a command skips the units
that are already done.

```bash
cd backend
R=ml/data_cache/pit_store
python -m ml.pit_backfill fsds   --root $R --start 2009q1 --end 2026q1   # Financial Statement Data Sets
python -m ml.pit_backfill form4  --root $R --start 2009q1 --end 2026q1   # Insider Transactions Data Sets
python -m ml.pit_backfill f13    --root $R --start 2013q1 --end 2026q1   # Form 13F data sets
python -m ml.pit_backfill prices --root $R                               # yfinance, SEC-listed tickers
COPILOT_EDGAR_MIN_INTERVAL_S=0.15 python -m ml.pit_backfill lang --root $R --workers 4 \
    --tickers-file $R/lang_top300_2012_2014.txt                          # Lazy Prices (EDGAR documents)
python -m ml.pit_backfill status --root $R
python -m ml.pit_panel --root $R --top-n 1000                            # versioned panel
```

Measured 2026-11-28 on a 10-core laptop with a home connection:

| Dataset | Units | Download | Parquet | Rows | Wall time |
|---|---|---|---|---|---|
| FSDS 2009q1–2026q1 | 69 quarters | 5.6 GB ZIP | 237 MB | 18.6 M facts (feature tags, no segments) | 10.4 min |
| Insider data sets 2009q1–2026q1 | 69 quarters | 0.74 GB | 104 MB | 5.3 M Form 4 lines | 2.0 min |
| Form 13F data sets 2013q2–2026 | 54 windows | 3.1 GB | 21 MB | 1.0 M CUSIP x period rows | 7 min |
| Prices (yfinance) | 7,184 tickers | n/a | 560 MB | 17.5 M bars | 13 min |
| Lazy Prices, top 300 names | ~70 filings per name | ~1 MB per document, not kept | <1 MB | 1 row per filing | ~1 to 3 min per name with 4 workers |
| PIT panel, top 1,000 monthly | 2011-01 to 2026-10 | n/a | ~600 MB | 4.0 M rows, 2,075 names | 2.7 min, 3.9 GB RAM |

FSDS has XBRL facts from 2009q2 for large filers and from 2011 for all filers.
2009q1 has no facts, so in practice the fundamental features start in 2010 or 2011.

## 2. Point-in-time rules (`ml/pit_features.py`)

A feature on trading day `t` may use a record only if
`available_at <= 09:30 ET on t`. The return target runs from the close of `t`
to the close of `t+20`.

| Source | `available_at` |
|---|---|
| FSDS facts | EDGAR acceptance time of the filing that reported them (`sub.accepted`, ET to UTC). A restatement is a new filing with its own acceptance time, so it is never back-filled. |
| Form 4 | filing date 18:00 ET (the data set has no acceptance time) |
| 13F | report period end + 45 days at 18:00 ET. Only original 13F-HR reports filed by that deadline are counted. |
| Lazy Prices | EDGAR acceptance time of the 10-K or 10-Q |

Features:

- **SUE.** Seasonal random walk: (EPS_q - EPS_{q-4}) / std of the last 8 such changes. At least 4 changes are needed, the scale has a 1-cent floor and the result is capped at ±20. Q4 = annual minus 9-month YTD. EPS falls back to NI / weighted shares.
- **SUE x recency.** `sue_x_recency = sue * exp(-days_since_earn/30)`. `days_since_earn` is the filing-recency feature, counted from the acceptance time of the last 10-K or 10-Q.
- **Accruals.** Accruals are (NI_ttm - CFO_ttm) / average assets. `cfo_to_assets` is the cash-flow-versus-earnings counterpart.
- **Gross profitability.** GP / assets.
- **Asset growth.** One-year change in total assets.
- **Value.** E/P, B/P and FCF/EV use the as-traded price on `t` (split-unadjusted close) times shares outstanding. Each also has a percentile rank within its SIC sector on the same date (`*_sr`).
- **Insiders.** `ins_net_90d` = open-market buys minus sells over 90 days, divided by market cap. It uses codes P and S on non-derivative shares from Forms 4 and 4/A. Rule 10b5-1 trades are excluded: the AFF10B5ONE checkbox since 2023, and any footnote or remark that mentions 10b5-1 before that. `ins_cluster_buy` = at least 3 distinct buyers in 90 days.
- **13F.** `breadth_chg` = change in the fraction of 13F filers that hold the stock (Chen, Hong and Stein). The CUSIP is mapped to a CIK by exact normalized issuer name, using every name in FSDS plus the SEC titles.
- **Lazy Prices.** `lazy_sim_10k` and `lazy_sim_10q` = cosine similarity of the filing to the previous 10-K, or to the 10-Q of the same quarter a year earlier. Term-frequency vectors come from `filing_language.tf_vector`.

FINRA data is not used because its licence does not allow it.

`tests/ml/test_pit_features.py` checks the following:

- A query before the first filing returns nothing.
- An after-close filing becomes visible on the next day only.
- A restatement becomes visible only after it is filed.
- Removing every record published after T leaves all features on dates up to T unchanged.
- The insider, 13F and Lazy Prices cutoffs hold.
- The universe uses only past dollar volume.

## 3. Universe and survivorship

Each month the universe is the top 1,000 names by 63-day median dollar volume, with price of at
least $3 and at least one year of history. Only operating companies that filed a 10-K, 10-Q,
20-F or 40-F are included. Commodity trusts and UITs (SIC 6221 and 6726) are excluded. There is
one ticker per CIK, the primary share class. Membership is formed on the last trading day of the
month and applies to the next month.

**Delisted names are not covered.** Free price data (yfinance) only has tickers
that are listed today. The panel's `coverage` report counts, per year, the 10-K
filers that later stopped filing: these are delisted, acquired or bankrupt companies.
Between 400 and 780 filers stop each year, and 0 to 6 of them have prices. The universe is
therefore survivor-biased, more so in earlier years. This inflates long-only backtest
returns and probably the IC too. A licensed survivorship-free price source (CRSP, or the
delisted history of a paid vendor) is required before any result can be trusted for
deployment. Sector (SIC) and ticker-to-CIK mappings are also taken as of today.

## 4. Gate results

See section 6 (filled from `ml/checkpoints/artifacts/phase11/*/gate_report.md`).

## 5. MLOps

- `ml_experiments`, `ml_shadow_scores` and `ml_shadow_ic` are new tables (`app/models/ml_experiment.py`). They are created by `Base.metadata.create_all` and by `scripts/create_ml_experiments_tables.py`, which is idempotent and supports `--drop`.
- `ml/experiments.py` records each gate run: panel sha256, features, seeds, gate vector per variant, metrics and robustness. It writes `experiment.json` and, when the matching variable is set:
  - `s3://…/experiments/<id>.json` when `ML_TRACK_S3=1`
  - the table directly when `ML_TRACK_DB=1`
  - the table through `POST /api/v1/internal/ml/experiments` when `ML_TRACK_API` is set (callback secret).
- Versioned panels are stored as `panels/<date>-<sha256[:12]>/` with `panel.parquet`, `meta.json`, `spy.parquet`, `sectors.json`, `ff5_daily.parquet` and `live.parquet`. They are pushed and pulled with `PitStore.push` / `PitStore.pull`.
- `.github/workflows/ml-gate-weekly.yml` runs every Sunday on a fixed small panel. The panel id and sha256 are pinned, and the run checks the invariants:
  - placebo IC is about 0
  - there are 10 gate checks
  - there is no READY without robustness.

  Manual dispatch with `mode=full` runs a full panel with 5 seeds x 3 offsets. A model that fails the gate does not fail CI.
- `ml/shadow_scorer.py` and `.github/workflows/ml-shadow-score.yml` score the best candidate daily and compute its realized 20-day IC once each window closes. The workflow is off until `vars.ML_SHADOW_ENABLED == 'true'`, because the open-quarter filings feed is not automated yet.
- `/mlops` shows gate experiments with their gate vectors, and the live IC chart, in a component shared by desktop and mobile (`components/mlops/GateExperimentsPanels.tsx`). `GET /api/v1/mlops/status` now has `experiments` and `shadow` sections.
- `/predictions` is unchanged: it serves `not_ready` until a model is READY, robust and deployed.
