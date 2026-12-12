"""Shadow scorer (skeleton): score the best research candidate every trading day
and track its *live* information coefficient. Nothing it produces is served.

    cd backend
    python -m ml.shadow_scorer --panel <pit_store>/panels/<id> --variant pit_composite \
        --history <dir>   # keeps one JSON per score date; realized IC is filled in later

Each run:
1. Fits the candidate on every labelled row of the panel (labels exist only
   once a row's 20-day forward window has closed, so the fit never sees the
   future) -- composite variants need no fit.
2. Scores the newest date in ``live.parquet`` (rows whose window is still open).
3. For every earlier score date in ``--history`` whose forward window has now
   closed (the date is labelled in the panel), computes the realized Spearman
   IC against the raw forward 20-day log return.
4. Writes ``<history>/<model_id>/<date>.json`` and optionally posts scores + IC
   to ``POST /api/v1/internal/ml/shadow`` (``ML_TRACK_API`` + ``ML_CALLBACK_SECRET``).

Live IC is the only out-of-sample evidence that is not a backtest. The product
rule stays: no ML signal is shown until a model passes the gate *and* has >= 3
months of live IC (``MIN_LIVE_DAYS``).

Known gap (why this is a skeleton): the PIT panel is rebuilt from the offline
store, whose FSDS data arrive once per closed quarter. A daily production run
needs a daily filings feed for the open quarter (the app's EDGAR companyfacts /
submissions loaders) before the fundamental features are current.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from ml import gate_pipeline as gp
from ml import phase9_ic as p9

logger = logging.getLogger("ml.shadow_scorer")
MIN_LIVE_DAYS = 63


def fit_and_score(panel: pd.DataFrame, live: pd.DataFrame, spec: gp.V2Spec, *, train_every: int = 5,
                  n_jobs: int = 4) -> pd.DataFrame:
    """Score the newest live date. Returns symbol, score, rank_pct."""
    day = live["date"].max()
    te = live[live["date"] == day].copy()
    feats = [c for c in spec.features if c in panel.columns]
    if spec.model == "composite":
        s = gp.composite_score(te, spec.composite)
    else:
        tr = panel.dropna(subset=[gp.TARGET_COL])
        dates = np.array(sorted(tr["date"].unique()))
        keep = set(dates[::max(train_every, 1)])
        tr = tr[tr["date"].isin(keep)]
        y = p9.make_target(tr, spec.target, {})
        s = gp._fit_predict_bag(tr[feats].to_numpy(), y.to_numpy(), te[feats].to_numpy(), spec.bag_seeds,
                                gp.WFConfig(n_jobs=n_jobs))
        if spec.model == "ensemble":
            s = 0.5 * p9._per_date_rank(te["date"], s) + 0.5 * gp.composite_score(te, spec.composite)
    out = pd.DataFrame({"symbol": te["symbol"].to_numpy(), "score": np.asarray(s, dtype=float)})
    out["rank_pct"] = out["score"].rank(pct=True)
    out.attrs["score_date"] = str(pd.Timestamp(day).date())
    return out


def realized_ic(panel: pd.DataFrame, scores: pd.DataFrame, score_date: str, min_names: int = 10) -> Optional[dict]:
    lab = panel[panel["date"] == pd.Timestamp(score_date)][["symbol", gp.TARGET_COL]]
    d = scores.merge(lab, on="symbol", how="inner").dropna()
    if len(d) < min_names:
        return None
    ic = float(d["score"].rank().corr(d[gp.TARGET_COL].rank()))
    return {"score_date": score_date, "horizon": gp.HORIZON, "ic": ic, "n_names": int(len(d))}


def run(panel_dir: str, variant: str, history: str, *, model_id: Optional[str] = None, post: bool = True) -> dict:
    pdir = Path(panel_dir)
    meta = json.loads((pdir / "meta.json").read_text())
    panel = pd.read_parquet(pdir / "panel.parquet")
    live = pd.read_parquet(pdir / "live.parquet")
    spec = next(v for v in gp.pit_variants() if v.name == variant)
    mid = model_id or f"{variant}@{meta['panel_id']}"[:80]
    hdir = Path(history) / mid.replace("/", "_").replace("@", "_")
    hdir.mkdir(parents=True, exist_ok=True)
    sc = fit_and_score(panel, live, spec)
    day = sc.attrs["score_date"]
    (hdir / f"{day}.json").write_text(json.dumps({"model_id": mid, "score_date": day, "variant": variant,
                                                  "panel_sha256": meta.get("sha256"),
                                                  "scores": sc.to_dict("records")}))
    ics = []
    for f in sorted(hdir.glob("*.json")):
        rec = json.loads(f.read_text())
        if rec.get("ic") is not None:
            ics.append(rec["ic"])
            continue
        r = realized_ic(panel, pd.DataFrame(rec["scores"]), rec["score_date"])
        if r:
            rec["ic"] = r
            f.write_text(json.dumps(rec))
            ics.append(r)
    out = {"model_id": mid, "score_date": day, "n_scored": int(len(sc)), "ic_days": len(ics),
           "mean_live_ic": float(np.mean([r["ic"] for r in ics])) if ics else None,
           "eligible_to_show": False,   # gate not passed; and even then needs MIN_LIVE_DAYS of live IC
           "min_live_days": MIN_LIVE_DAYS}
    api = os.getenv("ML_TRACK_API")
    if post and api:
        import requests
        body = {"model_id": mid,
                "scores": [{"score_date": day, **{k: (None if isinstance(v, float) and not np.isfinite(v) else v)
                                                  for k, v in r.items()}} for r in sc.to_dict("records")],
                "ic": ics}
        r = requests.post(f"{api.rstrip('/')}/api/v1/internal/ml/shadow", json=body, timeout=60,
                          headers={"X-ML-Callback-Secret": os.getenv("ML_CALLBACK_SECRET", "")})
        out["posted"] = r.status_code
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Shadow-score the research candidate (never served)")
    ap.add_argument("--panel", required=True)
    ap.add_argument("--variant", default="pit_composite")
    ap.add_argument("--history", required=True)
    ap.add_argument("--model-id")
    ap.add_argument("--no-post", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    print(json.dumps(run(a.panel, a.variant, a.history, model_id=a.model_id, post=not a.no_post)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
