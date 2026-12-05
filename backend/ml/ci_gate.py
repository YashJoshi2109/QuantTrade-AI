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
  READY only if that report passes all 11 gates;
* (zone 07) a legacy run states ``data_foundation: legacy_not_point_in_time``
  and is never READY.

Canonical path (zone 07): with ``--research-db URL --manifest-hash H`` (or the
environment variables ML_RESEARCH_DB_URL and ML_RESEARCH_MANIFEST_HASH) the run
evaluates that point-in-time research dataset with ``ml.research_eval`` instead
(11-gate report, evaluation record in --out). Without both, it runs the legacy
pipeline above and says "legacy, not point-in-time". Either way it writes
``<out>/data_foundation.json``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Optional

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
    if rec["verdict"] == "READY" or rec.get("data_foundation") != "legacy_not_point_in_time":
        errs.append("a legacy (not point-in-time) run produced READY or did not state its data foundation")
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


LEGACY_BANNER = "LEGACY, NOT POINT-IN-TIME: this run cannot produce READY (" + gp.LEGACY_VERDICT_REASON + ")"


def research_dataset_source(research_db: Optional[str], manifest_hash: Optional[str]) -> Optional[tuple]:
    """(database url, manifest hash) of a canonical research dataset when BOTH are given
    (flags, or ML_RESEARCH_DB_URL / ML_RESEARCH_MANIFEST_HASH), else None (legacy run)."""
    db = research_db or os.environ.get("ML_RESEARCH_DB_URL") or None
    mh = manifest_hash or os.environ.get("ML_RESEARCH_MANIFEST_HASH") or None
    return (db, mh) if db and mh else None


def check_canonical(report: dict) -> list[str]:
    """Invariants of a canonical run: an 11-gate report whose verdict is PASS only when all pass."""
    errs = []
    gs = report.get("gates") or []
    if report.get("gates_total") != 11 or len(gs) != 11:
        errs.append("the canonical run did not produce an 11-gate report")
    if report.get("verdict") == "PASS" and any(g.get("status") != "pass" for g in gs):
        errs.append("verdict PASS with a gate that did not pass")
    return errs


def run_canonical(db_url: str, manifest_hash: str, out: str) -> int:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from ml.research_eval.pipeline import evaluate_stored_dataset, write_evaluation_record

    engine = create_engine(db_url)
    session = sessionmaker(bind=engine)()
    try:
        result = evaluate_stored_dataset(session, manifest_hash, progress=print)
    finally:
        session.close()
        engine.dispose()
    write_evaluation_record(result, out)
    rep = result.report
    write_data_foundation(out, {"mode": "canonical_point_in_time", "dataset_manifest_hash": manifest_hash,
                                "verdict": rep["verdict"], "gates": result.summary()["gates"]})
    print(f"CI gate (canonical, point-in-time): 11-gate report {rep['verdict']} ({rep['gates_passed']} pass, "
          f"{rep['gates_failed']} fail, {rep['gates_not_evaluated']} not evaluated)")
    errs = check_canonical(rep)
    for e in errs:
        print("INVARIANT FAILED:", e)
    return 1 if errs else 0


def write_data_foundation(out: str, body: dict) -> None:
    p = Path(out)
    p.mkdir(parents=True, exist_ok=True)
    (p / "data_foundation.json").write_text(json.dumps(body, indent=2))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Gate pipeline CI on a fixed panel")
    ap.add_argument("--research-db", help="database holding a canonical research dataset (ml.research_eval)")
    ap.add_argument("--manifest-hash", help="ml_dataset_manifests hash of that dataset")
    ap.add_argument("--panel-id")
    ap.add_argument("--sha256")
    ap.add_argument("--root", default=str(Path(tempfile.gettempdir()) / "qt-ci-pit-store"))
    ap.add_argument("--synthetic", action="store_true")
    ap.add_argument("--out", default="ci_gate_out")
    ap.add_argument("--robustness", default="pit5x3")
    ap.add_argument("--n-estimators", type=int, default=None)
    ap.add_argument("--track", action="store_true")
    a = ap.parse_args(argv)
    canonical = research_dataset_source(a.research_db, a.manifest_hash)
    if canonical:
        return run_canonical(canonical[0], canonical[1], a.out)
    print(LEGACY_BANNER)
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
    write_data_foundation(a.out, {"mode": "legacy_not_point_in_time", "note": LEGACY_BANNER,
                                  "verdict": res["record"]["verdict"]})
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
