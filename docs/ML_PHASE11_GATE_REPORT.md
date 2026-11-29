# ML gate report (phase11_pit)

Generated 2026-11-28T19:12:47 · source `pit` · 2075 symbols · 2011-01-03 → 2026-10-29 · 3978799 rows · OHLCV sha256 4374641387bf06f5

Walk-forward: expanding, purged (20d) + embargo (5d), train ≥ 756d, test 63d. Portfolio `phase5`, top-20 long-only, 15 bps/side. Gate thresholds unchanged from Phase 7 (8/10 required). 6 variants tested.

## Variants (primary run)

| Variant | Mean IC | IC t | Placebo IC | IC hit | Cum | SPY | Sharpe | SPY Sh | MaxDD | SPY DD | Gate |
|---|---|---|---|---|---|---|---|---|---|---|---|
| pit_ohlcv | +0.0288 | +2.80 | -0.0010 | 57.4% | 1128.6% | 419.3% | 0.72 | 0.89 | -52.3% | -29.1% | 7/10 |
| pit_fund | +0.0347 | +3.40 | -0.0010 | 59.4% | 822.4% | 419.3% | 0.67 | 0.89 | -60.6% | -29.1% | 8/10 |
| pit_full | +0.0310 | +2.92 | -0.0008 | 59.7% | 365.8% | 419.3% | 0.51 | 0.89 | -58.8% | -29.1% | 7/10 |
| pit_full_mn | +0.0368 | +3.11 | -0.0008 | 61.3% | 383.3% | 419.3% | 0.51 | 0.89 | -60.2% | -29.1% | 7/10 |
| pit_composite | +0.0180 | +2.80 | +0.0007 | 57.4% | 498.1% | 419.3% | 0.69 | 0.89 | -36.3% | -29.1% | 7/10 |
| pit_ensemble | +0.0324 | +3.15 | -0.0005 | 59.8% | 908.3% | 419.3% | 0.80 | 0.89 | -27.3% | -29.1% | 9/10 |

## Gate scorecard: before (`—`) vs after (`pit_ohlcv`)

| # | Condition | Threshold | Before | After |
|---|---|---|---|---|
| 1 | Mean WF IC > 0.03 | > 0.03 | — | +0.0288 FAIL |
| 2 | IC hit rate > 55% | > 55% | — | 57.4% PASS |
| 3 | Cum return > SPY | > SPY 419.3% | — | 1128.6% PASS |
| 4 | Sharpe > SPY Sharpe | > SPY 0.89 | — | 0.72 FAIL |
| 5 | Max DD <= SPY max DD | |DD| <= SPY -29.1% | — | -52.3% FAIL |
| 6 | Max symbol frequency <= 40% | <= 40% | — | 8.1% PASS |
| 7 | Max symbol return contrib <= 20% | <= 20% | — | 2.6% PASS |
| 8 | Max sector contrib <= 35% | <= 35% | — | 14.4% PASS |
| 9 | Correction regime IC > -0.05 | > -0.05 | — | +0.0246 PASS |
| 10 | >= 60% regimes positive IC | >= 60% | — | 80.0% PASS |

Primary run: before —/10, after 7/10.

## Robustness of `pit_ohlcv` (15 runs: seed sets × fold offsets)

| Seeds | Fold offset | Gate | Mean IC | IC t | Cum | Sharpe | MaxDD (SPY) | Failed |
|---|---|---|---|---|---|---|---|---|
| [42] | +0d | 7/10 | +0.0288 | +2.80 | 1128.6% | 0.72 | -52.3% (-29.1%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [42] | +21d | 6/10 | +0.0231 | +2.29 | 356.8% | 0.50 | -52.0% (-28.6%) | Mean WF IC > 0.03, Cum return > SPY, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [42] | +42d | 7/10 | +0.0261 | +2.87 | 792.9% | 0.71 | -46.4% (-31.0%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [1] | +0d | 8/10 | +0.0310 | +3.04 | 905.0% | 0.66 | -53.2% (-29.1%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [1] | +21d | 7/10 | +0.0252 | +2.36 | 569.3% | 0.60 | -48.5% (-28.6%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [1] | +42d | 7/10 | +0.0251 | +2.67 | 410.9% | 0.56 | -51.5% (-31.0%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [7] | +0d | 7/10 | +0.0267 | +2.79 | 578.6% | 0.58 | -54.8% (-29.1%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [7] | +21d | 7/10 | +0.0231 | +2.24 | 526.8% | 0.58 | -42.5% (-28.6%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [7] | +42d | 7/10 | +0.0253 | +2.22 | 742.4% | 0.69 | -47.2% (-31.0%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [13] | +0d | 8/10 | +0.0312 | +2.81 | 760.5% | 0.63 | -56.4% (-29.1%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [13] | +21d | 6/10 | +0.0238 | +2.04 | 363.3% | 0.51 | -50.8% (-28.6%) | Mean WF IC > 0.03, Cum return > SPY, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [13] | +42d | 7/10 | +0.0277 | +2.89 | 608.0% | 0.64 | -47.7% (-31.0%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [99] | +0d | 8/10 | +0.0324 | +2.73 | 841.9% | 0.63 | -51.4% (-29.1%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [99] | +21d | 7/10 | +0.0227 | +2.22 | 545.2% | 0.59 | -42.0% (-28.6%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [99] | +42d | 7/10 | +0.0272 | +2.77 | 674.8% | 0.65 | -53.2% (-31.0%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |

Gate across re-runs: min 6/10, median 7/10, max 8/10; 3/15 runs reach 8/10 with Mean WF IC > 0.03 passing.

**Verdict: NOT_READY** — robust = False (all re-runs ≥ 8/10 and IC gate passing), deployed = False. The served model is unchanged; only a robust and deployed model may be shown as a signal.

## Reported statistics (not gated)

| Variant | IC p (1-sided) | Holm p | FF5-resid IC | FF5-resid t | Placebo IC | SR/period | DSR (run) | DSR (cumulative) |
|---|---|---|---|---|---|---|---|---|
| pit_ohlcv | 0.003 | 0.006 | +0.0149 | +2.10 | -0.0010 | 0.202 | 0.992 | 0.974 |
| pit_fund | 0.000 | 0.003 | +0.0202 | +3.01 | -0.0010 | 0.188 | 0.978 | 0.945 |
| pit_full | 0.002 | 0.006 | +0.0184 | +2.62 | -0.0008 | 0.143 | 0.916 | 0.834 |
| pit_full_mn | 0.001 | 0.005 | +0.0149 | +1.83 | -0.0008 | 0.143 | 0.914 | 0.831 |
| pit_composite | 0.003 | 0.006 | +0.0136 | +2.72 | +0.0007 | 0.194 | 0.973 | 0.939 |
| pit_ensemble | 0.001 | 0.005 | +0.0199 | +2.90 | -0.0005 | 0.227 | 0.996 | 0.987 |

Trials: 6 in this run, 40 cumulative across research phases. Reported, not gated. Holm over this run's variants; DSR trials = variants in this run (and the cumulative research count when given).

## Supplementary: forced 5 seeds x 3 offsets on the best-IC variants (reported, not selectable)

The pre-registered Phase 7 rule (highest cumulative return) did not select these variants. They were re-run with `--force-robustness` only to measure how stable their IC is. They cannot be promoted from this run.

### pit_ensemble (panel 20261128-ef68c258e4a2: same data, Lazy Prices coverage 1% instead of 26%)

| Seeds | Fold offset | Gate | Mean IC | IC t | Cum | Sharpe | MaxDD (SPY) | Failed |
|---|---|---|---|---|---|---|---|---|
| [42] | +0d | 9/10 | +0.0321 | +3.21 | 858.5% | 0.78 | -28.5% (-29.1%) | Sharpe > SPY Sharpe |
| [42] | +21d | 7/10 | +0.0261 | +2.66 | 534.0% | 0.66 | -34.0% (-28.6%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [42] | +42d | 7/10 | +0.0297 | +2.89 | 472.0% | 0.73 | -32.5% (-31.0%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [1] | +0d | 9/10 | +0.0334 | +3.61 | 821.7% | 0.79 | -28.9% (-29.1%) | Sharpe > SPY Sharpe |
| [1] | +21d | 8/10 | +0.0285 | +3.14 | 738.3% | 0.75 | -28.5% (-28.6%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe |
| [1] | +42d | 6/10 | +0.0293 | +3.05 | 383.0% | 0.68 | -31.9% (-31.0%) | Mean WF IC > 0.03, Cum return > SPY, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [7] | +0d | 9/10 | +0.0300 | +3.13 | 971.3% | 0.80 | -27.1% (-29.1%) | Sharpe > SPY Sharpe |
| [7] | +21d | 8/10 | +0.0284 | +3.07 | 633.9% | 0.74 | -27.5% (-28.6%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe |
| [7] | +42d | 6/10 | +0.0297 | +3.02 | 317.0% | 0.61 | -34.6% (-31.0%) | Mean WF IC > 0.03, Cum return > SPY, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [13] | +0d | 9/10 | +0.0321 | +3.33 | 766.7% | 0.75 | -28.9% (-29.1%) | Sharpe > SPY Sharpe |
| [13] | +21d | 6/10 | +0.0265 | +2.74 | 352.7% | 0.57 | -30.8% (-28.6%) | Mean WF IC > 0.03, Cum return > SPY, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [13] | +42d | 7/10 | +0.0299 | +2.87 | 502.2% | 0.73 | -34.2% (-31.0%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [99] | +0d | 8/10 | +0.0335 | +3.30 | 859.9% | 0.77 | -30.2% (-29.1%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [99] | +21d | 6/10 | +0.0278 | +3.19 | 392.4% | 0.60 | -32.0% (-28.6%) | Mean WF IC > 0.03, Cum return > SPY, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [99] | +42d | 7/10 | +0.0309 | +3.31 | 335.7% | 0.63 | -32.7% (-31.0%) | Cum return > SPY, Sharpe > SPY Sharpe, Max DD <= SPY max DD |

Gate across re-runs: min 6/10, median 7/10, max 9/10; 5/15 runs reach 8/10 with Mean WF IC > 0.03 passing.

### pit_fund (final panel 20261128-4374641387bf)

| Seeds | Fold offset | Gate | Mean IC | IC t | Cum | Sharpe | MaxDD (SPY) | Failed |
|---|---|---|---|---|---|---|---|---|
| [42] | +0d | 8/10 | +0.0347 | +3.40 | 822.4% | 0.67 | -60.6% (-29.1%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [42] | +21d | 7/10 | +0.0300 | +2.88 | 519.4% | 0.57 | -55.3% (-28.6%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [42] | +42d | 7/10 | +0.0316 | +2.79 | 379.9% | 0.55 | -51.7% (-31.0%) | Cum return > SPY, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [1] | +0d | 8/10 | +0.0322 | +3.39 | 1041.4% | 0.72 | -48.1% (-29.1%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [1] | +21d | 7/10 | +0.0293 | +2.83 | 678.1% | 0.64 | -50.9% (-28.6%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [1] | +42d | 8/10 | +0.0306 | +2.80 | 442.8% | 0.58 | -45.2% (-31.0%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [7] | +0d | 8/10 | +0.0320 | +3.42 | 777.3% | 0.65 | -51.4% (-29.1%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [7] | +21d | 8/10 | +0.0301 | +2.83 | 580.0% | 0.60 | -53.9% (-28.6%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [7] | +42d | 8/10 | +0.0305 | +2.78 | 431.8% | 0.56 | -50.8% (-31.0%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [13] | +0d | 8/10 | +0.0329 | +3.16 | 762.7% | 0.65 | -53.6% (-29.1%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [13] | +21d | 7/10 | +0.0279 | +2.58 | 497.9% | 0.57 | -58.4% (-28.6%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [13] | +42d | 8/10 | +0.0311 | +2.87 | 550.7% | 0.61 | -53.7% (-31.0%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [99] | +0d | 8/10 | +0.0342 | +3.26 | 780.1% | 0.66 | -54.8% (-29.1%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [99] | +21d | 7/10 | +0.0288 | +2.79 | 934.6% | 0.69 | -51.2% (-28.6%) | Mean WF IC > 0.03, Sharpe > SPY Sharpe, Max DD <= SPY max DD |
| [99] | +42d | 8/10 | +0.0312 | +2.92 | 500.7% | 0.60 | -51.2% (-31.0%) | Sharpe > SPY Sharpe, Max DD <= SPY max DD |

Gate across re-runs: min 7/10, median 8/10, max 8/10; 10/15 runs reach 8/10 with Mean WF IC > 0.03 passing.

## Ablation: panel without Lazy Prices (20261128-ef68c258e4a2), primary run

| Variant | Mean IC | IC t | Placebo IC | IC hit | Cum | SPY | Sharpe | SPY Sh | MaxDD | SPY DD | Gate |
|---|---|---|---|---|---|---|---|---|---|---|---|
| pit_ohlcv | +0.0288 | +2.80 | -0.0010 | 57.4% | 1128.6% | 419.3% | 0.72 | 0.89 | -52.3% | -29.1% | 7/10 |
| pit_fund | +0.0347 | +3.40 | -0.0010 | 59.4% | 822.4% | 419.3% | 0.67 | 0.89 | -60.6% | -29.1% | 8/10 |
| pit_full | +0.0309 | +3.00 | -0.0007 | 59.0% | 484.4% | 419.3% | 0.57 | 0.89 | -61.0% | -29.1% | 8/10 |
| pit_full_mn | +0.0370 | +3.07 | -0.0006 | 60.8% | 600.0% | 419.3% | 0.58 | 0.89 | -56.8% | -29.1% | 8/10 |
| pit_composite | +0.0178 | +2.63 | +0.0006 | 56.8% | 561.5% | 419.3% | 0.72 | 0.89 | -32.3% | -29.1% | 7/10 |
| pit_ensemble | +0.0321 | +3.21 | -0.0005 | 59.2% | 858.5% | 419.3% | 0.78 | 0.89 | -28.5% | -29.1% | 9/10 |

