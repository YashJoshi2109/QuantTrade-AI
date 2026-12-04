"""Command line for the promotion framework.

    cd backend
    python -m ml.governance verify-config
    python -m ml.governance evaluate --train-summary ml/train_summary.json --out gate_report.json
    python -m ml.governance evaluate --inputs evidence.json --out gate_report.json --require-pass
    python -m ml.governance approve-config --approved-by <reviewer> --reference <PR url> --summary "<why>"
    python -m ml.governance promote  --version-id <id> --actor <who> --reason "<why>"
    python -m ml.governance rollback --model <name> --actor <who> --reason "<why>"
    python -m ml.governance audit [--model <name>]
    python -m ml.governance edge-reconcile [--model <name>] [--repair --actor <who>]
    python -m ml.governance lineage (--version-id <id> | --model <name>)
    python -m ml.governance proposal list [--model <name>] [--status <s>]
    python -m ml.governance proposal show    <proposal id>
    python -m ml.governance proposal approve <proposal id> --by <person> --reason "<why>"
    python -m ml.governance proposal reject  <proposal id> --by <person> --reason "<why>"
    python -m ml.governance proposal execute <proposal id> --by <person> --reason "<why>" [--reference <ref>]

``verify-config``, ``evaluate`` and ``approve-config`` read and write local
files only. Everything else uses the database in DATABASE_URL. ``promote``,
``rollback``, ``proposal execute`` and ``edge-reconcile`` also talk to the
edge key (Cloudflare KV) when CF_ACCOUNT_ID, CF_KV_NAMESPACE_ID and
CF_API_TOKEN are set; without them the edge write is recorded as
``not_configured``.

``proposal approve / reject / execute`` are human acts. They are refused
when run by automation: inside CI (the CI or GITHUB_ACTIONS environment
variable is set) or with ``--by`` naming an automation identity.

Exit codes: 0 ok; 1 configuration error; 2 gate verdict FAIL (with
--require-pass) or a refused promotion / rollback / proposal move; 3 the
operation succeeded but the edge key was not written (run edge-reconcile), or
edge-reconcile found drift it did not repair.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
import os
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


def _edge_exit(outcome: dict) -> int:
    if outcome["status"] == "ok":
        print(f"edge key {outcome['key']} written")
        return 0
    print(f"WARNING: the pointer moved but the edge key {outcome['key']} was NOT written "
          f"({outcome['status']}: {outcome['error']}). Run `python -m ml.governance edge-reconcile --repair`.",
          file=sys.stderr)
    return 3


def cli_actor(name: str, env=None):
    """The identity behind a CLI decision. Inside CI it is automation, whatever --by says."""
    from ml.governance import proposals
    env = os.environ if env is None else env
    if env.get("CI") or env.get("GITHUB_ACTIONS"):
        return proposals.automated(f"workflow:{name}")
    return proposals.human(name)


def _proposal(db, a, cfg) -> int:
    from ml.governance import edge, proposals
    if a.pcmd == "list":
        rows = proposals.list_proposals(db, model_name=a.model, status_in=(a.status,) if a.status else None)
        for d in rows:
            print(f"{d['proposal_id']}  {d['status']:<17} {d['kind']:<18} {d['model_name']}  {d['summary']}")
        print(f"{len(rows)} proposal(s)")
        return 0
    if a.pcmd == "show":
        print(json.dumps(proposals.describe(db, a.proposal_id), indent=2, default=str))
        return 0
    actor = cli_actor(a.by)
    if a.pcmd == "approve":
        proposals.approve(db, a.proposal_id, actor=actor, reason=a.reason)
    elif a.pcmd == "reject":
        proposals.reject(db, a.proposal_id, actor=actor, reason=a.reason)
    else:
        out = proposals.execute(db, a.proposal_id, actor=actor, reason=a.reason, reference=a.reference,
                                gate_config=cfg, kv=edge.default_kv())
        print(f"executed {a.proposal_id}: {json.dumps(out['result'])}")
        return _edge_exit(out["edge"]) if out["edge"] else 0
    print(f"{a.proposal_id}: {proposals.status(db, a.proposal_id)}")
    return 0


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

    er = sub.add_parser("edge-reconcile", help="compare the production pointer with the edge key")
    er.add_argument("--model", action="append", help="model name (repeatable); default: every pointer")
    er.add_argument("--repair", action="store_true", help="rewrite a drifted key from the pointer")
    er.add_argument("--actor", default="cli")

    ln = sub.add_parser("lineage", help="what produced a version and what has monitored it")
    which = ln.add_mutually_exclusive_group(required=True)
    which.add_argument("--version-id")
    which.add_argument("--model", help="the live version of this model")

    pp = sub.add_parser("proposal", help="change / retraining proposals")
    psub = pp.add_subparsers(dest="pcmd", required=True)
    pl = psub.add_parser("list")
    pl.add_argument("--model")
    pl.add_argument("--status")
    psub.add_parser("show").add_argument("proposal_id")
    for name in ("approve", "reject", "execute"):
        x = psub.add_parser(name)
        x.add_argument("proposal_id")
        x.add_argument("--by", required=True, help="the person making this decision")
        x.add_argument("--reason", required=True)
        if name == "execute":
            x.add_argument("--reference", help="run id / pull request of the work carried out")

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

    from ml.governance import edge, registry
    db = _session()
    try:
        if a.cmd == "promote":
            rec, out = edge.governed_promote(db, version_id=a.version_id, actor=a.actor, trigger="cli",
                                             reason=a.reason, gate_config=cfg, kv=edge.default_kv())
            print(f"promoted {rec.model_name} -> {rec.version_id}")
            return _edge_exit(out)
        elif a.cmd == "rollback":
            rec, out = edge.governed_rollback(db, model_name=a.model, actor=a.actor, trigger="cli",
                                              reason=a.reason, kv=edge.default_kv())
            print(f"rolled back {rec.model_name} -> {rec.version_id}")
            return _edge_exit(out)
        elif a.cmd == "edge-reconcile":
            rows = edge.reconcile(db, edge.default_kv(), a.model, repair=a.repair, actor=a.actor, trigger="cli")
            for r in rows:
                state = "in sync" if r["in_sync"] else ("REPAIRED" if r["repaired"] else "DRIFT")
                print(f"{state}: {r['key']} registry={r['registry']['version']} "
                      f"edge={(r['edge'] or {}).get('version')}"
                      + ("" if r["in_sync"] else " (" + "; ".join(r["differences"]) + ")"))
            return 3 if any(not r["in_sync"] and not r["repaired"] for r in rows) else 0
        elif a.cmd == "lineage":
            from ml.governance import lineage
            print(json.dumps(lineage.lineage(db, version_id=a.version_id, model_name=a.model), indent=2,
                             default=str))
        elif a.cmd == "proposal":
            return _proposal(db, a, cfg)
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
