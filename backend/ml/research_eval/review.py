"""Reviewer summary of a registered research candidate, and the hand-off to a human.

``candidate_summary(db, version_id)`` reads the immutable version record and its
lineage (``ml.governance.lineage``) and states, for a reviewer: every gate with
its status and reason, the key out-of-sample metrics, the estimated-data flags
and notes, the lineage (dataset manifest, code commit, configs), any proposals,
and exactly what promotion still needs.

``open_promotion_proposal`` opens a ``promote`` proposal through
``ml.governance.proposals`` as an AUTOMATED actor and attaches the gate report
as evidence (read from the registry, not from the caller). It cannot approve,
reject or execute: those are human acts in ``ml.governance.proposals``, and
``execute`` re-checks the stored report under the approved gate config. Nothing
in this module approves anything.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

PROMOTION_REQUIREMENTS = (
    "the gate config (configs/promotion_gates.yaml) has an APPROVED record (approve-config, by a reviewer)",
    "the version's 11-gate report re-evaluates to PASS under that approved config",
    "a promote proposal for this version, with gate_report evidence, APPROVED by a human and executed by a human",
)


def _get(d: Any, *path: str) -> Any:
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def candidate_summary(db: Session, version_id: str) -> Dict[str, Any]:
    from app.models.ml_governance import MLModelVersionRecord
    from ml.governance import lineage, registry
    from ml.governance.config import load_config

    rec = db.get(MLModelVersionRecord, version_id)
    if rec is None:
        raise registry.VersionNotFound(f"version {version_id!r} has no version record")
    report = rec.gate_report or {}
    inputs = report.get("inputs") or {}
    cfg = load_config()
    lin = lineage.lineage(db, version_id=version_id)
    rob = inputs.get("robustness") or {}
    runs = rob.get("runs") or []
    ics = [r.get("information_coefficient") for r in runs if isinstance(r.get("information_coefficient"), float)]
    sharpes = [r.get("net_sharpe") for r in runs if isinstance(r.get("net_sharpe"), float)]
    blocking: List[str] = list(report.get("blocking_gates") or [])
    missing = [r for r, ok in (
        (PROMOTION_REQUIREMENTS[0], cfg.approved),
        (PROMOTION_REQUIREMENTS[1], report.get("verdict") == "PASS" and report.get("config_sha256") == cfg.sha256),
        (PROMOTION_REQUIREMENTS[2], any(p.get("status") in ("approved", "executed") for p in lin["proposals"])),
    ) if not ok]
    return {
        "version_id": rec.version_id, "model_name": rec.model_name, "created_by": rec.created_by,
        "verdict": report.get("verdict"), "gates_passed": report.get("gates_passed"),
        "gates_failed": report.get("gates_failed"), "gates_not_evaluated": report.get("gates_not_evaluated"),
        "blocking_gates": blocking,
        "gate_config": {"sha256": report.get("config_sha256"), "approved_when_evaluated": report.get("config_approved"),
                        "current_sha256": cfg.sha256, "current_approved": cfg.approved},
        "gates": [{"id": g.get("id"), "status": g.get("status"), "reason": g.get("reason"),
                   "estimated": g.get("estimated")} for g in report.get("gates") or []],
        "key_metrics": {
            "directional_accuracy": _get(inputs, "metrics", "directional_accuracy"),
            "information_coefficient": _get(inputs, "metrics", "information_coefficient"),
            "ic_hit_rate": _get(inputs, "metrics", "ic_hit_rate"), "icir": _get(inputs, "metrics", "icir"),
            "n_ic_dates": _get(inputs, "metrics", "n_ic_dates"),
            "comparators": _get(inputs, "metrics", "comparators"),
            "placebo_ic": _get(inputs, "leakage", "placebo_ic"),
            "net_cumulative_return": _get(inputs, "cost", "net_cumulative_return"),
            "net_sharpe": _get(inputs, "cost", "net_sharpe"),
            "benchmark_cumulative_return": _get(inputs, "benchmark", "benchmark_cumulative_return"),
            "benchmark_sharpe": _get(inputs, "benchmark", "benchmark_sharpe"),
            "naive_benchmark_p_value": _get(inputs, "benchmark", "naive_benchmark", "p_value"),
            "max_symbol_frequency": _get(inputs, "concentration", "max_symbol_frequency"),
            "max_symbol_return_contribution": _get(inputs, "concentration", "max_symbol_return_contribution"),
            "max_sector_return_contribution": _get(inputs, "concentration", "max_sector_return_contribution"),
            "correction_ic": _get(inputs, "regimes", "correction_ic"),
            "regime_positive_fraction": _get(inputs, "regimes", "positive_fraction"),
            "robustness_runs": f"{len(runs)}/{rob.get('n_planned')}",
            "robustness_worst_ic": min(ics) if ics else None,
            "robustness_worst_net_sharpe": min(sharpes) if sharpes else None,
        },
        "flags": {"estimated_data": report.get("estimated_data"),
                  "estimated_sections": report.get("estimated_sections"),
                  "estimated_fields": report.get("estimated_fields"),
                  "notes": _get(inputs, "data_flags", "notes") or []},
        "lineage": {k: lin.get(k) for k in ("record_intact", "code_commit", "dataset_manifest", "data_snapshots",
                                            "artifact", "gate_report", "gate_config", "is_live", "promotions")},
        "proposals": lin.get("proposals") or [],
        "promotion": {"requirements": list(PROMOTION_REQUIREMENTS), "unmet": missing,
                      "statement": "This summary approves nothing. Promotion needs every requirement above."},
    }


def render_markdown(s: Dict[str, Any]) -> str:
    def fmt(v: Any) -> str:
        if isinstance(v, float):
            return f"{v:.4f}"
        return "n/a" if v is None else str(v)

    L = [f"# Research candidate `{s['version_id']}` ({s['model_name']})", "",
         f"Verdict **{s['verdict']}**: {s['gates_passed']} pass, {s['gates_failed']} fail, "
         f"{s['gates_not_evaluated']} not evaluated. Gate config {str(s['gate_config']['sha256'])[:12]} "
         f"(approved: {s['gate_config']['current_approved']}).", "",
         "## Gates", "", "| Gate | Status | Reason |", "|---|---|---|"]
    L += [f"| {g['id']} | {g['status']} | {g['reason']} |" for g in s["gates"]]
    L += ["", "## Key out-of-sample metrics", ""]
    L += [f"- {k}: {fmt(v)}" for k, v in s["key_metrics"].items()]
    L += ["", "## Data flags", "", f"- estimated data: {fmt(s['flags']['estimated_data'])}",
          f"- estimated fields: {', '.join(s['flags']['estimated_fields'] or []) or 'none'}"]
    L += [f"- note: {n}" for n in s["flags"]["notes"]]
    lin = s["lineage"]
    L += ["", "## Lineage", "", f"- record intact: {lin['record_intact']}",
          f"- code commit: {fmt(_get(lin, 'code_commit', 'value'))}",
          f"- dataset manifest: {fmt(_get(lin, 'dataset_manifest', 'sha256'))}",
          f"- artifact: {fmt(_get(lin, 'artifact', 'uri'))}", "", "## Promotion", ""]
    L += [f"- [{'x' if r not in s['promotion']['unmet'] else ' '}] {r}" for r in s["promotion"]["requirements"]]
    L += ["", s["promotion"]["statement"], ""]
    return "\n".join(L)


def open_promotion_proposal(db: Session, version_id: str, *, actor_id: str, reason: str,
                            trigger: str = "research_eval") -> Dict[str, Any]:
    """Open a promote proposal for a registered candidate and attach its gate report as
    evidence, as an AUTOMATED actor. Returns the proposal description. Never approves."""
    from app.models.ml_governance import MLModelVersionRecord
    from ml.governance import proposals, registry

    rec = db.get(MLModelVersionRecord, version_id)
    if rec is None:
        raise registry.VersionNotFound(f"version {version_id!r} has no version record")
    actor = proposals.automated(actor_id)
    prop = proposals.open_proposal(
        db, kind="promote", model_name=rec.model_name, target_version_id=version_id,
        summary=f"promote research candidate {version_id} (gate verdict {rec.gate_verdict})", reason=reason,
        actor=actor, trigger=trigger)
    proposals.attach_evidence(db, prop.proposal_id, actor=actor, trigger=trigger, kind="gate_report",
                              reference=version_id)
    return proposals.describe(db, prop.proposal_id)


__all__ = ["PROMOTION_REQUIREMENTS", "candidate_summary", "open_promotion_proposal", "render_markdown"]
