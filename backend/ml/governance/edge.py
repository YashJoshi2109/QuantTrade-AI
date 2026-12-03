"""The edge copy of "which version is live": the Cloudflare KV key the
ml-inference worker reads (``model:<model_name>:production``).

The registry's production pointer is the source of truth. The KV key is a
mirror, written only here:

* ``governed_promote`` / ``governed_rollback`` move the pointer through
  ``ml.governance.registry`` (gates and audit unchanged) and then write the
  key. The KV write is a network call and cannot be part of the database
  transaction, so its outcome is recorded as an ``edge_sync`` audit entry:
  ``ok``, ``failed`` (after retries) or ``not_configured``.
* A failed or skipped write is never silent: the operation's result says so,
  the audit log says so, ``edge_status`` reports ``pending`` until a later
  successful write names the pointer's current audit entry, and the worker
  itself flags a mismatch (it trusts the origin's served version, not KV).
* ``reconcile`` compares pointer and key and reports drift; with
  ``repair=True`` it rewrites the key from the pointer (audited as
  ``edge_reconcile``). Repair only mirrors a state the gates already allowed;
  it cannot move the pointer.

``EdgeKV`` is the client seam. ``CloudflareKV`` is the real client (same REST
call the auto-promote Lambda used); tests use an in-memory fake.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Callable, Optional, Protocol, Sequence

from sqlalchemy.orm import Session

from app.models.ml_governance import MLGovernanceAuditLog, MLModelVersionRecord, MLProductionPointer
from ml.governance import registry

logger = logging.getLogger(__name__)

OK, FAILED, NOT_CONFIGURED = "ok", "failed", "not_configured"
IN_SYNC, PENDING, NEVER_SYNCED, NO_POINTER = "in_sync", "pending", "never_synced", "no_pointer"
DEFAULT_RETRY_DELAYS = (0.5, 2.0)          # seconds between the 3 attempts


class EdgeKV(Protocol):
    def get(self, key: str) -> Optional[dict]: ...

    def put(self, key: str, value: dict) -> None: ...


class CloudflareKV:
    """Cloudflare Workers KV over its REST API. Not used in tests."""

    def __init__(self, account_id: str, namespace_id: str, api_token: str, *, timeout: float = 10.0):
        self._base = (f"https://api.cloudflare.com/client/v4/accounts/{account_id}"
                      f"/storage/kv/namespaces/{namespace_id}/values/")
        self._headers = {"Authorization": f"Bearer {api_token}", "Content-Type": "application/json"}
        self._timeout = timeout

    @classmethod
    def from_env(cls, env: Optional[dict] = None) -> Optional["CloudflareKV"]:
        """A client when CF_ACCOUNT_ID, CF_KV_NAMESPACE_ID and CF_API_TOKEN are
        all set; otherwise None (the sync outcome is then ``not_configured``)."""
        env = os.environ if env is None else env
        vals = [str(env.get(k) or "").strip() for k in ("CF_ACCOUNT_ID", "CF_KV_NAMESPACE_ID", "CF_API_TOKEN")]
        return cls(*vals) if all(vals) else None

    def get(self, key: str) -> Optional[dict]:
        import requests
        r = requests.get(self._base + key, headers=self._headers, timeout=self._timeout)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        v = r.json()
        return v if isinstance(v, dict) else {"_unparsed": v}

    def put(self, key: str, value: dict) -> None:
        import requests
        r = requests.put(self._base + key, data=json.dumps(value), headers=self._headers, timeout=self._timeout)
        r.raise_for_status()


def kv_key(model_name: str) -> str:
    return f"model:{model_name}:production"


def desired_value(db: Session, model_name: str) -> dict:
    """What the key must hold for the current pointer. With no pointer it is
    an explicit tombstone, never a missing answer the worker could misread."""
    ptr = db.get(MLProductionPointer, model_name)
    if ptr is None:
        return {"version": None, "status": "no_governed_model", "model_name": model_name}
    rec = db.get(MLModelVersionRecord, ptr.version_id)
    metrics = ((rec.gate_report or {}).get("inputs") or {}).get("metrics") or {} if rec else {}
    return {
        "version": ptr.version_id,
        "status": "governed",
        "model_name": model_name,
        "artifact_sha256": rec.artifact_sha256 if rec else None,
        "pointer_revision": ptr.revision,
        "pointer_audit_seq": ptr.audit_seq,
        "promoted_at": registry._iso(ptr.updated_at),
        # Read by the worker since before governance; kept for compatibility.
        "avg_da": metrics.get("directional_accuracy"),
        "avg_ic": metrics.get("information_coefficient"),
    }


_COMPARED = ("version", "artifact_sha256", "pointer_revision", "pointer_audit_seq")


def _differences(want: dict, have: Optional[dict]) -> list:
    if have is None:
        return [] if want["version"] is None else ["key is missing"]
    return [f"{k}: edge {have.get(k)!r} != registry {want.get(k)!r}" for k in _COMPARED
            if have.get(k) != want.get(k)]


def sync(db: Session, model_name: str, kv: Optional[EdgeKV], *, actor: str, trigger: str, cause: str,
         retry_delays: Sequence[float] = DEFAULT_RETRY_DELAYS, sleep: Callable[[float], None] = time.sleep,
         event_type: str = "edge_sync") -> dict:
    """Write the key for the current pointer and record the outcome in the
    audit log. Never raises for a KV failure: the outcome is the return value
    (``status``: ok | failed | not_configured) and an audit entry."""
    key, want = kv_key(model_name), desired_value(db, model_name)
    attempts, error = 0, None
    if kv is None:
        status = NOT_CONFIGURED
        error = "no edge KV client configured (CF_ACCOUNT_ID, CF_KV_NAMESPACE_ID, CF_API_TOKEN)"
    else:
        status = FAILED
        for delay in (0.0, *retry_delays):
            if delay:
                sleep(delay)
            attempts += 1
            try:
                kv.put(key, want)
                status, error = OK, None
                break
            except Exception as exc:  # noqa: BLE001  (any client failure is a failed write)
                error = f"{type(exc).__name__}: {str(exc)[:200]}"
    outcome = {"status": status, "key": key, "attempts": attempts, "error": error,
               "version": want["version"], "pointer_audit_seq": want.get("pointer_audit_seq"),
               "pointer_revision": want.get("pointer_revision")}
    try:
        registry._append(db, event_type=event_type, model_name=model_name, version_id=want["version"],
                         actor=actor, trigger=trigger, inputs={"cause": cause, "key": key, "value": want},
                         outcome=outcome)
        db.commit()
    except Exception:
        db.rollback()
        raise
    if status != OK:
        logger.error("edge sync %s for %s (version %s): %s. Pointer and edge key differ until "
                     "`python -m ml.governance edge-reconcile --repair` succeeds.",
                     status, model_name, want["version"], error)
    return outcome


def edge_status(db: Session, model_name: str) -> dict:
    """From the audit log alone: is the last successful edge write the one
    for the pointer's current audit entry?"""
    ptr = db.get(MLProductionPointer, model_name)
    last = (db.query(MLGovernanceAuditLog)
            .filter(MLGovernanceAuditLog.model_name == model_name,
                    MLGovernanceAuditLog.event_type.in_(("edge_sync", "edge_reconcile")))
            .order_by(MLGovernanceAuditLog.seq.desc()).first())
    out = {"model_name": model_name, "key": kv_key(model_name),
           "pointer_version": ptr.version_id if ptr else None,
           "last_sync": ({"seq": last.seq, "status": (last.outcome or {}).get("status"),
                          "version": (last.outcome or {}).get("version"),
                          "error": (last.outcome or {}).get("error"),
                          "occurred_at": registry._iso(last.occurred_at)} if last else None)}
    if ptr is None:
        out["state"] = NO_POINTER
    elif last is None:
        out["state"] = NEVER_SYNCED
    else:
        o = last.outcome or {}
        current = o.get("status") == OK and o.get("pointer_audit_seq") == ptr.audit_seq \
            and o.get("version") == ptr.version_id
        out["state"] = IN_SYNC if current else PENDING
    return out


def reconcile(db: Session, kv: Optional[EdgeKV], model_names: Optional[Sequence[str]] = None, *,
              repair: bool = False, actor: str, trigger: str, **sync_kw: Any) -> list:
    """Compare every pointer (or the named models) with its edge key.
    Returns one row per model: {model_name, key, in_sync, differences,
    registry, edge, repaired, repair_outcome}. Reads only, unless ``repair``."""
    if kv is None:
        raise registry.GovernanceError("no edge KV client configured: cannot read the edge key")
    names = list(model_names) if model_names else [p.model_name for p in db.query(MLProductionPointer).all()]
    rows = []
    for name in names:
        want = desired_value(db, name)
        try:
            have, read_error = kv.get(kv_key(name)), None
        except Exception as exc:  # noqa: BLE001
            have, read_error = None, f"{type(exc).__name__}: {str(exc)[:200]}"
        diffs = [f"edge key unreadable: {read_error}"] if read_error else _differences(want, have)
        row = {"model_name": name, "key": kv_key(name), "in_sync": not diffs, "differences": diffs,
               "registry": want, "edge": have, "repaired": False, "repair_outcome": None}
        if diffs and repair:
            row["repair_outcome"] = sync(db, name, kv, actor=actor, trigger=trigger,
                                         cause="reconcile: " + "; ".join(diffs), event_type="edge_reconcile",
                                         **sync_kw)
            row["repaired"] = row["repair_outcome"]["status"] == OK
        rows.append(row)
    return rows


def governed_promote(db: Session, *, version_id: str, actor: str, trigger: str, reason: str = "",
                     kv: Optional[EdgeKV], **kw: Any) -> tuple:
    """``registry.promote`` then the edge write. Returns (record, edge_outcome).
    A refused promotion raises exactly as ``registry.promote`` does and
    writes nothing to the edge."""
    sync_kw = {k: kw.pop(k) for k in ("retry_delays", "sleep") if k in kw}
    rec = registry.promote(db, version_id=version_id, actor=actor, trigger=trigger, reason=reason, **kw)
    return rec, sync(db, rec.model_name, kv, actor=actor, trigger=trigger, cause=f"promotion of {version_id}",
                     **sync_kw)


def governed_rollback(db: Session, *, model_name: str, actor: str, trigger: str, reason: str,
                      kv: Optional[EdgeKV], **kw: Any) -> tuple:
    """``registry.rollback`` then the edge write. Returns (record, edge_outcome)."""
    sync_kw = {k: kw.pop(k) for k in ("retry_delays", "sleep") if k in kw}
    rec = registry.rollback(db, model_name=model_name, actor=actor, trigger=trigger, reason=reason, **kw)
    return rec, sync(db, model_name, kv, actor=actor, trigger=trigger, cause=f"rollback to {rec.version_id}",
                     **sync_kw)


def default_kv() -> Optional[EdgeKV]:
    return CloudflareKV.from_env()
