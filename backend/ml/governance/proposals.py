"""Controlled change and retraining proposals.

A proposal is an immutable record (``ml_change_proposals``) of what is
proposed, why and by whom, plus an append-only event history
(``ml_change_proposal_events``). Its status is the newest event's
``to_status`` and only moves along::

    opened -> evidence_attached -> approved -> executed
       |             |                |
       |             +-> rejected     +-> withdrawn
       +-> rejected / withdrawn       (evidence_attached -> withdrawn too)

``rejected``, ``executed`` and ``withdrawn`` are final. Any other move raises
``IllegalTransition``. Every move writes one audit-log entry in the same
commit as its event row.

Who may do what:

* Anyone, including an automated actor (the monitoring job, a workflow, an
  agent), may open a proposal, attach evidence and withdraw its own proposal.
* Approve, reject and execute are human acts: ``Actor.kind`` must be
  ``human`` and the id must not be a reserved automation identity. An
  automated actor gets ``HumanRequired``. The events table has a CHECK
  constraint that refuses such a row even from raw SQL.

Executing never bypasses the existing controls:

* ``promote``           calls ``registry.promote``: the stored report is
                        re-evaluated under the current approved gate config.
* ``rollback``          calls ``registry.rollback``.
* ``threshold_change``  only verifies that the gate config now on disk has the
                        proposed content hash AND an approval record written
                        by ``approve-config``. It writes no config.
* ``retrain`` / ``data_source_change``  record that a human carried the change
                        out (a reference is required). Nothing is launched.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.ml_governance import MLChangeProposal, MLChangeProposalEvent, MLModelVersionRecord
from ml.governance import edge, gates, registry
from ml.governance.config import GateConfig, load_config, sha256_json
from ml.governance.registry import GovernanceError

HUMAN, AUTOMATED = "human", "automated"
KINDS = ("retrain", "threshold_change", "rollback", "promote", "data_source_change")

OPENED, EVIDENCE, APPROVED, REJECTED, EXECUTED, WITHDRAWN = (
    "opened", "evidence_attached", "approved", "rejected", "executed", "withdrawn")
STATUSES = (OPENED, EVIDENCE, APPROVED, REJECTED, EXECUTED, WITHDRAWN)
FINAL = (REJECTED, EXECUTED, WITHDRAWN)
TRANSITIONS = {
    OPENED: (EVIDENCE, REJECTED, WITHDRAWN),
    EVIDENCE: (APPROVED, REJECTED, WITHDRAWN),
    APPROVED: (EXECUTED, WITHDRAWN),
    REJECTED: (), EXECUTED: (), WITHDRAWN: (),
}

# Evidence a proposal of each kind needs before it can be approved.
REQUIRED_EVIDENCE = {
    "promote": ("gate_report",),
    "rollback": ("justification",),
    "retrain": ("justification",),
    "threshold_change": ("config_diff",),
    "data_source_change": ("justification",),
}

_AUDIT_EVENT = {"opened": "proposal_opened", "evidence_attached": "proposal_evidence",
                "approved": "proposal_approved", "rejected": "proposal_rejected",
                "executed": "proposal_executed", "withdrawn": "proposal_withdrawn",
                "execution_refused": "proposal_execution_refused"}

# Identities that are automation whatever kind they claim.
_RESERVED = re.compile(
    r"^(auto[-_ ]?promote|ci([-_ ].*)?|ci-bot|github[-_ ]actions.*|monitoring([-_ ].*)?|workflow.*|agent.*|"
    r"system.*|scheduler.*|lambda.*|cron.*|service.*|automated.*|bot)$|\[bot\]$|^(agent|workflow|system|service|"
    r"automated|bot):", re.IGNORECASE)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class ProposalNotFound(GovernanceError):
    pass


class InvalidProposal(GovernanceError):
    pass


class IllegalTransition(GovernanceError):
    """The requested move is not allowed from the proposal's current status."""


class HumanRequired(GovernanceError):
    """An automated actor tried to approve, reject or execute a proposal."""


class ApprovalBlocked(GovernanceError):
    """Required evidence is missing."""


class ExecutionBlocked(GovernanceError):
    """The underlying governed operation refused; the proposal stays approved."""


@dataclass(frozen=True)
class Actor:
    id: str
    kind: str

    def __post_init__(self):
        if not isinstance(self.id, str) or not self.id.strip():
            raise GovernanceError("actor id is required")
        if self.kind not in (HUMAN, AUTOMATED):
            raise GovernanceError("actor kind must be 'human' or 'automated'")

    @property
    def is_human(self) -> bool:
        return self.kind == HUMAN and not _RESERVED.search(self.id.strip())


def human(actor_id: str) -> Actor:
    return Actor(actor_id, HUMAN)


def automated(actor_id: str) -> Actor:
    return Actor(actor_id, AUTOMATED)


def _require_human(actor: Actor, act: str) -> None:
    if not actor.is_human:
        raise HumanRequired(f"only a human may {act} a proposal; {actor.id!r} is an automated identity")


def _text(v: Any, what: str) -> str:
    if not isinstance(v, str) or not v.strip():
        raise InvalidProposal(f"{what} is required")
    return v.strip()


def _events(db: Session, proposal_id: str) -> list:
    return (db.query(MLChangeProposalEvent).filter(MLChangeProposalEvent.proposal_id == proposal_id)
            .order_by(MLChangeProposalEvent.seq.asc()).all())


def _load(db: Session, proposal_id: str) -> tuple:
    prop = db.get(MLChangeProposal, proposal_id)
    if prop is None:
        raise ProposalNotFound(f"proposal {proposal_id!r} not found")
    events = _events(db, proposal_id)
    if not events:
        raise registry.RegistryInconsistent(f"proposal {proposal_id!r} has no events")
    return prop, events


def _add_event(db: Session, prop: MLChangeProposal, events: list, *, event: str, to_status: str, actor: Actor,
               trigger: str, reason: str, details: Optional[dict] = None) -> MLChangeProposalEvent:
    """Add the event row and its audit entry to the session (not committed)."""
    current = events[-1].to_status if events else None
    details = gates._normalise(details or {})
    entry = registry._append(
        db, event_type=_AUDIT_EVENT[event], model_name=prop.model_name, version_id=prop.target_version_id,
        actor=actor.id, trigger=trigger,
        inputs={"proposal_id": prop.proposal_id, "kind": prop.kind, "actor_kind": actor.kind, "reason": reason,
                "details": details},
        outcome={"from_status": current, "to_status": to_status})
    row = MLChangeProposalEvent(
        proposal_id=prop.proposal_id, seq=(events[-1].seq + 1) if events else 1, event=event,
        from_status=current, to_status=to_status, actor=actor.id, actor_kind=actor.kind, reason=reason,
        details=details, occurred_at=registry._now(), audit_seq=entry.seq)
    db.add(row)
    db.flush()
    return row


def _move(db: Session, proposal_id: str, *, event: str, to_status: str, actor: Actor, trigger: str, reason: str,
          details: Optional[dict] = None, check=None) -> MLChangeProposalEvent:
    reason = _text(reason, "a reason")
    try:
        prop, events = _load(db, proposal_id)
        current = events[-1].to_status
        if to_status not in TRANSITIONS[current]:
            raise IllegalTransition(f"proposal {proposal_id!r} is {current!r}: it cannot move to {to_status!r}")
        if check is not None:
            check(prop, events)
        row = _add_event(db, prop, events, event=event, to_status=to_status, actor=actor, trigger=trigger,
                         reason=reason, details=details)
        db.commit()
        return row
    except IntegrityError as exc:
        db.rollback()
        raise registry.ConcurrentUpdate(f"proposal {proposal_id!r} changed concurrently") from exc
    except Exception:
        db.rollback()
        raise


# ── open / evidence ──────────────────────────────────────────────────────────

def open_proposal(db: Session, *, kind: str, model_name: str, summary: str, reason: str, actor: Actor,
                  trigger: str, target_version_id: Optional[str] = None, payload: Optional[dict] = None,
                  monitoring_report_id: Optional[str] = None, required_evidence: Optional[list] = None,
                  now: Optional[datetime] = None) -> MLChangeProposal:
    """Record a proposal (status ``opened``). Any actor may open one."""
    if kind not in KINDS:
        raise InvalidProposal(f"kind must be one of {KINDS}")
    if not isinstance(model_name, str) or not registry._NAME.match(model_name):
        raise InvalidProposal("model_name is required")
    summary, reason, trigger = _text(summary, "a summary"), _text(reason, "a reason"), _text(trigger, "a trigger")
    payload = gates._normalise(payload or {})
    if kind == "promote":
        rec = db.get(MLModelVersionRecord, target_version_id) if target_version_id else None
        if rec is None or rec.model_name != model_name:
            raise InvalidProposal("a promote proposal names a registered candidate version of this model")
    elif target_version_id is not None:
        raise InvalidProposal("only a promote proposal has a target version")
    if kind == "threshold_change" and not _SHA256.match(str(payload.get("proposed_config_sha256") or "")):
        raise InvalidProposal("a threshold_change proposal states payload.proposed_config_sha256 "
                              "(the content hash of the proposed gate config)")
    need = list(REQUIRED_EVIDENCE[kind])
    for extra in required_evidence or []:          # an opener may ask for more evidence, never less
        if not isinstance(extra, str) or not registry._NAME.match(extra):
            raise InvalidProposal("required_evidence entries are short names")
        if extra not in need:
            need.append(extra)
    at = now or registry._now()
    fields = {"kind": kind, "model_name": model_name, "target_version_id": target_version_id, "summary": summary,
              "reason": reason, "payload": payload, "required_evidence": need,
              "monitoring_report_id": monitoring_report_id, "opened_by": actor.id, "opened_by_kind": actor.kind,
              "trigger": trigger, "created_at": registry._iso(at)}
    digest = sha256_json(fields)
    prop = MLChangeProposal(proposal_id=f"prop-{at.strftime('%Y%m%dT%H%M%S')}-{digest[:10]}",
                            **{**fields, "created_at": at}, record_sha256=digest)
    try:
        if db.get(MLChangeProposal, prop.proposal_id) is not None:
            raise InvalidProposal(f"proposal {prop.proposal_id!r} already exists")
        db.add(prop)
        _add_event(db, prop, [], event="opened", to_status=OPENED, actor=actor, trigger=trigger, reason=reason,
                   details={"summary": summary, "required_evidence": need,
                            "monitoring_report_id": monitoring_report_id})
        db.commit()
    except Exception:
        db.rollback()
        raise
    return prop


def attach_evidence(db: Session, proposal_id: str, *, actor: Actor, trigger: str, kind: str, reference: str,
                    details: Optional[dict] = None) -> MLChangeProposalEvent:
    """Attach one piece of evidence. Allowed while ``opened`` or
    ``evidence_attached``; any actor. ``gate_report`` evidence is read from
    the registry here (the caller's word is not taken for the verdict)."""
    if not isinstance(kind, str) or not registry._NAME.match(kind):
        raise InvalidProposal("evidence kind is a short name")
    reference = _text(reference, "an evidence reference")
    try:
        prop, events = _load(db, proposal_id)
        current = events[-1].to_status
        if current not in (OPENED, EVIDENCE):
            raise IllegalTransition(f"proposal {proposal_id!r} is {current!r}: evidence can no longer be attached")
        body = {"evidence_kind": kind, "reference": reference, **gates._normalise(details or {})}
        if kind == "gate_report":
            rec = db.get(MLModelVersionRecord, prop.target_version_id) if prop.target_version_id else None
            if rec is None or reference != rec.version_id:
                raise InvalidProposal("gate_report evidence references the proposal's target version id")
            body["gate"] = gates.summary(rec.gate_report)
            body["record_sha256"] = rec.record_sha256
        row = _add_event(db, prop, events, event="evidence_attached", to_status=EVIDENCE, actor=actor,
                         trigger=trigger, reason=f"evidence: {kind}", details=body)
        db.commit()
        return row
    except IntegrityError as exc:
        db.rollback()
        raise registry.ConcurrentUpdate(f"proposal {proposal_id!r} changed concurrently") from exc
    except Exception:
        db.rollback()
        raise


def missing_evidence(prop: MLChangeProposal, events: list) -> list:
    have = {(e.details or {}).get("evidence_kind") for e in events if e.event == "evidence_attached"}
    return [k for k in prop.required_evidence or [] if k not in have]


# ── decisions (human only) ───────────────────────────────────────────────────

def approve(db: Session, proposal_id: str, *, actor: Actor, reason: str, trigger: str = "cli"
            ) -> MLChangeProposalEvent:
    _require_human(actor, "approve")

    def check(prop, events):
        missing = missing_evidence(prop, events)
        if missing:
            raise ApprovalBlocked(f"proposal {proposal_id!r} lacks required evidence: {', '.join(missing)}")

    return _move(db, proposal_id, event="approved", to_status=APPROVED, actor=actor, trigger=trigger,
                 reason=reason, check=check)


def reject(db: Session, proposal_id: str, *, actor: Actor, reason: str, trigger: str = "cli"
           ) -> MLChangeProposalEvent:
    _require_human(actor, "reject")
    return _move(db, proposal_id, event="rejected", to_status=REJECTED, actor=actor, trigger=trigger, reason=reason)


def withdraw(db: Session, proposal_id: str, *, actor: Actor, reason: str, trigger: str = "cli"
             ) -> MLChangeProposalEvent:
    """A human may withdraw any open or approved proposal; an automated actor
    only one it opened itself and that has not been approved."""
    def check(prop, events):
        if actor.is_human:
            return
        if prop.opened_by != actor.id or events[-1].to_status == APPROVED:
            raise HumanRequired("an automated actor may withdraw only its own, not yet approved proposal")

    return _move(db, proposal_id, event="withdrawn", to_status=WITHDRAWN, actor=actor, trigger=trigger,
                 reason=reason, check=check)


def execute(db: Session, proposal_id: str, *, actor: Actor, reason: str, trigger: str = "cli",
            reference: Optional[str] = None, gate_config: Optional[GateConfig] = None,
            kv: Optional[edge.EdgeKV] = None, **sync_kw: Any) -> dict:
    """Carry out an approved proposal. Returns {"proposal_id", "status",
    "result", "edge"}. A refusal by the underlying governed operation raises
    ``ExecutionBlocked`` (after recording it); the proposal stays approved."""
    _require_human(actor, "execute")
    reason = _text(reason, "a reason")
    prop, events = _load(db, proposal_id)
    current = events[-1].to_status
    if current != APPROVED:
        raise IllegalTransition(f"proposal {proposal_id!r} is {current!r}: only an approved proposal can be executed")

    def mark(details: dict):
        def _hook(session: Session, audit_entry=None) -> None:
            p, ev = _load(session, proposal_id)
            if ev[-1].to_status != APPROVED:
                raise IllegalTransition(f"proposal {proposal_id!r} is no longer approved")
            _add_event(session, p, ev, event="executed", to_status=EXECUTED, actor=actor, trigger=trigger,
                       reason=reason, details={**details, "governed_audit_seq": getattr(audit_entry, "seq", None)})
        return _hook

    def refused(why: str) -> ExecutionBlocked:
        db.rollback()
        p, ev = _load(db, proposal_id)
        _add_event(db, p, ev, event="execution_refused", to_status=APPROVED, actor=actor, trigger=trigger,
                   reason=why[:1000], details={"kind": p.kind})
        db.commit()
        return ExecutionBlocked(f"proposal {proposal_id!r} was not executed: {why}")

    edge_outcome, result = None, {}
    try:
        if prop.kind == "promote":
            rec, edge_outcome = edge.governed_promote(
                db, version_id=prop.target_version_id, actor=actor.id, trigger=trigger,
                reason=f"proposal {proposal_id}: {reason}", gate_config=gate_config, proposal_id=proposal_id,
                before_commit=mark({"promoted_version": prop.target_version_id}), kv=kv, **sync_kw)
            result = {"production_version": rec.version_id}
        elif prop.kind == "rollback":
            rec, edge_outcome = edge.governed_rollback(
                db, model_name=prop.model_name, actor=actor.id, trigger=trigger,
                reason=f"proposal {proposal_id}: {reason}", proposal_id=proposal_id,
                before_commit=mark({"rollback": True}), kv=kv, **sync_kw)
            result = {"production_version": rec.version_id}
        elif prop.kind == "threshold_change":
            cfg = gate_config or load_config()
            want = (prop.payload or {}).get("proposed_config_sha256")
            if cfg.sha256 != want:
                raise GovernanceError(f"the gate config on disk has content hash {cfg.sha256[:16]}, not the "
                                      f"proposed {str(want)[:16]}")
            if not cfg.approved:
                raise GovernanceError("the proposed gate config has no approval record: the reviewer records it "
                                      "with `python -m ml.governance approve-config` (the config lock)")
            mark({"config_sha256": cfg.sha256, "config_approval": {
                k: (cfg.approval or {}).get(k) for k in ("approved_by", "approved_at", "reference")}})(db)
            db.commit()
            result = {"config_sha256": cfg.sha256}
        else:                                   # retrain, data_source_change: done by a human elsewhere
            ref = _text(reference, "a reference to the work carried out (run id, pull request)")
            mark({"reference": ref, "note": "recorded only: nothing was launched from here"})(db)
            db.commit()
            result = {"reference": ref}
    except (IllegalTransition, InvalidProposal, HumanRequired):
        db.rollback()
        raise
    except IntegrityError as exc:
        db.rollback()
        raise registry.ConcurrentUpdate(f"proposal {proposal_id!r} changed concurrently") from exc
    except GovernanceError as exc:
        raise refused(f"{type(exc).__name__}: {exc}") from exc
    except Exception as exc:                    # e.g. GateConfigError: the lock refused
        from ml.governance.config import GateConfigError
        if isinstance(exc, GateConfigError):
            raise refused(f"{type(exc).__name__}: {exc}") from exc
        db.rollback()
        raise
    return {"proposal_id": proposal_id, "status": EXECUTED, "result": result, "edge": edge_outcome}


# ── read side ────────────────────────────────────────────────────────────────

def status(db: Session, proposal_id: str) -> str:
    return _load(db, proposal_id)[1][-1].to_status


def _event_dict(e: MLChangeProposalEvent) -> dict:
    return {"seq": e.seq, "event": e.event, "from_status": e.from_status, "to_status": e.to_status,
            "actor": e.actor, "actor_kind": e.actor_kind, "reason": e.reason, "details": e.details,
            "occurred_at": registry._iso(e.occurred_at), "audit_seq": e.audit_seq}


def describe(db: Session, proposal_id: str) -> dict:
    prop, events = _load(db, proposal_id)
    current = events[-1].to_status
    approval = next((e for e in reversed(events) if e.event == "approved"), None)
    return {
        "proposal_id": prop.proposal_id, "kind": prop.kind, "model_name": prop.model_name,
        "target_version_id": prop.target_version_id, "summary": prop.summary, "reason": prop.reason,
        "payload": prop.payload, "required_evidence": prop.required_evidence,
        "missing_evidence": missing_evidence(prop, events), "monitoring_report_id": prop.monitoring_report_id,
        "opened_by": prop.opened_by, "opened_by_kind": prop.opened_by_kind, "trigger": prop.trigger,
        "created_at": registry._iso(prop.created_at), "record_sha256": prop.record_sha256,
        "status": current, "allowed_next": list(TRANSITIONS[current]),
        "approval": ({"approved_by": approval.actor, "approved_at": registry._iso(approval.occurred_at),
                      "reason": approval.reason} if approval else None),
        "events": [_event_dict(e) for e in events],
    }


def list_proposals(db: Session, *, model_name: Optional[str] = None, status_in: Optional[tuple] = None,
                   limit: int = 50) -> list:
    q = db.query(MLChangeProposal)
    if model_name:
        q = q.filter(MLChangeProposal.model_name == model_name)
    out = []
    for p in q.order_by(MLChangeProposal.created_at.desc()).limit(max(1, min(limit, 500))).all():
        d = describe(db, p.proposal_id)
        if status_in is None or d["status"] in status_in:
            d.pop("events")
            out.append(d)
    return out


def open_for(db: Session, *, model_name: str, kind: str, opened_by: str) -> Optional[MLChangeProposal]:
    """The newest not-yet-final proposal of this kind, model and opener."""
    rows = (db.query(MLChangeProposal)
            .filter(MLChangeProposal.model_name == model_name, MLChangeProposal.kind == kind,
                    MLChangeProposal.opened_by == opened_by)
            .order_by(MLChangeProposal.created_at.desc()).all())
    for p in rows:
        if _events(db, p.proposal_id)[-1].to_status not in FINAL:
            return p
    return None
