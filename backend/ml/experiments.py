"""Experiment tracking for the gate pipeline: one record per run.

``record_gate_run(result)`` builds a JSON record (panel sha256, features,
seeds, 10-point gate vector per variant, metrics, robustness) and writes it to:

1. ``<out_dir>/experiment.json`` (always)
2. ``s3://$ML_S3_BUCKET/experiments/<id>.json`` when ``ML_TRACK_S3=1``
3. the ``ml_experiments`` table, either directly (``ML_TRACK_DB=1``, uses the
   app's DATABASE_URL) or through the backend's internal endpoint
   ``POST /api/v1/internal/ml/experiments`` (``ML_TRACK_API=<base url>`` +
   ``ML_CALLBACK_SECRET``), which is what CI uses.

Nothing here can change what is served: a record is research metadata only.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger("ml.experiments")


def _git_sha() -> Optional[str]:
    sha = os.getenv("GITHUB_SHA")
    if sha:
        return sha[:40]
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5,
                              cwd=Path(__file__).resolve().parent).stdout.strip()[:40] or None
    except Exception:
        return None


def build_record(res: Dict[str, Any], *, source: str = "local", cli_args: Optional[dict] = None) -> Dict[str, Any]:
    from ml import phase9_ic as p9
    meta, rec, rob = res["meta"], res["record"], res["robustness"]
    rep = (res.get("reported_stats") or {}).get("by_variant", {})
    variants = {}
    for s in res["summaries"]:
        checks = s["gate"].get("checks", {})
        ff = s.get("ff5_residual") or {}
        variants[s["variant"]] = {
            "mean_ic": s["mean_ic"], "ic_tstat": s["ic_tstat_nonoverlap"], "ic_hit_rate": s["ic_hit_rate"],
            "placebo_ic": s.get("placebo_ic"), "ff5_residual_ic": ff.get("mean_ic"),
            "gates_passed": s["gate"]["n_passed"], "gate_vector": [bool(checks.get(k)) for k in p9.GATE_LABELS],
            "features": s["spec"].get("features"), "model": s["spec"].get("model", "lgbm"),
            "cum_return": s["backtest"].get("cumulative_return"), "sharpe": s["backtest"].get("sharpe"),
            "ic_p_holm": (rep.get(s["variant"]) or {}).get("ic_p_holm"),
            "dsr_run": ((rep.get(s["variant"]) or {}).get("dsr_run") or {}).get("dsr"),
        }
    best = res["best"]
    cfg = meta.get("walk_forward", {})
    key = json.dumps({"cfg": cfg, "variants": sorted(variants)}, sort_keys=True, default=str)
    sha = (meta.get("panel_sha256") or meta.get("ohlcv_sha256_16") or "nopanel")[:8]
    rid = f"gate-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{sha}-{hashlib.sha1(key.encode()).hexdigest()[:6]}"
    bv = variants[best["variant"]]
    return {
        "id": rid, "kind": "gate_run", "source": source, "phase": meta.get("phase"), "git_sha": _git_sha(),
        "panel_id": meta.get("panel_id"), "panel_sha256": meta.get("panel_sha256") or meta.get("ohlcv_sha256_16"),
        "n_symbols": meta.get("n_symbols"), "date_min": meta.get("date_min"), "date_max": meta.get("date_max"),
        "variants": variants, "best_variant": best["variant"], "gate_vector": bv["gate_vector"],
        "gates_passed": rec["gates_passed"], "verdict": rec["verdict"], "robust": bool(rec["robust"]),
        "mean_ic": rec["mean_ic"], "ic_tstat": rec["ic_tstat_nonoverlap"], "placebo_ic": rec.get("placebo_ic"),
        "ff5_residual_ic": bv.get("ff5_residual_ic"),
        "robustness": {**{k: v for k, v in rob.items() if k != "runs"},
                       "runs": [{k: r.get(k) for k in ("seeds", "fold_offset", "gates_passed", "mean_ic", "ic_tstat",
                                                       "placebo_ic", "ff5_residual_ic", "gate_vector")}
                                for r in rob.get("runs", [])]},
        "metrics": {"reported": rep, "oos_period": rec.get("oos_period"),
                    "n_variants_tested": rec.get("n_variants_tested"),
                    "promotion_gate": rec.get("promotion_gate")},
        "seeds": sorted({tuple(r["seeds"]) for r in rob.get("runs", [])}) or None,
        "features": best["spec"].get("features"),
        "config": {"walk_forward": cfg, "portfolio_rule": meta.get("portfolio_rule"), "top_k": meta.get("top_k"),
                   "thresholds": meta.get("thresholds"), "cli": {k: v for k, v in (cli_args or {}).items()
                                                                if k not in ("database_url",)}},
        "runtime_s": meta.get("runtime_s"),
    }


def _jsonable(o):
    from ml.phase9_ic import _jsonable as j
    return j(o)


def upsert_db(rec: Dict[str, Any], session_factory=None) -> None:
    from app.models.ml_experiment import MLExperiment
    if session_factory is None:
        from app.db.database import SessionLocal as session_factory   # noqa: N813
    db = session_factory()
    try:
        cols = {c.name for c in MLExperiment.__table__.columns}
        row = db.get(MLExperiment, rec["id"]) or MLExperiment(id=rec["id"])
        for k, v in rec.items():
            if k in cols and k != "created_at":
                setattr(row, k, _jsonable(v))
        db.add(row)
        db.commit()
    finally:
        db.close()


def record_gate_run(res: Dict[str, Any], *, out_dir: str, cli_args: Optional[dict] = None,
                    source: Optional[str] = None) -> str:
    rec = _jsonable(build_record(res, source=source or os.getenv("ML_TRACK_SOURCE", "local"), cli_args=cli_args))
    p = Path(out_dir) / "experiment.json"
    p.write_text(json.dumps(rec, indent=2, default=str))
    if os.getenv("ML_TRACK_S3") == "1":
        try:
            from ml.s3_artifacts import _get_bucket, _get_s3_client
            key = f"experiments/{rec['id']}.json"
            _get_s3_client().put_object(Bucket=_get_bucket(), Key=key, Body=p.read_bytes(),
                                        ContentType="application/json")
            rec["artifact_uri"] = f"s3://{_get_bucket()}/{key}"
            for f in ("gate_report.md", "gate_run.json", "registry_record.json"):
                if (Path(out_dir) / f).exists():
                    _get_s3_client().upload_file(str(Path(out_dir) / f), _get_bucket(),
                                                 f"experiments/{rec['id']}/{f}")
        except Exception as e:
            logger.warning("experiment S3 upload failed: %s", e)
    if os.getenv("ML_TRACK_DB") == "1":
        try:
            upsert_db(rec)
        except Exception as e:
            logger.warning("experiment DB write failed: %s", e)
    api = os.getenv("ML_TRACK_API")
    if api:
        try:
            import requests
            r = requests.post(f"{api.rstrip('/')}/api/v1/internal/ml/experiments", json=rec, timeout=30,
                              headers={"X-ML-Callback-Secret": os.getenv("ML_CALLBACK_SECRET", "")})
            if r.status_code >= 400:
                logger.warning("experiment API write HTTP %s", r.status_code)
        except Exception as e:
            logger.warning("experiment API write failed: %s", e)
    p.write_text(json.dumps(rec, indent=2, default=str))
    return rec["id"]
