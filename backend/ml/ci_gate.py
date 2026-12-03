"""Gate pipeline as CI: run the unchanged 10-point gate on a fixed panel and
check the pipeline's own invariants. A model failing the gate is the expected
outcome and never fails CI; a broken pipeline does.

    cd backend
    python -m ml.ci_gate --panel-id <pinned id> --sha256 <pinned sha>   # fixed small panel from S3
    python -m ml.ci_gate --synthetic                                      # no S3 access: mechanics only

Invariants checked (exit 1 if violated):
* every variant produced predictions and a 10-check gate vector;
* placebo IC (predictions shuffled within each date) is ~0 for every variant
  (|placebo| < 0.02): a larger value means the IC computation is leaking;
* the panel's sha256 matches the pinned one (the "fixed" panel really is fixed);
* the verdict is NOT_READY unless the robustness rule holds (never READY by accident);
* the run carries an 11-gate promotion report (ml.governance) and the verdict is
  READY only if that report passes all 11 gates.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

from ml import gate_pipeline as gp
from ml import pit_features as pf
from ml.pit_store import PitStore, save_panel, sha256_file

PLACEBO_MAX = 0.02


def synthetic_panel(root: Path, n_sym: int = 60, n_days: int = 1500, seed: int = 0) -> Path:
    """Random-walk prices; one PIT-style column carries a weak real signal."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2016-01-04", periods=n_days)
    sig = rng.normal(size=(n_days, n_sym))
    r = rng.normal(0.0003, 0.015, (n_days, n_sym))
    r[20:] += 0.0008 * sig[:-20]                                  # signal known 20d before the return
    close = 50 * np.exp(np.cumsum(r, axis=0))
    syms = [f"S{i:03d}" for i in range(n_sym)]
    ohlcv = pd.DataFrame({"symbol": np.repeat(syms, n_days), "date": np.tile(dates, n_sym),
                          "close": close.T.ravel(), "volume": 1e6})
    ohlcv[["open", "high", "low"]] = np.nan
    sectors = {s: ["Tech", "Energy", "Health", "Finance", "Retail"][i % 5] for i, s in enumerate(syms)}
    feats = gp.compute_features(ohlcv, sectors)
    sig_long = pd.DataFrame(sig, index=dates, columns=syms).stack().rename("sue_x_recency").reset_index()
    sig_long.columns = ["date", "symbol", "sue_x_recency"]
    feats = feats.merge(sig_long, on=["date", "symbol"], how="left")
    for c in pf.PIT_FEATURES:
        if c not in feats:
            feats[c] = np.nan
    panel, _ = gp.p9.clean_panel(feats)
    store = PitStore(root)
    rec = save_panel(store, panel, {"kind": "synthetic", "n_symbols": n_sym, "seed": seed})
    d = store.root / "panels" / rec["panel_id"]
    spy = pd.DataFrame({"Close": 100 * np.exp(np.cumsum(r.mean(axis=1)))}, index=dates)
    spy.to_parquet(d / "spy.parquet")
    (d / "sectors.json").write_text(json.dumps({s: {"sector": v} for s, v in sectors.items()}))
    return d


def check(res: dict, pinned_sha: str | None, panel_dir: Path) -> list[str]:
    errs = []
    for s in res["summaries"]:
        if "error" in s["backtest"]:
            errs.append(f"{s['variant']}: no backtest ({s['backtest']['error']})")
        if len(s["gate"].get("checks", {})) != 10:
            errs.append(f"{s['variant']}: gate vector has {len(s['gate'].get('checks', {}))} checks, not 10")
        if abs(s.get("placebo_ic") or 0.0) >= PLACEBO_MAX:
            errs.append(f"{s['variant']}: placebo IC {s['placebo_ic']:+.4f} (>= {PLACEBO_MAX}): IC is leaking")
    rec = res["record"]
    if rec["verdict"] == "READY" and not (rec["robust"] and res["robustness"]["all_pass"]):
        errs.append("verdict READY without a passing robustness rule")
    pg = rec.get("promotion_gate") or {}
    if pg.get("gates_total") != 11 or len(pg.get("gates") or {}) != 11:
        errs.append("no 11-gate promotion report on the record")
    if rec["verdict"] == "READY" and pg.get("verdict") != "PASS":
        errs.append("verdict READY without a passing 11-gate promotion report")
    if pinned_sha:
        got = sha256_file(panel_dir / "panel.parquet")
        if got != pinned_sha:
            errs.append(f"panel sha256 {got[:16]} != pinned {pinned_sha[:16]}")
    return errs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Gate pipeline CI on a fixed panel")
    ap.add_argument("--panel-id")
    ap.add_argument("--sha256")
    ap.add_argument("--root", default=str(Path(tempfile.gettempdir()) / "qt-ci-pit-store"))
    ap.add_argument("--synthetic", action="store_true")
    ap.add_argument("--out", default="ci_gate_out")
    ap.add_argument("--robustness", default="pit5x3")
    ap.add_argument("--n-estimators", type=int, default=None)
    ap.add_argument("--track", action="store_true")
    a = ap.parse_args(argv)
    pinned = a.sha256
    if a.synthetic or not a.panel_id:
        pdir, pinned = synthetic_panel(Path(a.root)), None
        source = "ci_synthetic"
    else:
        store = PitStore(a.root)
        pdir, source = store.root / "panels" / a.panel_id, "ci_small"
        local = pdir / "panel.parquet"
        if not (local.exists() and (not pinned or sha256_file(local) == pinned)):
            store.pull(f"panels/{a.panel_id}")
    cfg = gp.WFConfig(n_jobs=4, train_every=5, n_estimators=a.n_estimators,
                      train_min=504 if a.synthetic or not a.panel_id else 756)
    res = gp.run_pipeline(source="pit", sectors_path=None, spy_path=None, out_dir=a.out, panel_path=str(pdir),
                          variants=gp.pit_variants(), cfg=cfg, robustness_plan=gp.ROBUSTNESS_PLANS[a.robustness],
                          force_robustness=True, progress=print)
    errs = check(res, pinned, pdir)
    if a.track and source == "ci_small":
        from ml import experiments
        print("tracked", experiments.record_gate_run(res, out_dir=a.out, source=source,
                                                      cli_args={"panel_id": a.panel_id, "ci": True}))
    rec = res["record"]
    pg = rec.get("promotion_gate") or {}
    print(f"CI gate: best {rec['variant']} research scorecard {rec['gates_passed']}/10, promotion gate "
          f"{pg.get('gates_passed')}/{pg.get('gates_total')} -> {rec['verdict']} "
          f"(IC {rec['mean_ic']:+.4f}, placebo {rec['placebo_ic']:+.4f})")
    for e in errs:
        print("INVARIANT FAILED:", e)
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
