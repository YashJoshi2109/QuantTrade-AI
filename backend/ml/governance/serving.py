"""Which model version may be served: the registry's production pointer.

Every inference path asks ``resolve`` (or ``resolve_with_own_session``) and
serves only when the answer is ``governed``. The answer is never "the newest
file on disk": no pointer, a version without a passing gate report, a record
that does not match its hash, a missing artifact or an artifact whose content
hash differs from the version record all return an explicit status and no
artifact path.

What "a passing gate report" means here: the stored report is the framework's
own, says PASS with all 11 gates ``pass``, its inputs match their recorded
hash, and the version record matches its content hash. The report is NOT
re-evaluated under today's gate config on the request path: promotion already
did that (``registry.promote``), and a later threshold change must reach
serving as a reviewed proposal (rollback or re-promotion), not as a silent
outage. The gate config file is therefore not read here.

Pure Python + SQLAlchemy: no numpy, pandas or torch. Nothing is cached here.
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Optional
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.models.ml_governance import MLGovernanceAuditLog, MLModelVersionRecord, MLProductionPointer
from ml.governance import gates
from ml.governance.config import FRAMEWORK, N_GATES, sha256_json

logger = logging.getLogger(__name__)

GOVERNED = "governed"
NO_POINTER = "no_pointer"
NO_VERSION_RECORD = "no_version_record"
GATE_REPORT_NOT_PASSING = "gate_report_not_passing"
RECORD_HASH_MISMATCH = "record_hash_mismatch"
POINTER_NOT_AUDITED = "pointer_not_audited"
ARTIFACT_MISSING = "artifact_missing"
ARTIFACT_HASH_MISMATCH = "artifact_hash_mismatch"
REGISTRY_UNAVAILABLE = "registry_unavailable"

STATUSES = (GOVERNED, NO_POINTER, NO_VERSION_RECORD, GATE_REPORT_NOT_PASSING, RECORD_HASH_MISMATCH,
            POINTER_NOT_AUDITED, ARTIFACT_MISSING, ARTIFACT_HASH_MISMATCH, REGISTRY_UNAVAILABLE)

_REASONS = {
    NO_POINTER: "no model version has been promoted (the registry has no production pointer for this model)",
    NO_VERSION_RECORD: "the production pointer names a version that has no version record",
    GATE_REPORT_NOT_PASSING: "the live version has no passing 11-gate report",
    RECORD_HASH_MISMATCH: "the live version's record does not match its content hash",
    POINTER_NOT_AUDITED: "the production pointer is not explained by a promotion or rollback audit entry",
    ARTIFACT_MISSING: "the live version's artifact is not present on this host",
    ARTIFACT_HASH_MISMATCH: "the artifact on this host does not match the version record's content hash",
    REGISTRY_UNAVAILABLE: "the model registry could not be read",
}


def prediction_model_name(horizon: int) -> str:
    """The registry model name served by ``/api/v1/predictions`` for a horizon
    (also the name in the edge key ``model:lstm_h{h}:production``)."""
    return f"lstm_h{int(horizon)}"


@dataclass(frozen=True)
class ServingDecision:
    model_name: str
    status: str
    reason: str
    version_id: Optional[str] = None
    artifact_sha256: Optional[str] = None
    artifact_path: Optional[str] = None
    pointer_revision: Optional[int] = None
    pointer_audit_seq: Optional[int] = None

    @property
    def servable(self) -> bool:
        return self.status == GOVERNED

    def public(self) -> dict:
        """The block added to API responses and logs. No filesystem path."""
        d = asdict(self)
        d.pop("artifact_path")
        d["governed"] = self.servable
        return d


def _refuse(model_name: str, status: str, **kw: Any) -> ServingDecision:
    return ServingDecision(model_name=model_name, status=status, reason=_REASONS[status], **kw)


def local_artifact_path(artifact_uri: str, artifact_dir: Path | str) -> Path:
    """Where the artifact of a version record is expected on this host: its
    file name inside ``artifact_dir``. The URI's directory part is ignored, so
    a record can never point serving at a path outside ``artifact_dir``."""
    name = PurePosixPath(urlsplit(artifact_uri).path or artifact_uri).name
    if not name or name in (".", ".."):
        raise ValueError(f"artifact uri {artifact_uri!r} has no file name")
    return Path(artifact_dir) / name


def file_sha256(path: Path | str, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def stored_report_passes(report: Any) -> bool:
    """The stored report is the framework's own, PASS, all 11 gates ``pass``,
    and its inputs still match their recorded hash."""
    if not isinstance(report, dict) or report.get("framework") != FRAMEWORK:
        return False
    rows = report.get("gates")
    if not isinstance(rows, list) or len(rows) != N_GATES:
        return False
    if report.get("verdict") != gates.VERDICT_PASS or not all(
            isinstance(g, dict) and g.get("status") == gates.PASS for g in rows):
        return False
    try:
        return report.get("inputs_sha256") == sha256_json(gates._normalise(report.get("inputs")))
    except (TypeError, ValueError):
        return False


def pointer_state(db: Session, model_name: str) -> Optional[tuple]:
    """(version_id, revision) of the production pointer, or None. One primary
    key read; used to decide whether a cached answer is still the live version."""
    ptr = db.get(MLProductionPointer, model_name)
    return (ptr.version_id, ptr.revision) if ptr else None


def resolve(db: Optional[Session], model_name: str, *, artifact_dir: Path | str | None = None,
            verify_artifact: bool = True) -> ServingDecision:
    """The serving decision for ``model_name``.

    ``artifact_dir`` given: the artifact must exist there, and with
    ``verify_artifact`` its sha256 must equal the version record's. Without
    ``artifact_dir`` only the registry side is checked (edge key, lineage).
    Never raises: a registry error is ``registry_unavailable``."""
    if db is None:
        return _refuse(model_name, REGISTRY_UNAVAILABLE)
    try:
        from ml.governance import registry
        ptr = db.get(MLProductionPointer, model_name)
        if ptr is None:
            return _refuse(model_name, NO_POINTER)
        ids = {"version_id": ptr.version_id, "pointer_revision": ptr.revision, "pointer_audit_seq": ptr.audit_seq}
        rec = db.get(MLModelVersionRecord, ptr.version_id)
        if rec is None or rec.model_name != model_name:
            return _refuse(model_name, NO_VERSION_RECORD, **ids)
        ids["artifact_sha256"] = rec.artifact_sha256
        if rec.record_sha256 != registry.record_hash(registry._record_fields(rec)):
            return _refuse(model_name, RECORD_HASH_MISMATCH, **ids)
        if rec.gate_verdict != gates.VERDICT_PASS or not stored_report_passes(rec.gate_report):
            return _refuse(model_name, GATE_REPORT_NOT_PASSING, **ids)
        entry = db.get(MLGovernanceAuditLog, ptr.audit_seq)
        if (entry is None or entry.event_type not in ("promotion", "rollback")
                or entry.version_id != ptr.version_id or entry.model_name != model_name):
            return _refuse(model_name, POINTER_NOT_AUDITED, **ids)
    except Exception as exc:  # noqa: BLE001  (fail closed, visibly)
        logger.error("governed serving: registry read failed for %s: %s", model_name, type(exc).__name__)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return _refuse(model_name, REGISTRY_UNAVAILABLE)

    if artifact_dir is None:
        return ServingDecision(model_name=model_name, status=GOVERNED, reason="live version resolved", **ids)
    try:
        path = local_artifact_path(rec.artifact_uri, artifact_dir)
    except ValueError:
        return _refuse(model_name, ARTIFACT_MISSING, **ids)
    if not path.is_file():
        return _refuse(model_name, ARTIFACT_MISSING, **ids)
    decision = ServingDecision(model_name=model_name, status=GOVERNED, reason="live version resolved",
                               artifact_path=str(path), **ids)
    return verify_artifact_hash(decision) if verify_artifact else decision


def verify_artifact_hash(decision: ServingDecision) -> ServingDecision:
    """Hash the artifact and compare with the version record. Returns the
    decision unchanged on a match, a refusal otherwise."""
    if not decision.servable or not decision.artifact_path:
        return decision
    ids = {"version_id": decision.version_id, "artifact_sha256": decision.artifact_sha256,
           "pointer_revision": decision.pointer_revision, "pointer_audit_seq": decision.pointer_audit_seq}
    try:
        actual = file_sha256(decision.artifact_path)
    except OSError:
        return _refuse(decision.model_name, ARTIFACT_MISSING, **ids)
    if actual != decision.artifact_sha256:
        logger.error("governed serving: artifact hash mismatch for %s version %s (expected %s, got %s)",
                     decision.model_name, decision.version_id, decision.artifact_sha256, actual)
        return _refuse(decision.model_name, ARTIFACT_HASH_MISMATCH, **ids)
    return decision


def resolve_with_own_session(model_name: str, *, artifact_dir: Path | str | None = None,
                             verify_artifact: bool = True) -> ServingDecision:
    """``resolve`` for callers without a request-scoped session (services that
    load a model once). Opens and closes one short-lived session."""
    try:
        from app.db import database
        if database.SessionLocal is None:
            return _refuse(model_name, REGISTRY_UNAVAILABLE)
        db = database.SessionLocal()
    except Exception:  # noqa: BLE001
        return _refuse(model_name, REGISTRY_UNAVAILABLE)
    try:
        return resolve(db, model_name, artifact_dir=artifact_dir, verify_artifact=verify_artifact)
    finally:
        db.close()
