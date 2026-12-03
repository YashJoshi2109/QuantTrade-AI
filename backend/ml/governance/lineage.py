"""Lineage: what produced a model version, and what has watched it since.

``lineage(db, version_id=...)`` or ``lineage(db, model_name=...)`` (the live
version) answers in one document: code commit, config, feature list, data
snapshots and dataset manifest, gate report, the promotions and rollbacks that
made it live, the proposals and approvals behind them, the edge writes, and
the monitoring reports that cover it.

An upstream reference that was never recorded is stated as
``{"status": "not_recorded"}``; nothing is inferred. The dataset manifest
slot is a ``data_snapshots`` entry of kind ``dataset_manifest`` with the
manifest's sha256 (validated at registration, covered by the record hash).
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy.orm import Session

from app.models.ml_governance import (
    MLChangeProposal, MLGovernanceAuditLog, MLModelVersionRecord, MLMonitoringReport, MLProductionPointer,
)
from ml.governance import gates, proposals, registry

NOT_RECORDED = {"status": "not_recorded"}


def dataset_manifest_snapshot(manifest_id: str, sha256: str, **extra) -> dict:
    """The ``data_snapshots`` entry that records a dataset manifest."""
    return {"id": manifest_id, "kind": registry.DATASET_MANIFEST_KIND, "sha256": sha256, **extra}


def dataset_manifest(data_snapshots) -> dict:
    for s in data_snapshots or []:
        if isinstance(s, dict) and s.get("kind") == registry.DATASET_MANIFEST_KIND:
            return {"status": "recorded", "id": s.get("id"), "sha256": s.get("sha256")}
    return dict(NOT_RECORDED)


def _recorded(value) -> dict:
    return {"status": "recorded", "value": value} if value not in (None, "", [], {}) else dict(NOT_RECORDED)


def lineage(db: Session, *, version_id: Optional[str] = None, model_name: Optional[str] = None,
            monitoring_limit: int = 50) -> dict:
    """Lineage of one version. Give ``version_id``, or ``model_name`` for the
    live version. Raises ``VersionNotFound`` when there is nothing to describe."""
    if not version_id:
        if not model_name:
            raise registry.GovernanceError("give a version id or a model name")
        ptr = db.get(MLProductionPointer, model_name)
        if ptr is None:
            raise registry.VersionNotFound(f"model {model_name!r} has no live version")
        version_id = ptr.version_id
    rec = db.get(MLModelVersionRecord, version_id)
    if rec is None:
        raise registry.VersionNotFound(f"version {version_id!r} has no version record")
    ptr = db.get(MLProductionPointer, rec.model_name)

    entries = (db.query(MLGovernanceAuditLog).filter(MLGovernanceAuditLog.version_id == version_id)
               .order_by(MLGovernanceAuditLog.seq.asc()).all())
    moves = [{"seq": e.seq, "event_type": e.event_type, "actor": e.actor, "trigger": e.trigger,
              "occurred_at": registry._iso(e.occurred_at), "reason": (e.inputs or {}).get("reason"),
              "from_version": (e.inputs or {}).get("from_version"),
              "proposal_id": (e.inputs or {}).get("proposal_id")}
             for e in entries if e.event_type in ("promotion", "rollback")]
    edge_writes = [{"seq": e.seq, "event_type": e.event_type, "status": (e.outcome or {}).get("status"),
                    "occurred_at": registry._iso(e.occurred_at)}
                   for e in entries if e.event_type in ("edge_sync", "edge_reconcile")]

    ids = {m["proposal_id"] for m in moves if m["proposal_id"]}
    ids |= {p.proposal_id for p in db.query(MLChangeProposal)
            .filter(MLChangeProposal.target_version_id == version_id).all()}
    props = []
    for pid in sorted(ids):
        d = proposals.describe(db, pid)
        props.append({k: d[k] for k in ("proposal_id", "kind", "status", "summary", "opened_by", "opened_by_kind",
                                        "monitoring_report_id", "approval", "created_at")})

    reports = (db.query(MLMonitoringReport).filter(MLMonitoringReport.version_id == version_id)
               .order_by(MLMonitoringReport.created_at.desc()).limit(monitoring_limit).all())

    gate_config = db.query(MLGovernanceAuditLog).filter(
        MLGovernanceAuditLog.event_type == "threshold_change").order_by(MLGovernanceAuditLog.seq.asc()).all()
    cfg_entry = next((e for e in gate_config if (e.outcome or {}).get("config_sha256") == rec.gate_config_sha256),
                     None)
    approval = ((cfg_entry.inputs or {}).get("approval") or {}) if cfg_entry else {}

    return {
        "version_id": rec.version_id, "model_name": rec.model_name, "record_sha256": rec.record_sha256,
        "record_intact": rec.record_sha256 == registry.record_hash(registry._record_fields(rec)),
        "is_live": bool(ptr and ptr.version_id == rec.version_id),
        "created_at": registry._iso(rec.created_at) if rec.created_at else None, "created_by": rec.created_by,
        "code_commit": _recorded(rec.code_commit),
        "config": _recorded(rec.config),
        "feature_list": _recorded(list(rec.feature_list or [])),
        "artifact": {"uri": rec.artifact_uri, "sha256": rec.artifact_sha256},
        "data_snapshots": _recorded(rec.data_snapshots),
        "dataset_manifest": dataset_manifest(rec.data_snapshots),
        "gate_report": {**gates.summary(rec.gate_report), "inputs_sha256": (rec.gate_report or {}).get("inputs_sha256")},
        "gate_config": {"sha256": rec.gate_config_sha256, "framework_version": rec.gate_framework_version,
                        "approval": (_recorded({k: approval.get(k) for k in ("approved_by", "approved_at",
                                                                            "reference")})
                                     if approval.get("approved_by") else dict(NOT_RECORDED))},
        "promotions": moves or [],
        "proposals": props,
        "approvals": [p["approval"] | {"proposal_id": p["proposal_id"]} for p in props if p["approval"]],
        "edge_writes": edge_writes,
        "monitoring_reports": [{"report_id": r.report_id, "status": r.status,
                                "created_at": registry._iso(r.created_at), "dataset_ref": r.dataset_ref,
                                "reasons": r.reasons} for r in reports],
    }
