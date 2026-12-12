"""Model version registry, audit log, promotion and rollback.

State lives in three database tables (``app/models/ml_governance.py``):
immutable version records, an append-only hash-chained audit log, and one
mutable row per model: the production pointer.

Every function takes a SQLAlchemy session and owns its transaction. Promotion
and rollback write the audit entry, move the pointer (compare-and-swap on its
revision) and mirror the legacy ``model_versions.promotion_status`` column in
ONE commit: either all of it is visible or none of it is.

A model reaches production only through ``promote``, which re-evaluates the
stored gate report under the current approved gate config. Nothing here
talks to object storage or the network.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from sqlalchemy import func, inspect, update
from sqlalchemy.orm import Session

from app.models.ml_governance import MLGovernanceAuditLog, MLModelVersionRecord, MLProductionPointer
from ml.governance import gates
from ml.governance.config import GateConfig, load_config, sha256_json

GENESIS_HASH = "0" * 64
EVENT_TYPES = ("evaluation", "promotion", "rejection", "threshold_change", "rollback",
               # serving surfaces other than the pointer (ml.governance.edge)
               "edge_sync", "edge_reconcile",
               # monitoring (ml.monitoring) and change proposals (ml.governance.proposals)
               "monitoring_report", "proposal_opened", "proposal_evidence", "proposal_approved",
               "proposal_rejected", "proposal_executed", "proposal_withdrawn", "proposal_execution_refused")

# A data snapshot of this kind is the dataset manifest the model was trained
# on; its ``sha256`` is the manifest's content hash (required for this kind).
DATASET_MANIFEST_KIND = "dataset_manifest"

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{7,40}$")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")


class GovernanceError(RuntimeError):
    """Base class for registry refusals."""


class InvalidVersionRecord(GovernanceError):
    pass


class VersionExists(GovernanceError):
    pass


class VersionNotFound(GovernanceError):
    pass


class PromotionBlocked(GovernanceError):
    """The version may not become production (no passing 11-gate report)."""


class NoPreviousVersion(GovernanceError):
    """Rollback requested but no earlier promoted version exists."""


class ConcurrentUpdate(GovernanceError):
    """The production pointer changed while this operation was running."""


class RegistryInconsistent(GovernanceError):
    """The pointer and the audit log disagree; refuse to guess."""


# ── helpers ──────────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:                 # SQLite returns naive datetimes; they were written as UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _require(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GovernanceError(f"{what} is required")
    return value.strip()


def _entry_hash(*, seq: int, event_type: str, model_name: Optional[str], version_id: Optional[str], actor: str,
                trigger: str, occurred_at: datetime, inputs: dict, outcome: dict, prev_hash: str) -> str:
    return sha256_json({"seq": seq, "event_type": event_type, "model_name": model_name, "version_id": version_id,
                        "actor": actor, "trigger": trigger, "occurred_at": _iso(occurred_at),
                        "inputs": inputs, "outcome": outcome, "prev_hash": prev_hash})


def _append(db: Session, *, event_type: str, actor: str, trigger: str, inputs: dict, outcome: dict,
            model_name: Optional[str] = None, version_id: Optional[str] = None) -> MLGovernanceAuditLog:
    """Add one audit entry to the session (not committed here)."""
    if event_type not in EVENT_TYPES:
        raise GovernanceError(f"unknown audit event type {event_type!r}")
    actor, trigger = _require(actor, "actor"), _require(trigger, "trigger")
    last = db.query(MLGovernanceAuditLog).order_by(MLGovernanceAuditLog.seq.desc()).first()
    seq = (last.seq + 1) if last else 1
    prev_hash = last.entry_hash if last else GENESIS_HASH
    inputs, outcome = gates._normalise(inputs), gates._normalise(outcome)
    at = _now()
    row = MLGovernanceAuditLog(
        seq=seq, event_type=event_type, model_name=model_name, version_id=version_id, actor=actor,
        trigger=trigger, occurred_at=at, inputs=inputs, outcome=outcome, prev_hash=prev_hash,
        entry_hash=_entry_hash(seq=seq, event_type=event_type, model_name=model_name, version_id=version_id,
                               actor=actor, trigger=trigger, occurred_at=at, inputs=inputs, outcome=outcome,
                               prev_hash=prev_hash))
    db.add(row)
    db.flush()
    return row


def _note_config(db: Session, cfg: GateConfig, actor: str, trigger: str) -> None:
    """Write a threshold_change entry the first time a gate config hash is
    used, so no configuration ever takes effect without an audit entry."""
    last = (db.query(MLGovernanceAuditLog).filter(MLGovernanceAuditLog.event_type == "threshold_change")
            .order_by(MLGovernanceAuditLog.seq.desc()).first())
    previous = (last.outcome or {}).get("config_sha256") if last else None
    if previous == cfg.sha256:
        return
    approval = cfg.approval or {}
    _append(db, event_type="threshold_change", actor=actor, trigger=trigger,
            inputs={"previous_config_sha256": previous,
                    "approval": {k: approval.get(k) for k in ("approved_by", "approved_at", "reference", "summary",
                                                              "threshold_changes")}},
            outcome={"config_sha256": cfg.sha256, "framework_version": cfg.framework_version,
                     "thresholds": cfg.thresholds(), "first_use": previous is None})


def record_hash(fields: dict) -> str:
    return sha256_json(fields)


def _record_fields(rec: MLModelVersionRecord) -> dict:
    return {"version_id": rec.version_id, "model_name": rec.model_name, "created_by": rec.created_by,
            "artifact_uri": rec.artifact_uri, "artifact_sha256": rec.artifact_sha256,
            "code_commit": rec.code_commit, "data_snapshots": rec.data_snapshots, "config": rec.config,
            "feature_list": list(rec.feature_list or []), "gate_framework_version": rec.gate_framework_version,
            "gate_config_sha256": rec.gate_config_sha256, "gate_verdict": rec.gate_verdict,
            "gate_report": rec.gate_report, "estimated_data": rec.estimated_data}


def validate_version_fields(*, model_name: Any, version_id: Any, artifact_uri: Any, artifact_sha256: Any,
                            code_commit: Any, data_snapshots: Any, config: Any, feature_list: Any) -> list:
    """Reasons the fields cannot form a version record (empty list = valid)."""
    problems = []
    if not isinstance(model_name, str) or not _NAME.match(model_name):
        problems.append("model_name")
    if not isinstance(version_id, str) or not _NAME.match(version_id):
        problems.append("version_id")
    if not isinstance(artifact_uri, str) or not artifact_uri.strip():
        problems.append("artifact_uri")
    if not isinstance(artifact_sha256, str) or not _SHA256.match(artifact_sha256):
        problems.append("artifact_sha256 (64 lowercase hex characters)")
    if not isinstance(code_commit, str) or not _COMMIT.match(code_commit):
        problems.append("code_commit (git sha)")
    if (not isinstance(data_snapshots, list) or not data_snapshots
            or not all(isinstance(s, dict) and isinstance(s.get("id"), str) and s["id"].strip()
                       for s in data_snapshots)):
        problems.append("data_snapshots (non-empty list of {id, ...})")
    elif any(s.get("kind") == DATASET_MANIFEST_KIND
             and not (isinstance(s.get("sha256"), str) and _SHA256.match(s["sha256"])) for s in data_snapshots):
        problems.append("data_snapshots: a dataset_manifest entry needs its sha256 (64 lowercase hex characters)")
    if not isinstance(config, dict) or not config:
        problems.append("config")
    if (not isinstance(feature_list, list) or not feature_list
            or not all(isinstance(f, str) and f for f in feature_list)):
        problems.append("feature_list")
    return problems


# ── evaluation / registration ────────────────────────────────────────────────

def register_version(db: Session, *, model_name: str, version_id: str, artifact_uri: str, artifact_sha256: str,
                     code_commit: str, data_snapshots: list, config: dict, feature_list: list,
                     gate_inputs: Optional[dict], actor: str, trigger: str,
                     gate_config: Optional[GateConfig] = None) -> MLModelVersionRecord:
    """Evaluate the 11 gates on ``gate_inputs`` and store the immutable version
    record plus an ``evaluation`` audit entry. Registration never promotes."""
    cfg = gate_config or load_config()
    actor, trigger = _require(actor, "actor"), _require(trigger, "trigger")
    problems = validate_version_fields(model_name=model_name, version_id=version_id, artifact_uri=artifact_uri,
                                       artifact_sha256=artifact_sha256, code_commit=code_commit,
                                       data_snapshots=data_snapshots, config=config, feature_list=feature_list)
    if problems:
        raise InvalidVersionRecord("invalid or missing version record fields: " + ", ".join(problems))
    try:
        if db.get(MLModelVersionRecord, version_id) is not None:
            raise VersionExists(f"version {version_id!r} already exists; version records are immutable "
                                "(register a new version id to re-evaluate)")
        report = gates.evaluate(gate_inputs, cfg)
        rec = MLModelVersionRecord(
            version_id=version_id, model_name=model_name, created_by=actor, artifact_uri=artifact_uri.strip(),
            artifact_sha256=artifact_sha256, code_commit=code_commit,
            data_snapshots=gates._normalise({"v": data_snapshots})["v"], config=gates._normalise(config),
            feature_list=list(feature_list), gate_framework_version=cfg.framework_version,
            gate_config_sha256=cfg.sha256, gate_verdict=report["verdict"], gate_report=report,
            estimated_data=report["estimated_data"], record_sha256="")
        rec.record_sha256 = record_hash(_record_fields(rec))
        _note_config(db, cfg, actor, trigger)
        db.add(rec)
        _append(db, event_type="evaluation", model_name=model_name, version_id=version_id, actor=actor,
                trigger=trigger,
                inputs={"artifact_uri": rec.artifact_uri, "artifact_sha256": artifact_sha256,
                        "code_commit": code_commit, "data_snapshots": rec.data_snapshots,
                        "gate_inputs_sha256": report["inputs_sha256"], "gate_config_sha256": cfg.sha256},
                outcome={**gates.summary(report), "record_sha256": rec.record_sha256})
        db.commit()
    except Exception:
        db.rollback()
        raise
    return rec


def log_rejection(db: Session, *, model_name: Optional[str], version_id: Optional[str], actor: str, trigger: str,
                  reason: str, inputs: Optional[dict] = None) -> MLGovernanceAuditLog:
    """Record a refused promotion request. Committed on its own."""
    try:
        row = _append(db, event_type="rejection", model_name=model_name, version_id=version_id, actor=actor,
                      trigger=trigger, inputs=inputs or {}, outcome={"promoted": False, "reason": reason})
        db.commit()
        return row
    except Exception:
        db.rollback()
        raise


# ── pointer ──────────────────────────────────────────────────────────────────

def current_production(db: Session, model_name: str) -> Optional[MLModelVersionRecord]:
    ptr = db.get(MLProductionPointer, model_name)
    return db.get(MLModelVersionRecord, ptr.version_id) if ptr else None


def promotion_stack(db: Session, model_name: str) -> list:
    """Promoted versions, oldest first, as implied by the audit log: a
    promotion pushes, a rollback pops. The last element is current."""
    stack: list = []
    rows = (db.query(MLGovernanceAuditLog)
            .filter(MLGovernanceAuditLog.model_name == model_name,
                    MLGovernanceAuditLog.event_type.in_(("promotion", "rollback")))
            .order_by(MLGovernanceAuditLog.seq.asc()).all())
    for r in rows:
        if r.event_type == "promotion":
            stack.append(r.version_id)
        elif stack:
            stack.pop()
    return stack


def _set_pointer(db: Session, ptr: Optional[MLProductionPointer], *, model_name: str, version_id: str,
                 audit_seq: int, actor: str) -> None:
    if ptr is None:
        db.add(MLProductionPointer(model_name=model_name, version_id=version_id, revision=1,
                                   audit_seq=audit_seq, updated_at=_now(), updated_by=actor))
        db.flush()                       # a concurrent first promotion fails on the primary key
        return
    res = db.execute(
        update(MLProductionPointer)
        .where(MLProductionPointer.model_name == model_name, MLProductionPointer.revision == ptr.revision)
        .values(version_id=version_id, revision=ptr.revision + 1, audit_seq=audit_seq, updated_at=_now(),
                updated_by=actor)
        .execution_options(synchronize_session=False))
    if res.rowcount != 1:
        raise ConcurrentUpdate(f"production pointer for {model_name!r} changed concurrently; nothing was written")
    db.expire(ptr)


def _mirror_legacy_status(db: Session, new_version: str, old_version: Optional[str], actor: str) -> None:
    """Keep ``model_versions.promotion_status`` (read by the MLOps pages) in
    step with the pointer. Rows are optional: a version may exist only here."""
    if not inspect(db.get_bind()).has_table("model_versions"):
        return
    from app.models.ml_training import ModelVersion
    for mv in db.query(ModelVersion).filter(ModelVersion.promotion_status == "production").all():
        if mv.model_version != new_version:
            mv.promotion_status = "archived"
    mv = db.get(ModelVersion, new_version)
    if mv is not None:
        mv.promotion_status = "production"
        mv.promoted_at = _now()
        mv.promoted_by = actor[:50]


def promote(db: Session, *, version_id: str, actor: str, trigger: str, reason: str = "",
            gate_config: Optional[GateConfig] = None, proposal_id: Optional[str] = None,
            before_commit: Optional[Callable[[Session, MLGovernanceAuditLog], None]] = None
            ) -> MLModelVersionRecord:
    """Make ``version_id`` the production version of its model.

    Refused (``PromotionBlocked`` + a ``rejection`` audit entry) unless the
    stored gate report passes all 11 gates when re-evaluated under the
    current approved gate config. Atomic: audit entry + pointer in one commit.

    ``before_commit(db, audit_entry)`` runs inside that transaction, after the
    pointer moved and before the commit: what it writes is committed with the
    promotion or not at all (used to mark a change proposal executed). It
    cannot skip a check: every refusal above happens before it is called."""
    actor, trigger = _require(actor, "actor"), _require(trigger, "trigger")
    cfg = gate_config or load_config()
    rec = db.get(MLModelVersionRecord, version_id)
    if rec is None:
        log_rejection(db, model_name=None, version_id=version_id, actor=actor, trigger=trigger,
                      reason="no governance version record (no gate report)")
        raise PromotionBlocked(f"version {version_id!r} has no governance version record: it has never been "
                               "evaluated by the 11-gate framework")
    ok, why = gates.verify_report(rec.gate_report, cfg)
    if ok and not cfg.approved:
        ok, why = False, ("the gate configuration is only proposed: a reviewer must record its approval "
                          "(python -m ml.governance approve-config) before anything can be promoted")
    if ok and rec.record_sha256 != record_hash(_record_fields(rec)):
        ok, why = False, "version record does not match its content hash"
    if not ok:
        log_rejection(db, model_name=rec.model_name, version_id=version_id, actor=actor, trigger=trigger,
                      reason=why, inputs={"gate_config_sha256": cfg.sha256,
                                          "blocking_gates": (rec.gate_report or {}).get("blocking_gates")})
        raise PromotionBlocked(f"version {version_id!r} cannot be promoted: {why}")
    try:
        ptr = db.get(MLProductionPointer, rec.model_name)
        previous = ptr.version_id if ptr else None
        if previous == version_id:
            raise GovernanceError(f"version {version_id!r} is already the production version")
        _note_config(db, cfg, actor, trigger)
        entry = _append(db, event_type="promotion", model_name=rec.model_name, version_id=version_id, actor=actor,
                        trigger=trigger,
                        inputs={"from_version": previous, "to_version": version_id, "reason": reason,
                                "artifact_sha256": rec.artifact_sha256, "record_sha256": rec.record_sha256,
                                "gate_config_sha256": cfg.sha256, **({"proposal_id": proposal_id} if proposal_id else {})},
                        outcome={"promoted": True, "production_version": version_id, "previous_version": previous,
                                 "gate": gates.summary(rec.gate_report)})
        _set_pointer(db, ptr, model_name=rec.model_name, version_id=version_id, audit_seq=entry.seq, actor=actor)
        _mirror_legacy_status(db, version_id, previous, actor)
        if before_commit is not None:
            before_commit(db, entry)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return rec


def rollback(db: Session, *, model_name: str, actor: str, trigger: str, reason: str,
             proposal_id: Optional[str] = None,
             before_commit: Optional[Callable[[Session, MLGovernanceAuditLog], None]] = None
             ) -> MLModelVersionRecord:
    """Make the previously promoted version current again.

    The target is the version that was production immediately before the
    current one (from the audit log). Atomic: audit entry + pointer in one
    commit. ``reason`` is required. Raises ``NoPreviousVersion`` (after
    writing a ``rejection`` entry) when there is nothing to roll back to."""
    actor, trigger = _require(actor, "actor"), _require(trigger, "trigger")
    reason = _require(reason, "a rollback reason")
    stack = promotion_stack(db, model_name)
    ptr = db.get(MLProductionPointer, model_name)
    if ptr is None or len(stack) < 2:
        log_rejection(db, model_name=model_name, version_id=ptr.version_id if ptr else None, actor=actor,
                      trigger=trigger, reason="rollback refused: no previous promoted version",
                      inputs={"requested": "rollback", "reason": reason})
        raise NoPreviousVersion(f"model {model_name!r} has no previous promoted version to roll back to")
    current, target = stack[-1], stack[-2]
    if ptr.version_id != current:
        raise RegistryInconsistent(f"pointer says {ptr.version_id!r} but the audit log says {current!r}")
    rec = db.get(MLModelVersionRecord, target)
    if rec is None:
        raise RegistryInconsistent(f"previous version {target!r} has no version record")
    try:
        entry = _append(db, event_type="rollback", model_name=model_name, version_id=target, actor=actor,
                        trigger=trigger,
                        inputs={"from_version": current, "to_version": target, "reason": reason,
                                **({"proposal_id": proposal_id} if proposal_id else {})},
                        outcome={"rolled_back": True, "production_version": target, "previous_version": current,
                                 "artifact_sha256": rec.artifact_sha256,
                                 "target_gate_config_sha256": rec.gate_config_sha256})
        _set_pointer(db, ptr, model_name=model_name, version_id=target, audit_seq=entry.seq, actor=actor)
        _mirror_legacy_status(db, target, current, actor)
        if before_commit is not None:
            before_commit(db, entry)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return rec


# ── read side ────────────────────────────────────────────────────────────────

def verify_chain(db: Session) -> tuple:
    """(ok, problem). Recomputes every entry hash and checks the links."""
    prev, expect = GENESIS_HASH, 1
    for r in db.query(MLGovernanceAuditLog).order_by(MLGovernanceAuditLog.seq.asc()).all():
        if r.seq != expect:
            return False, f"gap in sequence at {expect}"
        if r.prev_hash != prev:
            return False, f"entry {r.seq} does not link to entry {r.seq - 1}"
        h = _entry_hash(seq=r.seq, event_type=r.event_type, model_name=r.model_name, version_id=r.version_id,
                        actor=r.actor, trigger=r.trigger, occurred_at=r.occurred_at, inputs=r.inputs,
                        outcome=r.outcome, prev_hash=r.prev_hash)
        if h != r.entry_hash:
            return False, f"entry {r.seq} content does not match its hash"
        prev, expect = r.entry_hash, expect + 1
    return True, None


def audit_entries(db: Session, *, model_name: Optional[str] = None, limit: int = 100) -> list:
    q = db.query(MLGovernanceAuditLog)
    if model_name:
        q = q.filter(MLGovernanceAuditLog.model_name == model_name)
    return [{"seq": r.seq, "event_type": r.event_type, "model_name": r.model_name, "version_id": r.version_id,
             "actor": r.actor, "trigger": r.trigger, "occurred_at": _iso(r.occurred_at), "inputs": r.inputs,
             "outcome": r.outcome, "entry_hash": r.entry_hash}
            for r in q.order_by(MLGovernanceAuditLog.seq.desc()).limit(limit).all()]


def version_manifest(rec: MLModelVersionRecord) -> dict:
    """The version record as one JSON document (what would be mirrored to
    object storage next to the artifact)."""
    return {**_record_fields(rec), "record_sha256": rec.record_sha256,
            "created_at": _iso(rec.created_at) if rec.created_at else None}


def count_audit(db: Session) -> int:
    return int(db.query(func.count(MLGovernanceAuditLog.seq)).scalar() or 0)
