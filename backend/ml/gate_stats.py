"""Statistics reported next to the gate (never gated on): FF5-residual IC,
deflated Sharpe ratio, Holm-adjusted IC t-stats.

* FF5-residual IC: Spearman IC of predictions against the forward 20-day
  return *net of* Fama-French 5-factor exposure (betas from the trailing 252
  trading days, i.e. known at t). An IC that survives this is not just a factor
  tilt (value, size, profitability, investment, market).
* Deflated Sharpe ratio (Bailey & Lopez de Prado 2014): probability that the
  true Sharpe exceeds the best Sharpe expected from ``n_trials`` unskilled
  strategies, correcting for skew / kurtosis and sample length.
* Holm (1979) step-down adjustment of the one-sided IC t-test p-values across
  the variants tested in a run (family-wise error).
"""
from __future__ import annotations

import math
from typing import Dict, Optional, Sequence

import numpy as np
import pandas as pd
from scipy import stats

EULER_GAMMA = 0.5772156649015329
FACTORS = ("mkt_rf", "smb", "hml", "rmw", "cma")


def ff5_residual_forward(adj_close: pd.DataFrame, ff5: pd.DataFrame, horizon: int = 20,
                         window: int = 252, min_obs: int = 200) -> pd.DataFrame:
    """Wide adjusted closes (date x symbol) + daily FF5 (decimal) -> long
    (date, symbol, target_ff5): sum over t+1..t+h of r - rf - beta_t' f, with
    beta_t from OLS (intercept + 5 factors) on days t-window+1..t."""
    f = ff5.set_index("date").sort_index()
    r = adj_close.sort_index().pct_change()
    idx = r.index.intersection(f.index)
    r, f = r.loc[idx], f.loc[idx]
    X = np.column_stack([np.ones(len(f)), f[list(FACTORS)].to_numpy()])     # T x 6
    rf = f["rf"].to_numpy()
    cf = np.vstack([np.zeros((1, 6)), np.cumsum(X, axis=0)])                # forward factor sums
    crf = np.r_[0.0, np.cumsum(rf)]
    T = len(idx)
    out = {}
    for sym in r.columns:
        y = r[sym].to_numpy() - rf
        m = np.isfinite(y)
        Xm = X * m[:, None]
        ym = np.where(m, y, 0.0)
        cxx = np.vstack([np.zeros((1, 6, 6)), np.cumsum(Xm[:, :, None] * Xm[:, None, :], axis=0)])
        cxy = np.vstack([np.zeros((1, 6)), np.cumsum(Xm * ym[:, None], axis=0)])
        cn = np.r_[0, np.cumsum(m)]
        t = np.arange(T)
        lo = np.maximum(t + 1 - window, 0)
        n = cn[t + 1] - cn[lo]
        XX = cxx[t + 1] - cxx[lo]
        Xy = cxy[t + 1] - cxy[lo]
        ok = n >= min_obs
        beta = np.full((T, 6), np.nan)
        if ok.any():
            XXo = XX[ok] + np.eye(6) * 1e-10
            beta[ok] = np.linalg.solve(XXo, Xy[ok][:, :, None])[:, :, 0]
        ry = r[sym].to_numpy()
        cr = np.r_[0.0, np.nancumsum(ry)]
        hi = np.minimum(t + 1 + horizon, T)
        full = (t + horizon) < T
        fwd_r = cr[hi] - cr[t + 1]
        fwd_rf = crf[hi] - crf[t + 1]
        fwd_f = cf[hi] - cf[t + 1]                                       # includes intercept count
        resid = fwd_r - fwd_rf - np.einsum("ij,ij->i", beta[:, 1:], fwd_f[:, 1:])
        resid[~full] = np.nan
        out[sym] = resid
    w = pd.DataFrame(out, index=idx)
    long = w.stack(future_stack=True).rename("target_ff5").reset_index()
    long.columns = ["date", "symbol", "target_ff5"]
    return long.dropna()


def residual_ic(preds: pd.DataFrame, resid: pd.DataFrame, horizon: int = 20) -> Dict[str, Optional[float]]:
    from ml import phase9_ic as p9
    d = preds.merge(resid, on=["date", "symbol"], how="inner")
    if d.empty:
        return {"mean_ic": None, "ic_tstat_nonoverlap": None, "n_days": 0}
    ic = p9.daily_spearman(d, "pred", "target_ff5")
    return {"mean_ic": float(ic.mean()) if len(ic) else None,
            "ic_tstat_nonoverlap": p9.nonoverlap_tstat(ic, horizon), "n_days": int(len(ic))}


def deflated_sharpe(returns: Sequence[float], n_trials: int, sr_var_trials: Optional[float] = None
                    ) -> Dict[str, Optional[float]]:
    """``returns``: per-period (non-overlapping) strategy returns. Sharpe is per
    period (not annualized), as in the paper. ``sr_var_trials``: variance of the
    per-period Sharpe across the trials; default 1/T (unskilled-trial variance)."""
    r = np.asarray([x for x in returns if x is not None and np.isfinite(x)], dtype=float)
    T = len(r)
    if T < 10 or np.std(r, ddof=1) == 0:
        return {"sr": None, "sr0": None, "dsr": None, "n_trials": n_trials, "T": T}
    sr = float(np.mean(r) / np.std(r, ddof=1))
    g3 = float(stats.skew(r))
    g4 = float(stats.kurtosis(r, fisher=False))
    v = sr_var_trials if sr_var_trials and sr_var_trials > 0 else 1.0 / T
    N = max(int(n_trials), 1)
    if N > 1:
        sr0 = math.sqrt(v) * ((1 - EULER_GAMMA) * stats.norm.ppf(1 - 1 / N)
                              + EULER_GAMMA * stats.norm.ppf(1 - 1 / (N * math.e)))
    else:
        sr0 = 0.0
    den = math.sqrt(max(1 - g3 * sr + (g4 - 1) / 4 * sr ** 2, 1e-12))
    z = (sr - sr0) * math.sqrt(T - 1) / den
    return {"sr": sr, "sr_annual": sr * math.sqrt(252 / 20), "sr0": sr0, "dsr": float(stats.norm.cdf(z)),
            "skew": g3, "kurtosis": g4, "n_trials": N, "T": T}


def holm(pvals: Dict[str, float]) -> Dict[str, float]:
    """Holm step-down adjusted p-values (monotone, capped at 1)."""
    items = sorted(pvals.items(), key=lambda kv: kv[1])
    m = len(items)
    out, run = {}, 0.0
    for i, (k, p) in enumerate(items):
        run = max(run, min(1.0, (m - i) * p))
        out[k] = run
    return out


def one_sided_p(t: float, n: int) -> float:
    """P(T > t) for the non-overlapping IC t-stat with n - 1 degrees of freedom."""
    if n < 3 or t is None or not np.isfinite(t):
        return 1.0
    return float(stats.t.sf(t, df=n - 1))


def univariate_ic(panel: pd.DataFrame, cols: Sequence[str], target: str = "target_h20", horizon: int = 20,
                  start: Optional[str] = None) -> pd.DataFrame:
    """Per feature: mean daily rank IC vs ``target`` on non-overlapping dates
    (every ``horizon``-th date), its t-stat, and coverage. Diagnostic only."""
    from ml import phase9_ic as p9
    d = panel if start is None else panel[panel["date"] >= pd.Timestamp(start)]
    dates = np.array(sorted(d["date"].unique()))[::horizon]
    d = d[d["date"].isin(set(dates))]
    rows = []
    for c in cols:
        if c not in d:
            continue
        ic = p9.daily_spearman(d, c, target)
        rows.append({"feature": c, "mean_ic": float(ic.mean()) if len(ic) else np.nan,
                     "t": p9.nonoverlap_tstat(ic, 1), "n_dates": int(len(ic)),
                     "coverage": float(d[c].notna().mean())})
    return pd.DataFrame(rows).sort_values("t", key=lambda s: -s.abs()).reset_index(drop=True)
