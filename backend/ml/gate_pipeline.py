"""ML gate pipeline v2 (Phase 10): data -> features -> purged walk-forward ->
10-point gate -> robustness -> registry record, in one command.

LEGACY DATA FOUNDATION, NOT POINT-IN-TIME: this pipeline is keyed by ticker, runs
on a fixed list of currently listed symbols (survivorship bias) and on adjusted
prices, and its target (``compute_features``: ``lc.shift(-horizon) - lc``) is the
same-close log return, a fill at the signal bar's own close. It is unchanged.
The point-in-time dataset (security IDs, pinned snapshot, next-session-close
labels) is ``ml.pit_dataset``; this module does not read it yet.

    cd backend
    python -m ml.gate_pipeline --source panel  \
        --panel  <panel_tier2.parquet> --ohlcv <ohlcv_raw.parquet> \
        --spy    <SPY_max.parquet>     --sectors <sector_metadata.json> \
        --out    ml/checkpoints/artifacts/phase10

    # no research panel? build everything from cached yfinance OHLCV parquet files
    python -m ml.gate_pipeline --source cache --cache-dir ml/data_cache --out ...

    # or from the local Postgres price_bars table (needs >= ~4y of history)
    python -m ml.gate_pipeline --source postgres --database-url postgresql://... --out ...

    # point-in-time SEC panel (ml.pit_panel): liquidity universe + FSDS / Form 4 / 13F features
    python -m ml.gate_pipeline --source pit --pit-panel <panels/<id>> --variants pit \
        --robustness pit5x3 --train-every 5 --out ...

What the run does, in order
---------------------------
1. Loads daily OHLCV for a fixed universe and computes **backward-looking**
   features only (every feature at date t uses closes <= t). SEC filing-recency
   columns, when a research panel is given, are lagged one trading day
   (point-in-time; see docs/ML_PHASE9_IC_RESEARCH.md).
2. Runs a pre-registered list of variants through an expanding, **purged and
   embargoed** walk-forward (train ends horizon + embargo days before each test
   window). The Phase 9 ``sec_pit`` model is re-run unchanged as the "before".
3. Scores every variant on the **unchanged** Phase 7 gate (10 conditions, 8
   required, same thresholds; ``ml.phase9_ic.GATE_THRESHOLDS``).
4. Picks the best eligible variant by the Phase 7 rule (highest cumulative
   return), then re-runs *that* variant with other seeds and shifted fold
   boundaries. A variant is only gate-robust if it passes >= 8/10 on **every**
   re-run — a stricter rule than any earlier phase, never a looser one.
5. Writes ``gate_report.md``, ``gate_run.json`` and ``registry_record.json``.
   ``--publish`` copies the record into ``app/services/ml_promotion_status.json``
   as the research candidate. Publishing never promotes the served model: the
   API only treats a model as a signal when it is gate-robust *and* deployed.
6. Evaluates the 11-gate promotion framework (``ml.governance``, thresholds in
   ``configs/promotion_gates.yaml``) on the best variant and writes
   ``promotion_gate_report.json``. Since zone 07 the evidence that rests on the
   same-close label or the 15 bps entry-side costs is no longer a gate input
   (``LEGACY_RETIRED_SECTIONS``; it is written to ``legacy_evidence.json`` for
   comparison) and the record's ``verdict`` is always NOT_READY with
   ``verdict_reason`` "legacy, not point-in-time". The canonical, point-in-time
   evaluation is ``ml.research_eval``. The 10-condition scorecard above is a
   research diagnostic kept for comparison; it decides nothing.

IC is always scored against the raw forward h-day log return, whatever target
the model was trained on.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import time
import warnings
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Callable, Optional, Sequence

import numpy as np
import pandas as pd

from ml import phase9_ic as p9

logger = logging.getLogger(__name__)

HORIZON = p9.HORIZON
TARGET_COL = p9.TARGET_COL
PHASE = "phase10_gate_v2"
PIT_PHASE = "phase11_pit"
STATUS_FILE = Path(__file__).resolve().parents[1] / "app" / "services" / "ml_promotion_status.json"

# ── Features ─────────────────────────────────────────────────────────────────

BASE_FEATURES = [  # same names / definitions as the free-data panel
    "momentum_5d", "momentum_20d", "momentum_60d", "momentum_120d", "rsi_14",
    "volume_zscore_20d", "price_to_52w_high", "price_to_52w_low",
    "realized_vol_20d", "bb_position",
]
EXTENDED_FEATURES = [
    "mom_12_1",            # 12-month momentum skipping the last month
    "dist_ma50", "dist_ma200",
    "vol_60d", "vol_ratio_20_60", "downside_vol_60d",
    "max_ret_20d",         # lottery / short-term overreaction
    "beta_60d", "idio_vol_60d",
    "amihud_20d", "dollar_volume_z60",
    "sector_rel_mom_20d", "sector_rel_mom_60d",
    "mkt_vol_60d", "mkt_ret_20d",   # regime context (same value for every name on a date)
]
SEC_FEATURES = list(p9.SEC_RECENCY_FEATURES)   # includes 10-Q recency = earnings timing proxy


def _rsi(close: pd.DataFrame, n: int = 14) -> pd.DataFrame:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    rs = up / dn.replace(0, np.nan)
    return 100 - 100 / (1 + rs)


def compute_features(ohlcv: pd.DataFrame, sector_map: dict[str, str],
                     horizon: int = HORIZON) -> pd.DataFrame:
    """Long OHLCV (symbol, date, open, high, low, close, volume) -> long panel of
    features + raw forward log-return target. Only the target looks forward."""
    df = ohlcv.copy()
    d = pd.to_datetime(df["date"])
    df["date"] = d.dt.tz_localize(None) if d.dt.tz is not None else d
    df = df.drop_duplicates(["symbol", "date"], keep="last")
    C = df.pivot(index="date", columns="symbol", values="close").sort_index().astype(float)
    V = df.pivot(index="date", columns="symbol", values="volume").reindex(C.index).astype(float)
    C = C.where(C > 0)
    lc = np.log(C)
    r1 = lc.diff()
    mkt = r1.mean(axis=1, skipna=True)                       # equal-weight market

    f: dict[str, pd.DataFrame] = {}
    for n in (5, 20, 60, 120):
        f[f"momentum_{n}d"] = lc - lc.shift(n)
    f["rsi_14"] = _rsi(C)
    lv = np.log1p(V)
    f["volume_zscore_20d"] = (lv - lv.rolling(20).mean()) / lv.rolling(20).std()
    f["price_to_52w_high"] = C / C.rolling(252, min_periods=126).max()
    f["price_to_52w_low"] = C / C.rolling(252, min_periods=126).min()
    f["realized_vol_20d"] = r1.rolling(20).std() * math.sqrt(252)
    ma20, sd20 = C.rolling(20).mean(), C.rolling(20).std()
    f["bb_position"] = (C - (ma20 - 2 * sd20)) / (4 * sd20)

    f["mom_12_1"] = lc.shift(21) - lc.shift(252)
    f["dist_ma50"] = C / C.rolling(50).mean() - 1
    f["dist_ma200"] = C / C.rolling(200, min_periods=150).mean() - 1
    f["vol_60d"] = r1.rolling(60).std() * math.sqrt(252)
    f["vol_ratio_20_60"] = f["realized_vol_20d"] / f["vol_60d"]
    f["downside_vol_60d"] = np.sqrt((r1.clip(upper=0) ** 2).rolling(60).mean() * 252)
    f["max_ret_20d"] = r1.rolling(20).max()
    mvar = mkt.rolling(60).var()
    cov = r1.rolling(60).cov(mkt)
    beta = cov.div(mvar, axis=0)
    f["beta_60d"] = beta
    tot_var = r1.rolling(60).var()
    f["idio_vol_60d"] = np.sqrt((tot_var - beta.pow(2).mul(mvar, axis=0)).clip(lower=0) * 252)
    dv = C * V
    f["amihud_20d"] = np.log1p((r1.abs() / dv.replace(0, np.nan)).rolling(20).mean() * 1e9)
    ldv = np.log1p(dv)
    f["dollar_volume_z60"] = (ldv - ldv.rolling(60).mean()) / ldv.rolling(60).std()
    mv = mkt.rolling(60).std() * math.sqrt(252)
    mr = mkt.rolling(20).sum()
    f["mkt_vol_60d"] = pd.DataFrame(np.repeat(mv.to_numpy()[:, None], C.shape[1], 1), index=C.index, columns=C.columns)
    f["mkt_ret_20d"] = pd.DataFrame(np.repeat(mr.to_numpy()[:, None], C.shape[1], 1), index=C.index, columns=C.columns)
    f[TARGET_COL] = lc.shift(-horizon) - lc

    long = pd.concat({k: v.stack(future_stack=True) for k, v in f.items()}, axis=1)
    long.index.names = ["date", "symbol"]
    long = long.reset_index()
    sector = long["symbol"].map(sector_map).fillna("Unknown")
    for n in (20, 60):
        col = f"momentum_{n}d"
        long[f"sector_rel_mom_{n}d"] = long[col] - long.groupby([long["date"], sector])[col].transform("median")
    long = long.replace([np.inf, -np.inf], np.nan)
    return long.sort_values(["date", "symbol"]).reset_index(drop=True)


# ── Data sources ─────────────────────────────────────────────────────────────

def load_ohlcv_cache(cache_dir: str | Path, symbols: Optional[Sequence[str]] = None,
                     suffix: str = "_5y") -> pd.DataFrame:
    """yfinance-style parquet cache (``<SYM><suffix>.parquet`` with Date index)."""
    frames = []
    for p in sorted(Path(cache_dir).glob(f"*{suffix}.parquet")):
        sym = p.name[: -len(f"{suffix}.parquet")]
        if sym == "SPY" or (symbols and sym not in symbols):
            continue
        d = pd.read_parquet(p)
        d.columns = [str(c).lower() for c in d.columns]
        if "close" not in d.columns:
            continue
        d = d.reset_index().rename(columns={"Date": "date", "index": "date", "Datetime": "date"})
        d["date"] = pd.to_datetime(d["date"], utc=True).dt.tz_localize(None).dt.normalize()
        d["symbol"] = sym
        frames.append(d[["symbol", "date", "open", "high", "low", "close", "volume"]])
    if not frames:
        raise FileNotFoundError(f"no *{suffix}.parquet OHLCV files in {cache_dir}")
    return pd.concat(frames, ignore_index=True)


def load_ohlcv_postgres(database_url: str) -> pd.DataFrame:
    """Daily bars from the app's ``price_bars`` table (read-only query)."""
    from sqlalchemy import create_engine, text

    eng = create_engine(database_url)
    q = text("""SELECT s.symbol AS symbol, b.timestamp AS date, b.open, b.high, b.low,
                       b.close, b.volume
                FROM price_bars b JOIN symbols s ON s.id = b.symbol_id""")
    with eng.connect() as c:
        df = pd.read_sql(q, c)
    df["date"] = pd.to_datetime(df["date"], utc=True).dt.tz_localize(None).dt.normalize()
    return df


def build_dataset(source: str, sector_map: dict[str, str], *, panel_path: Optional[str] = None,
                  ohlcv_path: Optional[str] = None, cache_dir: Optional[str] = None,
                  database_url: Optional[str] = None) -> tuple[pd.DataFrame, Optional[pd.DataFrame], dict]:
    """Return (feature panel, raw research panel or None, provenance)."""
    raw_panel = None
    if source == "pit":       # a versioned ml.pit_panel panel: features + target already built
        pdir = Path(panel_path)
        ppath = pdir / "panel.parquet" if pdir.is_dir() else pdir
        meta = json.loads((ppath.parent / "meta.json").read_text()) if (ppath.parent / "meta.json").exists() else {}
        feats, dropped = p9.clean_panel(pd.read_parquet(ppath))
        prov = {"source": source, "n_symbols": int(feats["symbol"].nunique()), "n_rows": int(len(feats)),
                "dropped_rows": dropped, "date_min": str(feats["date"].min().date()),
                "date_max": str(feats["date"].max().date()),
                "ohlcv_sha256_16": (meta.get("sha256") or "")[:16], "panel_sha256": meta.get("sha256"),
                "panel_id": meta.get("panel_id"), "has_sec": True}
        return feats, None, prov
    if source == "panel":
        raw_panel, _ = p9.clean_panel(pd.read_parquet(panel_path))
        ohlcv = pd.read_parquet(ohlcv_path)
        ohlcv = ohlcv[ohlcv["symbol"].isin(set(raw_panel["symbol"].unique()))]
    elif source == "cache":
        ohlcv = load_ohlcv_cache(cache_dir)
    elif source == "postgres":
        ohlcv = load_ohlcv_postgres(database_url)
    else:
        raise ValueError(f"unknown source {source!r}")
    feats = compute_features(ohlcv, sector_map)
    if raw_panel is not None:
        sec = raw_panel[["symbol", "date"] + SEC_FEATURES]
        feats = feats.merge(sec, on=["symbol", "date"], how="left")
    feats, dropped = p9.clean_panel(feats)
    h = hashlib.sha256(pd.util.hash_pandas_object(
        ohlcv[["symbol", "date", "close"]].sort_values(["symbol", "date"]), index=False).values).hexdigest()[:16]
    prov = {"source": source, "n_symbols": int(feats["symbol"].nunique()), "n_rows": int(len(feats)),
            "dropped_rows": dropped, "date_min": str(feats["date"].min().date()),
            "date_max": str(feats["date"].max().date()), "ohlcv_sha256_16": h,
            "has_sec": raw_panel is not None}
    return feats, raw_panel, prov


# ── Variants (pre-registered before any v2 result was seen) ──────────────────

@dataclass(frozen=True)
class V2Spec:
    name: str
    features: tuple[str, ...]
    target: str = "raw"                 # raw | market_neutral
    weighting: str = "equal"            # equal | inverse_vol
    bag_seeds: tuple[int, ...] = (42, 43, 44)
    sec_lag_days: int = 1
    description: str = ""
    legacy_phase9: bool = False         # re-run ml.phase9_ic's sec_pit unchanged
    model: str = "lgbm"                 # lgbm | composite | ensemble (0.5 lgbm rank + 0.5 composite)
    composite: tuple[tuple[str, int], ...] = ()   # (feature, sign) for the fixed-weight factor composite

    @property
    def eligible(self) -> bool:
        has_sec = any(c.startswith("sec_") for c in self.features)
        return self.sec_lag_days >= 1 or not has_sec


LGBM_PARAMS = dict(  # more regularised than Phase 9; subsample_freq makes bagging actually happen
    n_estimators=300, learning_rate=0.03, num_leaves=15, max_depth=6,
    min_child_samples=200, subsample=0.7, subsample_freq=1, colsample_bytree=0.7,
    reg_alpha=0.1, reg_lambda=1.0, verbose=-1,
)


def default_v2_variants() -> list[V2Spec]:
    ext = tuple(BASE_FEATURES + EXTENDED_FEATURES)
    full = tuple(BASE_FEATURES + EXTENDED_FEATURES + SEC_FEATURES)
    return [
        V2Spec("p9_sec_pit", tuple(BASE_FEATURES + SEC_FEATURES), legacy_phase9=True,
               description="BEFORE: Phase 9 sec_pit, re-run unchanged (single LightGBM, equal weight)"),
        V2Spec("v2_full", full,
               description="extended features + SEC (PIT), 3-seed bagged regularised LightGBM, equal weight"),
        V2Spec("v2_full_ivol", full, weighting="inverse_vol",
               description="v2_full + inverse-volatility weights (cap 2/K)"),
        V2Spec("v2_full_mn_ivol", full, target="market_neutral", weighting="inverse_vol",
               description="v2_full_ivol trained on the market-neutral target"),
        V2Spec("v2_ohlcv_ivol", ext, weighting="inverse_vol",
               description="extended OHLCV only (no SEC), inverse-vol weights"),
    ]


# PIT panel variants (ml.pit_panel). Pre-registered 2026-11-28 before any result on
# the PIT panel was seen: names, feature sets, signs and the composite are fixed here.
FUNDAMENTAL_PIT = ("sue", "days_since_earn", "sue_x_recency", "accruals", "cfo_to_assets", "gross_prof",
                   "asset_growth", "ep_sr", "bp_sr", "fcf_ev_sr")
ALT_PIT = ("ins_net_90d", "ins_cluster_buy", "ins_buyers_90d", "breadth_chg", "breadth",
           "lazy_sim_10k", "lazy_sim_10q")
# Signs from the literature (not fitted): SUE/PEAD +, accruals -, cash-flow profitability +,
# gross profitability +, asset growth -, value +, insider buying +, breadth increase +,
# disclosure unchanged (high similarity) +, 12-1 momentum +, short-term reversal (20d) -.
COMPOSITE_SIGNS = (("sue_x_recency", 1), ("accruals", -1), ("cfo_to_assets", 1), ("gross_prof", 1),
                   ("asset_growth", -1), ("ep_sr", 1), ("bp_sr", 1), ("fcf_ev_sr", 1),
                   ("ins_net_90d", 1), ("ins_cluster_buy", 1), ("breadth_chg", 1),
                   ("lazy_sim_10k", 1), ("lazy_sim_10q", 1), ("mom_12_1", 1), ("momentum_20d", -1))


def pit_variants() -> list[V2Spec]:
    ext = tuple(BASE_FEATURES + EXTENDED_FEATURES)
    fund = ext + FUNDAMENTAL_PIT
    full = fund + ALT_PIT
    one = (42,)
    return [
        V2Spec("pit_ohlcv", ext, bag_seeds=one, sec_lag_days=0,
               description="PIT universe, extended OHLCV features only (baseline on the new universe)"),
        V2Spec("pit_fund", fund, bag_seeds=one, sec_lag_days=0,
               description="+ FSDS fundamentals: SUE x recency, accruals, CFO/A, GP/A, asset growth, value (sector-ranked)"),
        V2Spec("pit_full", full, bag_seeds=one, sec_lag_days=0,
               description="+ Form 4 insider flows, 13F breadth change, Lazy Prices similarity"),
        V2Spec("pit_full_mn", full, bag_seeds=one, sec_lag_days=0, target="market_neutral",
               description="pit_full trained on the market-neutral target"),
        V2Spec("pit_composite", tuple(f for f, _ in COMPOSITE_SIGNS), model="composite", composite=COMPOSITE_SIGNS,
               bag_seeds=one, sec_lag_days=0,
               description="fixed-sign equal-weight factor composite (no fitting; literature signs)"),
        V2Spec("pit_ensemble", full, model="ensemble", composite=COMPOSITE_SIGNS, bag_seeds=one, sec_lag_days=0,
               description="0.5 x rank(pit_full LightGBM) + 0.5 x rank(composite)"),
    ]


def default_v2_variants_for(has_sec: bool) -> list[V2Spec]:
    vs = default_v2_variants()
    if has_sec:
        return vs
    return [v for v in vs if not any(c.startswith("sec_") for c in v.features)]


# ── Walk-forward ─────────────────────────────────────────────────────────────

@dataclass
class WFConfig:
    train_min: int = 756
    test_days: int = 63
    step: int = 63
    embargo: int = 5
    fold_offset: int = 0
    n_jobs: int = 4
    n_estimators: Optional[int] = None     # override for smoke tests
    train_every: int = 1                   # fit on every k-th training date (test windows stay daily)


def _fit_predict_bag(Xtr, ytr, Xte, seeds: Sequence[int], cfg: WFConfig) -> np.ndarray:
    import lightgbm as lgb

    params = dict(LGBM_PARAMS)
    if cfg.n_estimators:
        params["n_estimators"] = cfg.n_estimators
    Xtr = np.asarray(Xtr, dtype=np.float64)
    Xte = np.asarray(Xte, dtype=np.float64)
    ytr = np.asarray(ytr, dtype=np.float64)
    out = np.zeros(len(Xte))
    for s in seeds:
        m = lgb.LGBMRegressor(**params, random_state=int(s), n_jobs=cfg.n_jobs)
        m.fit(Xtr, ytr)
        out += m.predict(Xte)
    return out / max(len(seeds), 1)


def composite_score(df: pd.DataFrame, signs: Sequence[tuple[str, int]]) -> np.ndarray:
    """Equal-weight average of per-date percentile ranks of signed features; a
    missing feature counts as neutral (0.5). Uses only same-date values."""
    cols = [(c, s) for c, s in signs if c in df.columns]
    if not cols:
        return np.zeros(len(df))
    g = df.groupby("date", sort=False)
    tot = np.zeros(len(df))
    for c, s in cols:
        r = g[c].rank(pct=True).to_numpy()
        r = np.where(np.isfinite(r), r, 0.5)
        tot += r if s > 0 else 1.0 - r
    return tot / len(cols)


def run_v2_variant(panel: pd.DataFrame, spec: V2Spec, sector_map: dict[str, str],
                   cfg: WFConfig) -> p9.VariantRun:
    feats = [c for c in spec.features if c in panel.columns]
    extra = [c for c, _ in spec.composite if c in panel.columns and c not in feats]
    df = panel[["symbol", "date", TARGET_COL] + feats + extra
               + (["vol_60d"] if "vol_60d" not in feats + extra and "vol_60d" in panel.columns else [])].copy()
    df = p9.lag_by_symbol(df, [c for c in feats if c.startswith("sec_")], spec.sec_lag_days)
    df["_y"] = p9.make_target(df, spec.target, sector_map)
    dates = np.array(sorted(df["date"].unique()))
    didx = pd.Series(np.arange(len(dates)), index=pd.DatetimeIndex(dates))
    df["_di"] = didx.reindex(pd.DatetimeIndex(df["date"])).to_numpy()
    folds = p9.generate_folds(len(dates), cfg.train_min + cfg.fold_offset, cfg.test_days, cfg.step,
                              HORIZON, cfg.embargo, purge=True)
    out, meta = [], []
    for k, f in enumerate(folds):
        tr = df[df["_di"] <= f["train_end"]].dropna(subset=["_y"])
        if cfg.train_every > 1:
            tr = tr[tr["_di"] % cfg.train_every == 0]
        te = df[(df["_di"] >= f["test_start"]) & (df["_di"] <= f["test_end"])]
        if tr.empty or te.empty:
            continue
        if spec.model == "composite":
            p = composite_score(te, spec.composite)
        else:
            p = _fit_predict_bag(tr[feats].to_numpy(), tr["_y"].to_numpy(), te[feats].to_numpy(),
                                 spec.bag_seeds, cfg)
            if spec.model == "ensemble":
                p = 0.5 * p9._per_date_rank(te["date"], p) + 0.5 * composite_score(te, spec.composite)
        fd = pd.DataFrame({"date": te["date"].to_numpy(), "symbol": te["symbol"].to_numpy(),
                           "pred": p, "actual": te[TARGET_COL].to_numpy(),
                           "vol": te["vol_60d"].to_numpy() if "vol_60d" in te else np.nan})
        ic = p9.daily_spearman(fd, "pred", "actual")
        meta.append({"fold": k, "train_end": str(pd.Timestamp(dates[f["train_end"]]).date()),
                     "test_start": str(pd.Timestamp(dates[f["test_start"]]).date()),
                     "test_end": str(pd.Timestamp(dates[f["test_end"]]).date()),
                     "n_train": int(len(tr)), "n_test": int(len(te)),
                     "mean_ic": float(ic.mean()) if len(ic) else 0.0, "n_features": len(feats)})
        out.append(fd)
    preds = pd.concat(out, ignore_index=True) if out else pd.DataFrame(
        columns=["date", "symbol", "pred", "actual", "vol"])
    spec9 = p9.VariantSpec(spec.name, tuple(feats), target=spec.target, sec_lag_days=spec.sec_lag_days,
                           description=spec.description)
    return p9.VariantRun(spec=spec9, preds=preds, folds=meta, selected_features=[feats])


def run_legacy(raw_panel: pd.DataFrame, sector_map: dict[str, str], cfg: WFConfig,
               seed: int = 42) -> p9.VariantRun:
    """Phase 9 sec_pit exactly as published (its own panel columns and model)."""
    spec = next(v for v in p9.default_variants() if v.name == "sec_pit")
    if seed == 42 and cfg.n_estimators is None:
        return p9.run_variant(raw_panel, spec, sector_map, train_min=cfg.train_min + cfg.fold_offset,
                              test_days=cfg.test_days, step=cfg.step, embargo=cfg.embargo, n_jobs=cfg.n_jobs)
    # seed / smoke overrides: same model family, different seed or tree count
    orig = p9._fit_predict_lgbm

    def _patched(Xtr, ytr, Xte, n_jobs=4, seed_=seed):
        import lightgbm as lgb
        m = lgb.LGBMRegressor(n_estimators=cfg.n_estimators or 300, max_depth=6, learning_rate=0.05,
                              num_leaves=31, subsample=0.8, colsample_bytree=0.8, reg_alpha=0.1,
                              reg_lambda=0.1, min_child_samples=20, random_state=seed_, verbose=-1,
                              n_jobs=n_jobs)
        m.fit(np.asarray(Xtr, dtype=np.float64), np.asarray(ytr, dtype=np.float64))
        return m.predict(np.asarray(Xte, dtype=np.float64))
    p9._fit_predict_lgbm = _patched
    try:
        return p9.run_variant(raw_panel, spec, sector_map, train_min=cfg.train_min + cfg.fold_offset,
                              test_days=cfg.test_days, step=cfg.step, embargo=cfg.embargo, n_jobs=cfg.n_jobs)
    finally:
        p9._fit_predict_lgbm = orig


def summarize_v2(run: p9.VariantRun, spec: V2Spec, spy: pd.Series, sector_map: dict[str, str],
                 portfolio_rule: str = "phase5", top_k: int = p9.TOP_K) -> dict:
    ic = p9.daily_spearman(run.preds, "pred", "actual")
    fold_ics = [f["mean_ic"] for f in run.folds]
    bt = p9.backtest(run.preds, spy, sector_map, top_k=top_k, weighting=spec.weighting,
                     vol_col="vol", **p9.PORTFOLIO_RULES[portfolio_rule])
    m = {
        "variant": spec.name, "description": spec.description,
        "spec": {k: (list(v) if isinstance(v, tuple) else v) for k, v in asdict(spec).items()},
        "n_folds": len(run.folds),
        "mean_ic": float(np.mean(fold_ics)) if fold_ics else 0.0,
        "ic_hit_rate": float((ic > 0).mean()) if len(ic) else 0.0,
        "ic_tstat_nonoverlap": p9.nonoverlap_tstat(ic),
        "folds": run.folds,
        "regime_ic": p9.regime_ic(ic, spy),
        "eligible": spec.eligible,
        "portfolio_rule": portfolio_rule,
        "backtest": bt,
    }
    m["gate"] = p9.evaluate_gate(m) if "error" not in bt else {"n_passed": 0, "checks": {}, "n_total": 10,
                                                                "research_candidate": False, "production_candidate": False}
    m["scorecard"] = scorecard(m)
    return m


# Stated in every run's meta and report: this pipeline is not on the point-in-time dataset.
LEGACY_DATA_FOUNDATION = {
    "point_in_time": False,
    "note": ("LEGACY, NOT POINT-IN-TIME: ticker-keyed, currently listed symbols (survivorship bias), adjusted "
             "prices, same-close target. The point-in-time dataset is ml.pit_dataset."),
}


def placebo_ic(preds: pd.DataFrame, seed: int = 0) -> float:
    """Mean daily IC after shuffling predictions within each date (should be ~0)."""
    rng = np.random.default_rng(seed)
    d = preds.copy()
    d["pred"] = d.groupby("date")["pred"].transform(lambda s: rng.permutation(s.to_numpy()))
    ic = p9.daily_spearman(d, "pred", "actual")
    return float(ic.mean()) if len(ic) else 0.0


# ── Gate scorecard ───────────────────────────────────────────────────────────

def scorecard(m: dict, th: dict = p9.GATE_THRESHOLDS) -> list[dict]:
    """The 10 gate checks with the measured value and the threshold, for humans/UI."""
    bt, g = m.get("backtest", {}), m.get("gate", {})
    if "error" in bt:
        return []
    reg = m.get("regime_ic", {})
    c = g.get("checks", {})
    rows = [
        ("mean_wf_ic_gt_threshold", m["mean_ic"], f"> {th['promo_min_ic']}", "ic"),
        ("ic_hit_rate_gt_threshold", m["ic_hit_rate"], f"> {th['promo_min_ic_hit_rate']:.0%}", "pct"),
        ("beats_spy_cumulative", bt["cumulative_return"], f"> SPY {bt['spy_cumulative_return']:.1%}", "pct"),
        ("sharpe_gt_spy_sharpe", bt["sharpe"], f"> SPY {bt['spy_sharpe']:.2f}", "num"),
        ("maxdd_lte_spy_maxdd", bt["max_drawdown"], f"|DD| <= SPY {bt['spy_max_drawdown']:.1%}", "pct"),
        ("max_symbol_frequency_ok", bt["max_symbol_frequency"], f"<= {th['promo_max_symbol_freq']:.0%}", "pct"),
        ("max_symbol_return_contribution_ok", bt["max_symbol_return_contribution"],
         f"<= {th['promo_max_symbol_return_contribution']:.0%}", "pct"),
        ("max_sector_return_contribution_ok", bt["max_sector_return_contribution"],
         f"<= {th['promo_max_sector_contribution']:.0%}", "pct"),
        ("correction_regime_ic_ok", reg.get("correction", {}).get("mean_ic"), f"> {th['min_correction_ic']}", "ic"),
        ("regime_positive_fraction_ok", g.get("regime_positive_fraction"),
         f">= {th['min_regime_positive_fraction']:.0%}", "pct"),
    ]
    return [{"key": k, "label": p9.GATE_LABELS[k], "value": v, "threshold": t, "unit": u,
             "passed": bool(c.get(k))} for k, v, t, u in rows]


# ── Orchestration ────────────────────────────────────────────────────────────

ROBUSTNESS = {   # (bag seeds or legacy seed, fold offset in trading days)
    "seed_sets": [(42, 43, 44), (1, 2, 3), (7, 8, 9)],
    "fold_offsets": [0, 21, 42],
}
ROBUSTNESS_PLANS = {
    "v2": ROBUSTNESS,
    # PIT panel: 5 single-model seeds x 3 fold offsets = 15 runs (stricter than v2's 9)
    "pit5x3": {"seed_sets": [(42,), (1,), (7,), (13,), (99,)], "fold_offsets": [0, 21, 42]},
}


# Conditions that must hold on EVERY robustness run, on top of 8/10. A model
# whose predictions carry no cross-sectional information (IC) can still reach
# 8/10 through portfolio construction alone (low-vol tilt, sector caps); that
# is not a forecasting signal, so the IC gate is mandatory for "robust".
MANDATORY_CHECKS = ("mean_wf_ic_gt_threshold",)


def _model_key(spec: V2Spec, cfg: WFConfig) -> tuple:
    """Variants that differ only in portfolio weighting share predictions."""
    return (spec.legacy_phase9, spec.features, spec.target, spec.bag_seeds, spec.sec_lag_days,
            spec.model, spec.composite,
            cfg.train_min, cfg.test_days, cfg.step, cfg.embargo, cfg.fold_offset, cfg.n_estimators,
            cfg.train_every)


def _run_one(spec: V2Spec, panel, raw_panel, sectors, spy, cfg: WFConfig, portfolio_rule: str,
             top_k: int = p9.TOP_K, cache: Optional[dict] = None) -> tuple[dict, p9.VariantRun]:
    key = _model_key(spec, cfg)
    run = cache.get(key) if cache is not None else None
    if run is None:
        if spec.legacy_phase9:
            # Phase 9 used one LightGBM with seed 42 and equal weights
            run = run_legacy(raw_panel, sectors, cfg,
                             seed=42 if spec.bag_seeds == (42, 43, 44) else spec.bag_seeds[0])
        else:
            run = run_v2_variant(panel, spec, sectors, cfg)
        if cache is not None:
            cache[key] = run
    return summarize_v2(run, spec, spy, sectors, portfolio_rule, top_k=top_k), run


def mandatory_ok(s: dict) -> bool:
    checks = s.get("gate", {}).get("checks", {})
    return all(bool(checks.get(k)) for k in MANDATORY_CHECKS)


def robustness(spec: V2Spec, panel, raw_panel, sectors, spy, cfg: WFConfig, portfolio_rule: str,
               primary: dict, plan: dict = ROBUSTNESS,
               progress: Optional[Callable[[str], None]] = None, top_k: int = p9.TOP_K,
               force: bool = False, resid: Optional[pd.DataFrame] = None) -> dict:
    """Re-run *spec* over seed sets x fold offsets. If the primary run already
    fails a mandatory check (or 8/10) the variant cannot be robust, so the
    re-runs are skipped and the record says so -- unless ``force``, which runs
    them anyway to *measure* stability (the verdict rule is unchanged: every
    run must reach 8/10 with the IC gate passing)."""
    req = p9.GATE_THRESHOLDS["promote_threshold"]
    planned = len(plan["seed_sets"]) * len(plan["fold_offsets"])
    runs = []
    skipped = None
    primary_note = None
    if not mandatory_ok(primary):
        skipped = "primary run fails " + ", ".join(
            p9.GATE_LABELS[k] for k in MANDATORY_CHECKS if not primary["gate"]["checks"].get(k))
    elif primary["gate"]["n_passed"] < req:
        skipped = f"primary run below {req}/10"
    if force and skipped:
        primary_note, skipped = skipped, None
    if skipped:
        combos = [(plan["seed_sets"][0], 0)]
    else:
        combos = [(sd, off) for sd in plan["seed_sets"] for off in plan["fold_offsets"]]
    for seeds, off in combos:
        if tuple(seeds) == tuple(plan["seed_sets"][0]) and off == 0:
            s = primary
        else:
            sp = replace(spec, bag_seeds=tuple(seeds))
            s, run_ = _run_one(sp, panel, raw_panel, sectors, spy, replace(cfg, fold_offset=off),
                               portfolio_rule, top_k)
            s["placebo_ic"] = placebo_ic(run_.preds)
            if resid is not None:
                from ml import gate_stats
                s["ff5_residual"] = gate_stats.residual_ic(run_.preds, resid)
        b = s["backtest"]
        row = {"seeds": list(seeds), "fold_offset": off, "gates_passed": s["gate"]["n_passed"],
               "mandatory_ok": mandatory_ok(s),
               "mean_ic": s["mean_ic"], "ic_tstat": s["ic_tstat_nonoverlap"],
               "cum_return": b.get("cumulative_return"), "sharpe": b.get("sharpe"),
               "max_drawdown": b.get("max_drawdown"), "spy_max_drawdown": b.get("spy_max_drawdown"),
               "placebo_ic": s.get("placebo_ic"),
               "ff5_residual_ic": (s.get("ff5_residual") or {}).get("mean_ic"),
               "gate_vector": [bool(s["gate"].get("checks", {}).get(k)) for k in p9.GATE_LABELS],
               "failed": [p9.GATE_LABELS[k] for k, v in s["gate"].get("checks", {}).items() if not v]}
        runs.append(row)
        if progress:
            progress(f"  robustness seeds={seeds} offset={off}: {row['gates_passed']}/10 IC={row['mean_ic']:+.4f}")
    passed = [r["gates_passed"] for r in runs]
    ok = [r["gates_passed"] >= req and r["mandatory_ok"] for r in runs]
    ics = [r["mean_ic"] for r in runs]
    return {"runs": runs, "n_runs": len(runs), "n_planned": planned, "skipped_reason": skipped,
            "forced": bool(force), "primary_note": primary_note,
            "ic_min": float(min(ics)), "ic_median": float(np.median(ics)), "ic_max": float(max(ics)),
            "runs_ic_gt_threshold": int(sum(x > p9.GATE_THRESHOLDS["promo_min_ic"] for x in ics)),
            "mandatory_checks": [p9.GATE_LABELS[k] for k in MANDATORY_CHECKS],
            "min_gates": min(passed), "max_gates": max(passed),
            "median_gates": float(np.median(passed)), "runs_passing": sum(ok),
            "all_pass": skipped is None and all(ok)}


def run_pipeline(*, source: str, sectors_path: str, spy_path: str, out_dir: str,
                 panel_path: Optional[str] = None, ohlcv_path: Optional[str] = None,
                 cache_dir: Optional[str] = None, database_url: Optional[str] = None,
                 variants: Optional[list[V2Spec]] = None, cfg: Optional[WFConfig] = None,
                 portfolio_rule: str = "phase5", robustness_plan: Optional[dict] = None,
                 top_k: int = p9.TOP_K, force_robustness: bool = False,
                 n_trials_cumulative: int = 0,
                 progress: Optional[Callable[[str], None]] = None) -> dict:
    t0 = time.time()
    cfg = cfg or WFConfig()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    if source == "pit":       # sectors / SPY / FF5 travel with the versioned panel
        pdir = Path(panel_path) if Path(panel_path).is_dir() else Path(panel_path).parent
        sectors_path = sectors_path or str(pdir / "sectors.json")
        spy_path = spy_path or str(pdir / "spy.parquet")
    sectors = p9.load_sector_map(sectors_path)
    spy = p9.load_spy_close(spy_path)
    panel, raw_panel, prov = build_dataset(source, sectors, panel_path=panel_path, ohlcv_path=ohlcv_path,
                                           cache_dir=cache_dir, database_url=database_url)
    resid = None
    if "target_ff5" in panel.columns:
        resid = panel[["date", "symbol", "target_ff5"]].dropna()
    n_dates = panel["date"].nunique()
    if n_dates < cfg.train_min + cfg.test_days + HORIZON + cfg.embargo:
        raise ValueError(f"only {n_dates} trading days of history; the walk-forward needs at least "
                         f"{cfg.train_min + cfg.test_days + HORIZON + cfg.embargo}")
    variants = variants or default_v2_variants_for(raw_panel is not None)
    if raw_panel is None:
        variants = [v for v in variants if not v.legacy_phase9]
    summaries, cache = [], {}
    for spec in variants:
        s, run = _run_one(spec, panel, raw_panel, sectors, spy, cfg, portfolio_rule, top_k, cache)
        s["placebo_ic"] = placebo_ic(run.preds)
        if resid is not None:
            from ml import gate_stats
            s["ff5_residual"] = gate_stats.residual_ic(run.preds, resid)
        summaries.append(s)
        (out / f"{spec.name}_summary.json").write_text(json.dumps(p9._jsonable(s), indent=2))
        if progress:
            progress(f"{spec.name}: IC={s['mean_ic']:+.4f} t={s['ic_tstat_nonoverlap']:+.2f} "
                     f"gate={s['gate']['n_passed']}/10")
    valid = [s for s in summaries if "error" not in s["backtest"] and s["eligible"]
             and not s["spec"].get("legacy_phase9")]
    best = max(valid, key=lambda s: s["backtest"]["cumulative_return"]) if valid else summaries[0]
    before = next((s for s in summaries if s["spec"].get("legacy_phase9")), None)
    best_spec = next(v for v in variants if v.name == best["variant"])
    if progress:
        progress(f"best by Phase 7 rule (cum return): {best['variant']} -> robustness")
    rob = robustness(best_spec, panel, raw_panel, sectors, spy, cfg, portfolio_rule, best,
                     robustness_plan or ROBUSTNESS, progress, top_k, force=force_robustness, resid=resid)
    reported = reported_stats(summaries, n_trials_cumulative)
    meta = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "phase": PIT_PHASE if source == "pit" else PHASE, **prov,
            "walk_forward": {**asdict(cfg), "horizon": HORIZON, "purged": True},
            "portfolio_rule": portfolio_rule, "top_k": top_k, "thresholds": p9.GATE_THRESHOLDS,
            "n_variants_tested": len(variants), "runtime_s": None,
            "data_foundation": LEGACY_DATA_FOUNDATION}
    gate_report = promotion_gate(best, rob, meta)
    record = registry_record(best, rob, before, summaries, meta, gate_report)
    record["reported_stats"] = {v: {"ic_p_holm": r["ic_p_holm"],
                                    "ff5_residual_ic": (r.get("ff5_residual") or {}).get("mean_ic"),
                                    "dsr_run": (r.get("dsr_run") or {}).get("dsr"),
                                    "dsr_cumulative": (r.get("dsr_cumulative") or {}).get("dsr")}
                                for v, r in reported["by_variant"].items()}
    meta["runtime_s"] = round(time.time() - t0, 1)
    (out / "gate_report.md").write_text(render_report(summaries, best, before, rob, meta, record)
                                        + render_reported(reported))
    (out / "gate_run.json").write_text(json.dumps(p9._jsonable(
        {"meta": meta, "best": best["variant"], "robustness": rob, "variants": summaries,
         "reported_stats": reported}), indent=2))
    (out / "registry_record.json").write_text(json.dumps(p9._jsonable(record), indent=2))
    (out / "promotion_gate_report.json").write_text(json.dumps(gate_report, indent=2))
    (out / "legacy_evidence.json").write_text(json.dumps(
        {"note": "comparison only, not a gate input: " + LEGACY_VERDICT_REASON,
         "evidence": legacy_evidence(best, rob, meta)}, indent=2))
    return {"meta": meta, "summaries": summaries, "best": best, "before": before,
            "robustness": rob, "record": record, "reported_stats": reported, "promotion_gate": gate_report}


def reported_stats(summaries: list[dict], n_trials_cumulative: int = 0) -> dict:
    """Reported next to the gate, never gated on: Holm-adjusted IC p-values,
    deflated Sharpe (trials = this run's variants, and the cumulative research
    count when given), FF5-residual IC."""
    from ml import gate_stats as gs
    ok = [s for s in summaries if "error" not in s["backtest"]]
    n_reb = {s["variant"]: len(s["backtest"].get("period_returns") or []) for s in ok}
    pv = {s["variant"]: gs.one_sided_p(s["ic_tstat_nonoverlap"], n_reb[s["variant"]]) for s in ok}
    adj = gs.holm(pv) if pv else {}
    srs = []
    for s in ok:
        r = np.asarray(s["backtest"].get("period_returns") or [], dtype=float)
        if len(r) > 2 and r.std(ddof=1) > 0:
            srs.append(r.mean() / r.std(ddof=1))
    v = float(np.var(srs, ddof=1)) if len(srs) > 1 else None
    out = {}
    for s in ok:
        r = s["backtest"].get("period_returns") or []
        row = {"ic_p_one_sided": pv[s["variant"]], "ic_p_holm": adj.get(s["variant"]),
               "dsr_run": gs.deflated_sharpe(r, len(ok), v),
               "ff5_residual": s.get("ff5_residual"), "placebo_ic": s.get("placebo_ic")}
        if n_trials_cumulative:
            row["dsr_cumulative"] = gs.deflated_sharpe(r, n_trials_cumulative, v)
        out[s["variant"]] = row
    return {"by_variant": out, "n_trials_run": len(ok), "n_trials_cumulative": n_trials_cumulative or None,
            "note": "Reported, not gated. Holm over this run's variants; DSR trials = variants in this run "
                    "(and the cumulative research count when given)."}


def render_reported(rep: dict) -> str:
    def f(x, fmt):
        return "—" if x is None else format(x, fmt)
    L = ["", "## Reported statistics (not gated)", "",
         "| Variant | IC p (1-sided) | Holm p | FF5-resid IC | FF5-resid t | Placebo IC | SR/period | DSR (run) | DSR (cumulative) |",
         "|---|---|---|---|---|---|---|---|---|"]
    for v, r in rep["by_variant"].items():
        ff = r.get("ff5_residual") or {}
        d1 = r.get("dsr_run") or {}
        d2 = r.get("dsr_cumulative") or {}
        L.append(f"| {v} | {f(r['ic_p_one_sided'], '.3f')} | {f(r['ic_p_holm'], '.3f')} | "
                 f"{f(ff.get('mean_ic'), '+.4f')} | {f(ff.get('ic_tstat_nonoverlap'), '+.2f')} | "
                 f"{f(r.get('placebo_ic'), '+.4f')} | {f(d1.get('sr'), '.3f')} | {f(d1.get('dsr'), '.3f')} | "
                 f"{f(d2.get('dsr'), '.3f')} |")
    L += ["", f"Trials: {rep['n_trials_run']} in this run"
          + (f", {rep['n_trials_cumulative']} cumulative across research phases" if rep.get("n_trials_cumulative") else "")
          + ". " + rep["note"], ""]
    return "\n".join(L)


def backtest_cost_bps() -> float:
    """Per-side cost ``p9.backtest`` charges on turnover (its default)."""
    import inspect
    return float(inspect.signature(p9.backtest).parameters["cost_bps"].default)


LEGACY_VERDICT_REASON = ("legacy, not point-in-time: this pipeline cannot produce READY. The canonical path is "
                         "ml.research_eval on an authorized ml.pit_dataset dataset.")
# Sections of the legacy evidence that rest on the same-close label (a fill at the signal bar's
# own close) or on the 15 bps entry-side turnover cost: retired as gate inputs.
LEGACY_RETIRED_SECTIONS = ("leakage", "metrics", "cost", "benchmark", "concentration", "regimes", "robustness")


def legacy_evidence(best: dict, rob: dict, meta: dict) -> dict:
    """The evidence this pipeline's numbers would give the 11 gates (``from_gate_pipeline``).
    Kept for comparison with the canonical path only: it is written next to the run as
    ``legacy_evidence.json`` and is NOT a gate input any more."""
    from ml.governance import adapters
    return adapters.from_gate_pipeline(p9._jsonable(best), p9._jsonable(rob), p9._jsonable(meta),
                                       cost_bps_per_side=backtest_cost_bps())


def promotion_gate(best: dict, rob: dict, meta: dict, extra_evidence: Optional[dict] = None) -> dict:
    """The 11-gate promotion report (``ml.governance``) for one legacy variant.

    Behaviour since zone 07: the sections derived from the same-close label or the
    15 bps entry-side costs (``LEGACY_RETIRED_SECTIONS``) are NOT given to the gates;
    only the fold structure is. Those gates are ``not_evaluated`` and the report says
    why in ``data_flags.notes``. ``extra_evidence`` is still merged (a caller with
    canonical evidence), but the record built from this pipeline is never READY
    (``registry_record``)."""
    from ml.governance import adapters, evaluate
    legacy = legacy_evidence(best, rob, meta)
    bundle = {k: v for k, v in legacy.items() if k not in LEGACY_RETIRED_SECTIONS}
    bundle = adapters.merge(bundle, {"data_flags": {"notes": [
        LEGACY_VERDICT_REASON,
        "retired as gate inputs: " + ", ".join(LEGACY_RETIRED_SECTIONS)
        + " (same-close label, 15 bps entry-side turnover costs, survivor universe)"]}})
    return evaluate(adapters.merge(bundle, extra_evidence or {}))


def registry_record(best: dict, rob: dict, before: Optional[dict], summaries: list[dict], meta: dict,
                    gate_report: Optional[dict] = None) -> dict:
    """Machine-readable result the API reads (``research_candidate`` block).

    ``robust`` is the research result (8/10 on every re-run, IC mandatory).
    ``verdict`` is always NOT_READY: this is the legacy, not point-in-time pipeline
    (``verdict_reason``). Before zone 07 it was READY when the research rule and the
    11-gate report both passed."""
    from ml.governance import summary as gate_summary
    req = p9.GATE_THRESHOLDS["promote_threshold"]
    robust = bool(rob["all_pass"]) and best["gate"]["n_passed"] >= req and mandatory_ok(best)
    gate_report = gate_report or promotion_gate(best, rob, meta)
    promotable = False      # legacy data foundation: never READY, whatever the reports say
    return {
        "data_foundation": "legacy_not_point_in_time",
        "verdict_reason": LEGACY_VERDICT_REASON,
        "would_have_been_ready_before_zone07": bool(robust and gate_report["verdict"] == "PASS"),
        "phase": meta.get("phase", PHASE),
        "evaluated_at": meta["generated_at"][:10],
        "model_family": "h20_lightgbm_cross_sectional_ranker",
        "variant": best["variant"],
        "description": best["description"],
        "gates_passed": best["gate"]["n_passed"],
        "gates_total": 10,
        "gates_required": req,
        "robust": robust,
        "robustness": {k: rob.get(k) for k in ("n_runs", "n_planned", "skipped_reason", "mandatory_checks",
                                               "min_gates", "max_gates", "median_gates",
                                               "runs_passing", "all_pass", "forced", "primary_note",
                                               "ic_min", "ic_median", "ic_max", "runs_ic_gt_threshold")},
        "verdict": "READY" if promotable else "NOT_READY",
        "promotion_gate": gate_summary(gate_report),
        "deployed": False,
        "mean_ic": round(best["mean_ic"], 4),
        "ic_tstat_nonoverlap": round(best["ic_tstat_nonoverlap"], 2),
        "placebo_ic": round(best.get("placebo_ic", 0.0), 4),
        "scorecard": best["scorecard"],
        "failed_gates": [r["label"] for r in best["scorecard"] if not r["passed"]],
        "before": ({"variant": before["variant"], "gates_passed": before["gate"]["n_passed"],
                    "mean_ic": round(before["mean_ic"], 4), "scorecard": before["scorecard"]}
                   if before else None),
        "variants": {s["variant"]: s["gate"]["n_passed"] for s in summaries},
        "data": {k: meta.get(k) for k in ("source", "n_symbols", "date_min", "date_max", "ohlcv_sha256_16",
                                          "panel_id", "panel_sha256")},
        "gate_vector": [bool(best["gate"].get("checks", {}).get(k)) for k in p9.GATE_LABELS],
        "oos_period": best["backtest"].get("period"),
        "n_variants_tested": meta["n_variants_tested"],
    }


def publish(record: dict, status_path: Path = STATUS_FILE) -> dict:
    """Write *record* as the research candidate. The served model's verdict is
    untouched: a research candidate is never a served signal until deployed."""
    st = json.loads(status_path.read_text()) if status_path.exists() else {}
    st["research_candidate"] = p9._jsonable(record)
    status_path.write_text(json.dumps(st, indent=2) + "\n")
    return st


# ── Report ───────────────────────────────────────────────────────────────────

def _fmt(v, unit):
    if v is None:
        return "—"
    return f"{v:+.4f}" if unit == "ic" else (f"{v * 100:.1f}%" if unit == "pct" else f"{v:.2f}")


def render_report(summaries, best, before, rob, meta, record) -> str:
    pct = p9._pct
    L = [f"# ML gate report ({meta.get('phase', PHASE)})", "",
         f"Data foundation: {LEGACY_DATA_FOUNDATION['note']}", "",
         f"Generated {meta['generated_at']} · source `{meta['source']}` · {meta['n_symbols']} symbols · "
         f"{meta['date_min']} → {meta['date_max']} · {meta['n_rows']} rows · OHLCV sha256 {meta['ohlcv_sha256_16']}",
         "",
         f"Walk-forward: expanding, purged ({HORIZON}d) + embargo ({meta['walk_forward']['embargo']}d), "
         f"train ≥ {meta['walk_forward']['train_min']}d, test {meta['walk_forward']['test_days']}d. "
         f"Portfolio `{meta['portfolio_rule']}`, top-{meta['top_k']} long-only, 15 bps/side. "
         f"Gate thresholds unchanged from Phase 7 (8/10 required). {meta['n_variants_tested']} variants tested.",
         "", "## Variants (primary run)", "",
         "| Variant | Mean IC | IC t | Placebo IC | IC hit | Cum | SPY | Sharpe | SPY Sh | MaxDD | SPY DD | Gate |",
         "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for s in summaries:
        b = s["backtest"]
        L.append(f"| {s['variant']} | {s['mean_ic']:+.4f} | {s['ic_tstat_nonoverlap']:+.2f} | "
                 f"{s.get('placebo_ic', 0):+.4f} | {pct(s['ic_hit_rate'])} | {pct(b.get('cumulative_return'))} | "
                 f"{pct(b.get('spy_cumulative_return'))} | {b.get('sharpe', 0):.2f} | {b.get('spy_sharpe', 0):.2f} | "
                 f"{pct(b.get('max_drawdown'))} | {pct(b.get('spy_max_drawdown'))} | {s['gate']['n_passed']}/10 |")
    L += ["", f"## Gate scorecard: before (`{before['variant'] if before else '—'}`) vs after (`{best['variant']}`)", "",
          "| # | Condition | Threshold | Before | After |", "|---|---|---|---|---|"]
    bsc = {r["key"]: r for r in (before["scorecard"] if before else [])}
    for i, r in enumerate(best["scorecard"], 1):
        b = bsc.get(r["key"])
        bcell = f"{_fmt(b['value'], b['unit'])} {'PASS' if b['passed'] else 'FAIL'}" if b else "—"
        L.append(f"| {i} | {r['label']} | {r['threshold']} | {bcell} | "
                 f"{_fmt(r['value'], r['unit'])} {'PASS' if r['passed'] else 'FAIL'} |")
    L += ["", f"Primary run: before {before['gate']['n_passed'] if before else '—'}/10, "
              f"after {best['gate']['n_passed']}/10.", "",
          f"## Robustness of `{best['variant']}` ({rob['n_runs']} runs: seed sets × fold offsets)", "",
          "| Seeds | Fold offset | Gate | Mean IC | IC t | Cum | Sharpe | MaxDD (SPY) | Failed |",
          "|---|---|---|---|---|---|---|---|---|"]
    for r in rob["runs"]:
        L.append(f"| {r['seeds']} | +{r['fold_offset']}d | {r['gates_passed']}/10 | {r['mean_ic']:+.4f} | "
                 f"{r['ic_tstat']:+.2f} | {pct(r['cum_return'])} | {(r['sharpe'] or 0):.2f} | "
                 f"{pct(r['max_drawdown'])} ({pct(r['spy_max_drawdown'])}) | {', '.join(r['failed']) or '—'} |")
    L += ["", f"Gate across re-runs: min {rob['min_gates']}/10, median {rob['median_gates']:.0f}/10, "
              f"max {rob['max_gates']}/10; {rob['runs_passing']}/{rob['n_runs']} runs reach 8/10 with "
              f"{', '.join(rob['mandatory_checks'])} passing.", ""]
    if rob.get("skipped_reason"):
        L += [f"Re-runs skipped ({rob['n_runs']} of {rob['n_planned']} planned run): "
              f"{rob['skipped_reason']}, so the variant cannot be robust whatever re-runs would show.", ""]
    L += [
          f"**Verdict: {record['verdict']}** — robust = {record['robust']} (all re-runs ≥ 8/10 and IC gate passing), "
          f"deployed = {record['deployed']}. The served model is unchanged; only a robust and deployed "
          "model may be shown as a signal.", "", f"{record.get('verdict_reason', '')}", ""]
    return "\n".join(L)


# ── CLI ──────────────────────────────────────────────────────────────────────

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="ML gate pipeline v2: data -> WF -> gate -> registry")
    ap.add_argument("--source", choices=["panel", "cache", "postgres", "pit"], default="panel")
    ap.add_argument("--pit-panel", help="versioned PIT panel dir or panel.parquet (source=pit)")
    ap.add_argument("--variants", choices=["v2", "pit"], default=None)
    ap.add_argument("--robustness", choices=sorted(ROBUSTNESS_PLANS), default=None)
    ap.add_argument("--force-robustness", action="store_true",
                    help="run every re-run even if the primary fails (measures stability; verdict rule unchanged)")
    ap.add_argument("--train-every", type=int, default=1)
    ap.add_argument("--n-estimators", type=int, default=None, help="override tree count (smoke runs only)")
    ap.add_argument("--n-trials-cumulative", type=int, default=0)
    ap.add_argument("--track", action="store_true", help="record the run in ml_experiments (+ S3 JSON)")
    ap.add_argument("--panel", help="research panel parquet (source=panel)")
    ap.add_argument("--ohlcv", help="raw OHLCV parquet matching the panel (source=panel)")
    ap.add_argument("--cache-dir", help="directory of <SYM>_5y.parquet files (source=cache)")
    ap.add_argument("--database-url", help="Postgres URL with price_bars (source=postgres)")
    ap.add_argument("--spy")
    ap.add_argument("--sectors")
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--n-jobs", type=int, default=4)
    ap.add_argument("--portfolio-rule", choices=sorted(p9.PORTFOLIO_RULES), default="phase5")
    ap.add_argument("--publish", action="store_true",
                    help="write the registry record into app/services/ml_promotion_status.json")
    a = ap.parse_args(argv)
    warnings.filterwarnings("ignore", message="X does not have valid feature names")
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    if a.source != "pit" and not (a.spy and a.sectors):
        ap.error("--spy and --sectors are required unless --source pit")
    use_pit = a.variants == "pit" or (a.variants is None and a.source == "pit")
    pool = pit_variants() if use_pit else default_v2_variants()
    vs = pool if use_pit else None
    if a.only:
        vs = [v for v in pool if v.name in set(a.only)]
    plan = ROBUSTNESS_PLANS[a.robustness] if a.robustness else None
    res = run_pipeline(source=a.source, sectors_path=a.sectors, spy_path=a.spy, out_dir=a.out,
                       panel_path=a.pit_panel if a.source == "pit" else a.panel, ohlcv_path=a.ohlcv,
                       cache_dir=a.cache_dir, database_url=a.database_url, variants=vs,
                       cfg=WFConfig(n_jobs=a.n_jobs, train_every=a.train_every, n_estimators=a.n_estimators),
                       portfolio_rule=a.portfolio_rule, robustness_plan=plan,
                       force_robustness=a.force_robustness, n_trials_cumulative=a.n_trials_cumulative,
                       progress=print)
    if a.track:
        from ml import experiments
        rec_id = experiments.record_gate_run(res, out_dir=a.out, cli_args=vars(a))
        print(f"tracked experiment {rec_id}")
    rec = res["record"]
    pg = rec["promotion_gate"]
    print(f"BEST {rec['variant']}: research scorecard {rec['gates_passed']}/10 primary, robust min "
          f"{rec['robustness']['min_gates']}/10; promotion gate {pg['gates_passed']}/{pg['gates_total']} "
          f"({pg['gates_not_evaluated']} not evaluated) -> {rec['verdict']}")
    if pg["blocking_gates"]:
        print("  blocking: " + ", ".join(pg["blocking_gates"]))
    if a.publish:
        publish(rec)
        print(f"published research candidate to {STATUS_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
