"""Command line for the promotion framework.

    cd backend
    python -m ml.governance verify-config
    python -m ml.governance evaluate --train-summary ml/train_summary.json --out gate_report.json
    python -m ml.governance evaluate --inputs evidence.json --out gate_report.json --require-pass
    python -m ml.governance approve-config --approved-by <reviewer> --reference <PR url> --summary "<why>"
    python -m ml.governance promote  --version-id <id> --actor <who> --reason "<why>"
    python -m ml.governance rollback --model <name> --actor <who> --reason "<why>"
    python -m ml.governance audit [--model <name>]

``verify-config``, ``evaluate`` and ``approve-config`` read and write local
files only. ``promote``, ``rollback`` and ``audit`` use the database in
DATABASE_URL.

Exit codes: 0 ok; 1 configuration error; 2 gate verdict FAIL (with
--require-pass) or a refused promotion / rollback.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from ml.governance import adapters, config as gconfig, gates


def _session():
    from app.db.database import SessionLocal
    if SessionLocal is None:
        raise SystemExit("DATABASE_URL is not set")
    return SessionLocal()


def _print_report(report: dict) -> None:
    print(f"11-gate promotion report: {report['verdict']} "
          f"({report['gates_passed']} pass, {report['gates_failed']} fail, "
          f"{report['gates_not_evaluated']} not evaluated; framework {report['framework_version']}, "
          f"config {report['config_sha256'][:12]})")
    for g in report["gates"]:
        flag = " [estimated data]" if g["estimated"] else ""
        print(f"  {g['status']:<13} {g['id']}: {g['reason']}{flag}")
    if report["estimated_data"]:
        print("  NOTE: results rest on estimated data:",
              ", ".join(report["estimated_sections"] + report["estimated_fields"]) or "flagged by the source")
    elif report["estimated_data"] is None:
        print("  NOTE: the evidence does not state whether estimated data was used")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml.governance", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    vc = sub.add_parser("verify-config", help="fail unless the gate config is valid and has a matching record")
    vc.add_argument("--require-approved", action="store_true",
                    help="also fail when the record is only a proposal")

    ev = sub.add_parser("evaluate", help="evaluate the 11 gates and write the report")
    src = ev.add_mutually_exclusive_group(required=True)
    src.add_argument("--inputs", help="evidence bundle JSON (see ml/governance/gates.py)")
    src.add_argument("--train-summary", help="ml/train_summary.json from ml.train")
    ev.add_argument("--extra-inputs", action="append", default=[],
                    help="more evidence bundle JSON files to merge in (repeatable)")
    ev.add_argument("--out", required=True)
    ev.add_argument("--require-pass", action="store_true", help="exit 2 unless the verdict is PASS")

    ac = sub.add_parser("approve-config", help="record a reviewed approval for the current gate config")
    ac.add_argument("--approved-by", required=True)
    ac.add_argument("--reference", required=True, help="pull request or ticket that reviewed the change")
    ac.add_argument("--summary", required=True)

    pr = sub.add_parser("promote", help="make a registered version the production version")
    pr.add_argument("--version-id", required=True)
    pr.add_argument("--actor", required=True)
    pr.add_argument("--reason", default="")

    rb = sub.add_parser("rollback", help="make the previous promoted version current again")
    rb.add_argument("--model", required=True)
    rb.add_argument("--actor", required=True)
    rb.add_argument("--reason", required=True)

    au = sub.add_parser("audit", help="print the audit log (newest first) and verify its hash chain")
    au.add_argument("--model")
    au.add_argument("--limit", type=int, default=50)

    a = ap.parse_args(argv)

    if a.cmd == "approve-config":
        try:
            entry = gconfig.approve(approved_by=a.approved_by, reference=a.reference, summary=a.summary)
        except gconfig.GateConfigError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
        print(f"approved config {entry['config_sha256'][:16]} (changes: {entry['threshold_changes'] or 'none'})")
        return 0

    try:
        cfg = gconfig.load_config()
    except gconfig.GateConfigError as e:
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 1

    if a.cmd == "verify-config":
        head = f"framework {cfg.framework_version}, {len(cfg.gates)} gates, sha256 {cfg.sha256}"
        if cfg.approved:
            print(f"gate config OK: {head}, approved by {cfg.approval['approved_by']} "
                  f"({cfg.approval['reference']})")
            return 0
        print(f"gate config PROPOSED, NOT APPROVED: {head}. Gates can be evaluated; nothing can be promoted "
              "until a reviewer records the approval.")
        return 1 if a.require_approved else 0

    if a.cmd == "evaluate":
        if a.inputs:
            bundle = json.loads(Path(a.inputs).read_text())
        else:
            p = Path(a.train_summary)
            bundle = adapters.from_train_summary(json.loads(p.read_text())) if p.exists() else {}
        bundle = adapters.merge(bundle, *[json.loads(Path(x).read_text()) for x in a.extra_inputs])
        report = gates.evaluate(bundle, cfg)
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(json.dumps(report, indent=2) + "\n")
        _print_report(report)
        return 2 if a.require_pass and report["verdict"] != gates.VERDICT_PASS else 0

    from ml.governance import registry
    db = _session()
    try:
        if a.cmd == "promote":
            rec = registry.promote(db, version_id=a.version_id, actor=a.actor, trigger="cli", reason=a.reason,
                                   gate_config=cfg)
            print(f"promoted {rec.model_name} -> {rec.version_id}")
        elif a.cmd == "rollback":
            rec = registry.rollback(db, model_name=a.model, actor=a.actor, trigger="cli", reason=a.reason)
            print(f"rolled back {rec.model_name} -> {rec.version_id}")
        else:
            ok, problem = registry.verify_chain(db)
            for e in registry.audit_entries(db, model_name=a.model, limit=a.limit):
                print(json.dumps(e, default=str))
            print(f"hash chain: {'OK' if ok else 'BROKEN: ' + str(problem)}")
            return 0 if ok else 2
    except registry.GovernanceError as e:
        print(f"REFUSED: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
