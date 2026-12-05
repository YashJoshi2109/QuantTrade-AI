"""L4 features at the signal cutoff, built only from the predictive information view.

Every builder here takes ``data.security_master.market_data.PredictiveView``
objects and nothing else that carries market data. ``require_predictive``
refuses a ``RealizedReturn`` (or anything else) at run time, and the signatures
are typed for a static checker: the realized view cannot be passed.

Price / volume features (ported from ``ml.gate_pipeline.compute_features``)
---------------------------------------------------------------------------
Same formulas, computed per security on the series the view derives at the
cutoff: raw bars dated on or before the cutoff, back-adjusted with the
corporate actions KNOWN at the cutoff (``PredictiveView.adjusted()``). Share
volume is put on the same split basis with the split and stock-dividend ratios
of those actions; dollar volume is raw close x raw volume, which no adjustment
changes. A dividend that became known after the cutoff is not in the series.

Not ported, with the reason:

* price and volume LEVELS of ``ml.dataset.compute_features`` (Close, Volume,
  SMA_20, SMA_50, EMA_9, EMA_21, MACD, MACD_Signal, ATR_14, Volume_SMA_20): a
  level is not comparable across securities and changes with every later
  back-adjustment
* market-relative features (beta_60d, idio_vol_60d, mkt_vol_60d, mkt_ret_20d,
  Returns_vs_SPY): they need a point-in-time market series, which this
  package does not build yet

The look-back is the last ``MAX_WINDOW_BARS`` bars of the view; exponentially
weighted features (rsi_14) are seeded inside that window.

SEC-filing features (``ml.pit_features``, connected through the security ID)
----------------------------------------------------------------------------
The existing functions join on the issuer CIK with ``available_at <= 09:30 ET``
on the signal date. Here the CIK of a row is the one validated CIK mapping of
its SECURITY ID that was valid and known on the signal date (pinned by the
snapshot); no ticker is involved. The as-traded price is the raw close of the
view's own cutoff bar.

Availability rule per feature
-----------------------------
``FeatureSpec.cutoff`` names the latest moment a value of that feature may
have become knowable, and ``availability_rule`` says what timestamp is
recorded for it. Every built row carries that timestamp per feature; the
strict adapter and the timing audit compare it with the cutoff.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from data.security_master.corporate_actions import ActionType
from data.security_master.market_data import PredictiveView, require_predictive
from ml import pit_features as legacy_sec
from ml.pit_dataset import timing

FEATURE_SET_VERSION = "pit-features/1.0.0"
MAX_WINDOW_BARS = 504

FAMILY_PRICE_VOLUME = "price_volume"
FAMILY_SEC_FUNDAMENTAL = "sec_fundamental"
FAMILY_SEC_13F = "sec_13f"


@dataclass(frozen=True)
class FeatureSpec:
    name: str
    family: str
    version: str
    cutoff: str                 # timing.CUTOFF_SESSION_CLOSE | timing.CUTOFF_PRE_OPEN
    availability_rule: str
    origin: str                 # the legacy definition it was ported from / wraps
    lookback_bars: Optional[int] = None

    def to_dict(self) -> Dict[str, object]:
        return {"name": self.name, "family": self.family, "version": self.version, "cutoff": self.cutoff,
                "availability_rule": self.availability_rule, "origin": self.origin,
                "lookback_bars": self.lookback_bars}


_PV_RULE = ("the later of: the close of the last raw bar used (the signal session), and the close of the "
            "known_at date of every corporate action applied inside the look-back window")
_FILING_RULE = "EDGAR acceptance time (available_at) of the latest filing used; must be <= 09:30 ET on the signal date"
_VALUATION_RULE = ("the later of: available_at of the latest filing used (itself <= 09:30 ET on the signal date) "
                   "and the close of the signal session, whose raw close is the price")
_BREADTH_RULE = "13F report period end + 45 days, 18:00 ET (available_at of the breadth record); <= 09:30 ET on the signal date"

_PV_LOOKBACK = {
    "momentum_5d": 6, "momentum_20d": 21, "momentum_60d": 61, "momentum_120d": 121, "mom_12_1": 253,
    "rsi_14": MAX_WINDOW_BARS, "volume_zscore_20d": 20, "price_to_52w_high": 252, "price_to_52w_low": 252,
    "realized_vol_20d": 21, "bb_position": 20, "dist_ma50": 50, "dist_ma200": 200, "vol_60d": 61,
    "vol_ratio_20_60": 61, "downside_vol_60d": 61, "max_ret_20d": 21, "amihud_20d": 21, "dollar_volume_z60": 60,
}
PRICE_VOLUME_FEATURES: Tuple[str, ...] = tuple(_PV_LOOKBACK)

_VALUATION = ("ep", "bp", "fcf_ev", "ep_sr", "bp_sr", "fcf_ev_sr")
_EARNINGS_EVENT = ("sue", "days_since_earn", "sue_x_recency")
SEC_FUNDAMENTAL_FEATURES: Tuple[str, ...] = tuple(legacy_sec.FUNDAMENTAL_FEATURES)
SEC_13F_FEATURES: Tuple[str, ...] = tuple(legacy_sec.F13_FEATURES)

FEATURE_SPECS: Dict[str, FeatureSpec] = {}
for _n, _lb in _PV_LOOKBACK.items():
    FEATURE_SPECS[_n] = FeatureSpec(_n, FAMILY_PRICE_VOLUME, "1", timing.CUTOFF_SESSION_CLOSE, _PV_RULE,
                                    "ml.gate_pipeline.compute_features", _lb)
for _n in SEC_FUNDAMENTAL_FEATURES:
    _val = _n in _VALUATION
    FEATURE_SPECS[_n] = FeatureSpec(
        _n, FAMILY_SEC_FUNDAMENTAL, "1", timing.CUTOFF_SESSION_CLOSE if _val else timing.CUTOFF_PRE_OPEN,
        _VALUATION_RULE if _val else _FILING_RULE, "ml.pit_features.fundamental_features")
for _n in SEC_13F_FEATURES:
    FEATURE_SPECS[_n] = FeatureSpec(_n, FAMILY_SEC_13F, "1", timing.CUTOFF_PRE_OPEN, _BREADTH_RULE,
                                    "ml.pit_features.breadth_events")


def feature_specs(names: Sequence[str]) -> List[FeatureSpec]:
    unknown = [n for n in names if n not in FEATURE_SPECS]
    if unknown:
        raise KeyError(f"unknown feature(s): {unknown}")
    return [FEATURE_SPECS[n] for n in names]


@dataclass(frozen=True)
class FeatureValues:
    """The features of one (security, signal date) and when each became knowable."""
    security_id: str
    signal_date: date
    values: Dict[str, float]
    available_at: Dict[str, Optional[datetime]]      # None exactly where the value is NaN
    window_start: Optional[date]                     # first raw bar of the look-back window


# ---------------------------------------------------------------------------
# Price / volume
# ---------------------------------------------------------------------------

def _split_adjusted_volume(view: PredictiveView, frame: pd.DataFrame) -> np.ndarray:
    """Raw share volume on the share basis of the last bar, using the split and
    stock-dividend ratios of the actions the view knows."""
    dates = list(frame["date"])
    factor = np.ones(len(dates))
    for a in view.actions:
        if a.action_type is ActionType.SPLIT:
            ratio = a.ratio
        elif a.action_type is ActionType.STOCK_DIVIDEND:
            ratio = 1.0 + a.ratio
        else:
            continue
        if not dates or not (dates[0] < a.effective_date <= dates[-1]):
            continue
        factor[[d < a.effective_date for d in dates]] *= ratio
    return frame["volume"].to_numpy(dtype=float) * factor


def _rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def _price_volume_table(C: pd.Series, V: pd.Series, DV: pd.Series) -> pd.DataFrame:
    """The ported formulas, on one security's series (C adjusted close, V split-adjusted
    volume, DV raw dollar volume). Row i uses rows <= i only."""
    C = C.where(C > 0)
    lc = np.log(C)
    r1 = lc.diff()
    f: Dict[str, pd.Series] = {}
    for n in (5, 20, 60, 120):
        f[f"momentum_{n}d"] = lc - lc.shift(n)
    f["mom_12_1"] = lc.shift(21) - lc.shift(252)
    f["rsi_14"] = _rsi(C)
    lv = np.log1p(V)
    f["volume_zscore_20d"] = (lv - lv.rolling(20).mean()) / lv.rolling(20).std()
    f["price_to_52w_high"] = C / C.rolling(252, min_periods=126).max()
    f["price_to_52w_low"] = C / C.rolling(252, min_periods=126).min()
    f["realized_vol_20d"] = r1.rolling(20).std() * math.sqrt(252)
    ma20, sd20 = C.rolling(20).mean(), C.rolling(20).std()
    f["bb_position"] = (C - (ma20 - 2 * sd20)) / (4 * sd20)
    f["dist_ma50"] = C / C.rolling(50).mean() - 1
    f["dist_ma200"] = C / C.rolling(200, min_periods=150).mean() - 1
    f["vol_60d"] = r1.rolling(60).std() * math.sqrt(252)
    f["vol_ratio_20_60"] = f["realized_vol_20d"] / f["vol_60d"]
    f["downside_vol_60d"] = np.sqrt((r1.clip(upper=0) ** 2).rolling(60).mean() * 252)
    f["max_ret_20d"] = r1.rolling(20).max()
    f["amihud_20d"] = np.log1p((r1.abs() / DV.replace(0, np.nan)).rolling(20).mean() * 1e9)
    ldv = np.log1p(DV)
    f["dollar_volume_z60"] = (ldv - ldv.rolling(60).mean()) / ldv.rolling(60).std()
    return pd.DataFrame(f)[list(PRICE_VOLUME_FEATURES)].replace([np.inf, -np.inf], np.nan)


def price_volume_features(view: PredictiveView, calendar, names: Optional[Sequence[str]] = None) -> FeatureValues:
    """Price / volume features of one security at the view's cutoff.

    Every value is NaN (and has no availability time) when the view has no bar
    on its cutoff date: a feature "as of t" from a stale last bar would be a
    different quantity."""
    view = require_predictive(view)
    names = list(names) if names is not None else list(PRICE_VOLUME_FEATURES)
    bad = [n for n in names if n not in _PV_LOOKBACK]
    if bad:
        raise KeyError(f"not price/volume features: {bad}")
    nan = FeatureValues(view.security_id, view.cutoff, {n: math.nan for n in names}, {n: None for n in names}, None)
    if not view.bars or view.bars[-1].bar_date != view.cutoff:
        return nan
    frame = view.adjusted().tail(MAX_WINDOW_BARS).reset_index(drop=True)
    volume = _split_adjusted_volume(view, frame)
    table = _price_volume_table(
        frame["adj_close"].astype(float), pd.Series(volume),
        frame["close"].astype(float) * frame["volume"].astype(float))
    last = table.iloc[-1]
    first_bar, last_bar = frame["date"].iloc[0], frame["date"].iloc[-1]
    known = [timing.date_knowledge(calendar, last_bar)]
    known += [timing.date_knowledge(calendar, a.known_at) for a in view.actions
              if first_bar < a.effective_date <= last_bar]
    available = max(known)
    values = {n: float(last[n]) for n in names}
    return FeatureValues(view.security_id, view.cutoff, values,
                         {n: (None if math.isnan(v) else available) for n, v in values.items()}, first_bar)


# ---------------------------------------------------------------------------
# SEC filings, through the security ID
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SecFilingSource:
    """The SEC inputs of ``ml.pit_features``: per-filing fundamental snapshots
    (``pit_features.filing_snapshots``) and, optionally, 13F breadth records
    (``pit_features.breadth_events``). Both carry ``available_at``.

    These frames live outside the pinned snapshot, so their content hash goes
    into the dataset manifest and a rebuild must be given the same frames."""
    filing_snapshots: pd.DataFrame
    breadth_events: Optional[pd.DataFrame] = None

    @property
    def feature_names(self) -> Tuple[str, ...]:
        return SEC_FUNDAMENTAL_FEATURES + (SEC_13F_FEATURES if self.breadth_events is not None else ())

    def content_hash(self) -> str:
        h = hashlib.sha256()
        for name, df in (("filing_snapshots", self.filing_snapshots), ("breadth_events", self.breadth_events)):
            h.update(f"|{name}|".encode())
            if df is not None:
                h.update(df.sort_index(axis=1).to_csv(index=False, date_format="%Y-%m-%dT%H:%M:%S%z").encode())
        return h.hexdigest()


def _aware(ts) -> Optional[datetime]:
    if ts is None or pd.isna(ts):
        return None
    return pd.Timestamp(ts).to_pydatetime().replace(tzinfo=timezone.utc)   # asof_join keeps naive UTC


def sec_filing_features(views: Sequence[PredictiveView],
                        cik_by_security: Mapping[Tuple[str, date], Optional[str]],
                        source: SecFilingSource, calendar) -> List[FeatureValues]:
    """SEC-filing features for a set of (security, cutoff) views, one result per view, same order.

    ``cik_by_security`` maps (security_id, cutoff date) to the issuer CIK that
    was validly mapped to the security on that date, or None. Cross-sectional
    features (sector ranks, per-date winsorising) are computed over exactly the
    views passed, so the caller passes the whole universe of each date."""
    views = [require_predictive(v) for v in views]
    names = list(source.feature_names)
    empty = [FeatureValues(v.security_id, v.cutoff, {n: math.nan for n in names}, {n: None for n in names}, None)
             for v in views]
    rows = []
    for i, v in enumerate(views):
        cik = cik_by_security.get((v.security_id, v.cutoff))
        bar = v.bar(v.cutoff)
        if cik is None or bar is None:
            continue
        rows.append({"symbol": v.security_id, "cik": str(cik), "date": pd.Timestamp(v.cutoff),
                     "raw_close": float(bar.close), "_view": i})
    if not rows or source.filing_snapshots.empty:
        return empty
    grid = pd.DataFrame(rows)
    snaps = source.filing_snapshots.copy()
    snaps["cik"] = snaps["cik"].astype(str)
    g = legacy_sec.fundamental_features(grid, snaps)
    avail_all = legacy_sec.asof_join(grid, snaps, "cik", [])["_avail"]
    avail_earn = legacy_sec.asof_join(grid, snaps[snaps["earn_event"].astype(bool)], "cik", [])["_avail"]
    avail_breadth = None
    if source.breadth_events is not None:
        b = source.breadth_events.copy()
        b["cik"] = b["cik"].astype(str)
        joined = legacy_sec.asof_join(grid, b, "cik", list(SEC_13F_FEATURES))
        for c in SEC_13F_FEATURES:
            g[c] = joined[c].to_numpy()
        avail_breadth = joined["_avail"]

    out = list(empty)
    for k in range(len(grid)):
        v = views[int(grid["_view"].iloc[k])]
        close_time = timing.session_close(calendar, v.cutoff) if calendar.is_session(v.cutoff) else None
        values: Dict[str, float] = {}
        available: Dict[str, Optional[datetime]] = {}
        for n in names:
            x = g[n].iloc[k]
            x = float(x) if x is not None and not pd.isna(x) else math.nan
            values[n] = x
            if math.isnan(x):
                available[n] = None
                continue
            if n in SEC_13F_FEATURES:
                when = _aware(avail_breadth.iloc[k])
            elif n in _EARNINGS_EVENT:
                when = _aware(avail_earn.iloc[k])
            else:
                when = _aware(avail_all.iloc[k])
            if n in _VALUATION and when is not None and close_time is not None:
                when = max(when, close_time)
            available[n] = when
        out[int(grid["_view"].iloc[k])] = FeatureValues(v.security_id, v.cutoff, values, available, None)
    return out


__all__ = ["FAMILY_PRICE_VOLUME", "FAMILY_SEC_13F", "FAMILY_SEC_FUNDAMENTAL", "FEATURE_SET_VERSION",
           "FEATURE_SPECS", "FeatureSpec", "FeatureValues", "MAX_WINDOW_BARS", "PRICE_VOLUME_FEATURES",
           "SEC_13F_FEATURES", "SEC_FUNDAMENTAL_FEATURES", "SecFilingSource", "feature_specs",
           "price_volume_features", "sec_filing_features"]
