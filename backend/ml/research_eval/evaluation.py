"""Out-of-sample evaluation of concatenated out-of-fold predictions.

Gate definitions (``ml/governance/gates.py`` and ``configs/promotion_gates.yaml``)
and the code reused for each:

directional_accuracy (G04)
    Share of OOS predictions whose sign equals the sign of the realised label,
    rows with a zero label left out: ``ml.evaluate.compute_metrics`` exactly
    (pooled over every OOS row; this dataset has one horizon, so "mean across
    the evaluated horizons" is that one value). A zero prediction counts as wrong.
information_coefficient (G05)
    Mean over OOS signal dates of the cross-sectional Spearman correlation of
    prediction and realised label: ``ml.phase9_ic.daily_spearman`` per date
    (a date needs ``min_names_per_date`` names and non-constant ranks), then the
    plain mean over dates. The legacy gate pipeline averaged per-fold means
    instead (``mean_ic`` of ``ml.gate_pipeline``); that value is reported as
    ``information_coefficient_fold_mean`` and is not the gate input.
ic_hit_rate (G06)
    Fraction of those OOS dates with an IC > 0 (the gate's "periods" are dates).
icir
    mean / standard deviation (ddof = 1) of the daily IC series. ``ml.metrics``
    computes ICIR with ddof = 0 and three-name dates; its ``RankingMetrics`` are
    reported as diagnostics only.

The IC is always measured against the canonical label (next-session close to
horizon exit close), whatever the model was trained on.
"""
from __future__ import annotations

import math
from datetime import date
from typing import Any, Dict, Mapping, Optional

import numpy as np
import pandas as pd

from ml import phase9_ic as p9
from ml.evaluate import compute_metrics as legacy_compute_metrics
from ml.metrics import compute_ranking_metrics


def _f(v: Any) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def daily_ic(predictions: pd.DataFrame, *, min_names: int, pred_col: str = "pred") -> pd.Series:
    """Cross-sectional Spearman IC per signal date (``ml.phase9_ic.daily_spearman``)."""
    d = predictions.rename(columns={"signal_date": "date"})
    return p9.daily_spearman(d, pred_col, "label", min_names=min_names)


def ic_summary(ic: pd.Series, horizon: int) -> Dict[str, Any]:
    n = int(len(ic))
    if n == 0:
        return {"n_ic_dates": 0, "information_coefficient": None, "ic_hit_rate": None, "icir": None,
                "ic_std": None, "ic_tstat_nonoverlap": None}
    sd = float(ic.std(ddof=1)) if n > 1 else None
    return {"n_ic_dates": n, "information_coefficient": float(ic.mean()), "ic_hit_rate": float((ic > 0).mean()),
            "icir": (float(ic.mean()) / sd) if sd and sd > 0 else None, "ic_std": sd,
            "ic_tstat_nonoverlap": p9.nonoverlap_tstat(ic, horizon=horizon) if n >= 3 else None}


def oos_metrics(predictions: pd.DataFrame, *, horizon: int, min_names: int,
                regimes: Optional[Mapping[date, str]] = None) -> Dict[str, Any]:
    """All metrics of one set of out-of-fold predictions."""
    pred = predictions["pred"].to_numpy(dtype=float)
    label = predictions["label"].to_numpy(dtype=float)
    legacy = legacy_compute_metrics(pred, label)
    ic = daily_ic(predictions, min_names=min_names)
    out: Dict[str, Any] = {
        "n_predictions": int(len(predictions)),
        "n_signal_dates": int(predictions["signal_date"].nunique()),
        "directional_accuracy": _f(legacy.directional_accuracy) if legacy.n_samples else None,
        **ic_summary(ic, horizon),
    }
    folds = []
    for k, g in predictions.groupby("fold", sort=True):
        fic = daily_ic(g, min_names=min_names)
        fl = legacy_compute_metrics(g["pred"].to_numpy(dtype=float), g["label"].to_numpy(dtype=float))
        folds.append({"fold": int(k), "n_predictions": int(len(g)),
                      "directional_accuracy": _f(fl.directional_accuracy) if fl.n_samples else None,
                      **ic_summary(fic, horizon)})
    out["per_fold"] = folds
    fold_ics = [f["information_coefficient"] for f in folds if f["information_coefficient"] is not None]
    out["information_coefficient_fold_mean"] = float(np.mean(fold_ics)) if fold_ics else None
    if regimes is not None:
        out["per_regime"] = regime_breakdown(ic, regimes)
    rm = compute_ranking_metrics(pred, label, dates=predictions["signal_date"].astype(str).to_numpy())
    out["ranking_diagnostics"] = {k: v for k, v in rm.to_dict().items()}
    out["ic_by_date"] = {d.isoformat() if hasattr(d, "isoformat") else str(d): float(v) for d, v in ic.items()}
    return out


def regime_breakdown(ic: pd.Series, regimes: Mapping[date, str]) -> Dict[str, Dict[str, Any]]:
    """Mean IC per regime over the OOS dates that have an IC. ``unknown`` is left out."""
    out: Dict[str, Dict[str, Any]] = {}
    for d, v in ic.items():
        r = regimes.get(d)
        if r is None or r == "unknown":
            continue
        out.setdefault(r, []).append(float(v))
    return {r: {"n_dates": len(v), "mean_ic": float(np.mean(v)), "ic_hit_rate": float(np.mean([x > 0 for x in v]))}
            for r, v in sorted(out.items())}


def regimes_section(per_regime: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    """The ``regimes`` gate section. ``correction_ic`` is present only when some OOS date fell
    in the correction regime: it is never assumed."""
    if not per_regime:
        return {}
    ics = {r: v["mean_ic"] for r, v in per_regime.items()}
    sec: Dict[str, Any] = {"n_regimes": len(ics), "positive_fraction": sum(1 for x in ics.values() if x > 0) / len(ics),
                           "by_regime": {r: dict(v) for r, v in per_regime.items()}}
    if "correction" in ics:
        sec["correction_ic"] = ics["correction"]
    return sec


def prediction_shuffle_placebo(predictions: pd.DataFrame, *, min_names: int, seed: int) -> Optional[float]:
    """The weaker placebo of the legacy pipeline (predictions shuffled within each date, no
    retraining). Reported for comparison; the gate input is the label-permutation retrain."""
    rng = np.random.default_rng(seed)
    d = predictions.copy()
    d["pred"] = d.groupby("signal_date")["pred"].transform(lambda s: rng.permutation(s.to_numpy()))
    ic = daily_ic(d, min_names=min_names)
    return float(ic.mean()) if len(ic) else None


__all__ = ["daily_ic", "ic_summary", "oos_metrics", "prediction_shuffle_placebo", "regime_breakdown",
           "regimes_section"]
