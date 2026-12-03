"""Command line for the monitoring job.

    cd backend
    python -m ml.monitoring verify-config
    python -m ml.monitoring run --model lstm_h7 [--bundle evidence.json] [--shadow-history <dir>]
    python -m ml.monitoring latest [--model lstm_h7]

``run`` and ``latest`` use the database in DATABASE_URL. ``verify-config``
reads one local file.

``--bundle`` is a JSON file with any of: ``data_health`` ({newest_input_at,
expected_universe, covered, open_quality_events, quarantined_items}),
``training_features`` / ``serving_features`` ({feature: [values]}),
``reference_scores`` / ``recent_scores`` ([values]), ``scored_outcomes``
([{date, symbol, score, realized}]), ``daily_ic``, ``request_summary`` (a
saved ``admin_metrics.request_summary()``), ``dataset_ref`` ({id, sha256,
kind}). ``--shadow-history`` reads the shadow scorer's history directory for
score distributions and realized daily IC. Whatever is absent is reported as
not evaluated.

Exit codes: 0 report written (ok or warn); 1 configuration error; 3 breach;
4 no governed live version.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from ml.monitoring import job
from ml.monitoring.interfaces import InMemoryDataHealth, StaticOperational


def build_inputs(bundle: Optional[dict], shadow_history: Optional[str]) -> job.MonitoringInputs:
    b = dict(bundle or {})
    kw: dict = {}
    if shadow_history:
        kw.update(job.inputs_from_shadow_history(shadow_history))
    for k in ("training_features", "serving_features", "reference_scores", "recent_scores", "scored_outcomes",
              "daily_ic", "dataset_ref"):
        if b.get(k) is not None:
            kw[k] = b[k]
    if isinstance(b.get("data_health"), dict):
        kw["data_health"] = InMemoryDataHealth.from_json(b["data_health"])
    if isinstance(b.get("request_summary"), dict):
        kw["operational"] = StaticOperational.from_request_summary(b["request_summary"])
    return job.MonitoringInputs(**kw)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml.monitoring", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("verify-config", help="fail unless configs/monitoring_thresholds.yaml is valid")
    rn = sub.add_parser("run", help="run every check for the live version and store the report")
    rn.add_argument("--model", required=True)
    rn.add_argument("--bundle", help="JSON evidence bundle")
    rn.add_argument("--shadow-history", help="shadow scorer history directory for one model id")
    rn.add_argument("--trigger", default="cli")
    rn.add_argument("--out", help="also write the report JSON here")
    lt = sub.add_parser("latest", help="print the newest stored report")
    lt.add_argument("--model")
    a = ap.parse_args(argv)

    try:
        cfg = job.load_monitoring_config()
    except (job.MonitoringConfigError, OSError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    if a.cmd == "verify-config":
        print(f"monitoring config OK ({cfg.status}): sha256 {cfg.sha256}")
        return 0

    from app.db.database import SessionLocal
    if SessionLocal is None:
        print("ERROR: DATABASE_URL is not set", file=sys.stderr)
        return 1
    db = SessionLocal()
    try:
        if a.cmd == "latest":
            print(json.dumps(job.latest_report(db, a.model), indent=2, default=str))
            return 0
        bundle = json.loads(Path(a.bundle).read_text()) if a.bundle else None
        result = job.run(db, a.model, build_inputs(bundle, a.shadow_history), trigger=a.trigger, config=cfg)
    finally:
        db.close()
    rep = result["report"]
    if a.out:
        Path(a.out).write_text(json.dumps(result, indent=2, default=str) + "\n")
    print(f"monitoring report {rep['report_id']}: {rep['status']} (model {rep['model_name']}, "
          f"version {rep['version_id']})")
    for r in rep["reasons"]:
        print(f"  {r}")
    if result["proposal"]:
        p = result["proposal"]
        print(f"  proposal {p['proposal_id']} ({p['kind']}): {'opened' if p['opened'] else 'already open'}; "
              "a human must approve it before anything changes")
    return {job.BREACH: 3, job.NO_LIVE_MODEL: 4}.get(rep["status"], 0)


if __name__ == "__main__":
    sys.exit(main())
