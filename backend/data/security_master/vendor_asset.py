"""Vendor asset ids as corroborating reference identifiers.

A vendor asset id (``IdentifierType.VENDOR_ASSET``, value ``"<vendor>:<id>"``,
for example ``alpaca:<uuid>``) is one vendor's private key for an asset. In the
registry it is corroborating evidence only:

* it attaches to a security that already exists and that the symbol resolves to
  on the observation date; it never creates a security (it is not a strong
  identifier, so ``SecurityRegistry.ingest`` defers a group that has nothing
  else, and ``attach_asset_observation`` refuses when the symbol does not
  resolve to exactly one security)
* it is not point in time before it was observed: the mapping row starts on the
  observation date (``valid_from = known_at = observed_on``), so resolving it
  for an earlier date answers ``unknown``
* when the symbol resolves by an inferred ticker interval only, the row is
  stored UNVALIDATED

What it is good for: noticing that a symbol now points at a different asset.
If the security a symbol resolves to already carries another id of the same
vendor, or the observed id is already attached to another security, nothing is
attached and a review flag is raised.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

from sqlalchemy.orm import Session

from data.research_db.guard import require_research_bind

from app.models.security_master import SecurityReviewFlag
from data.security_master.identifiers import (IdentifierMapping, IdentifierType, ValidationStatus,
                                              normalise_identifier)
from data.security_master.registry import ResolutionOutcome, SecurityRegistry
from data.security_master.status import HistoryStatus, StatusEvidence
from data.security_master.ticker_intervals import TickerObservation

FLAG_ASSET_CHANGED = "vendor_asset_changed"
FLAG_ASSET_CONFLICT = "vendor_asset_conflict"
ATTACHED, UNCHANGED, NOT_ATTACHED, FLAGGED = "attached", "unchanged", "not_attached", "flagged"


def vendor_asset_value(vendor: str, asset_id: str) -> str:
    return normalise_identifier(IdentifierType.VENDOR_ASSET, f"{vendor}:{asset_id}")


@dataclass(frozen=True)
class AssetAttachResult:
    outcome: str                        # attached | unchanged | not_attached | flagged
    security_id: Optional[str]
    reason: str
    validation_status: Optional[ValidationStatus] = None


def _flag(session: Session, security_id: Optional[str], kind: str, detail: str, source: str) -> None:
    if session.query(SecurityReviewFlag).filter_by(kind=kind, detail=detail).first() is None:
        session.add(SecurityReviewFlag(security_id=security_id, kind=kind, detail=detail, source=source))
        session.flush()


def attach_asset_observation(session: Session, obs: Any) -> AssetAttachResult:
    """Attach one found asset record (``alpaca_assets.AssetObservation``) to the security
    its symbol resolves to on the observation date. See the module docstring."""
    require_research_bind(session)       # never the production database
    if not getattr(obs, "found", False) or not obs.asset_id:
        return AssetAttachResult(NOT_ATTACHED, None, f"asset lookup outcome is {obs.outcome}: nothing to attach")
    registry = SecurityRegistry(session)
    source = f"{obs.vendor}:assets"
    try:
        value = vendor_asset_value(obs.vendor, obs.asset_id)
    except ValueError as e:
        return AssetAttachResult(NOT_ATTACHED, None, str(e))
    res = registry.resolve(IdentifierType.TICKER, obs.symbol, obs.observed_on, include_inferred=True)
    if res.outcome is ResolutionOutcome.RESOLVED:
        status = ValidationStatus.VALIDATED
    elif res.outcome is ResolutionOutcome.INFERRED:
        status = ValidationStatus.UNVALIDATED
    else:
        return AssetAttachResult(
            NOT_ATTACHED, None,
            f"symbol {obs.symbol} on {obs.observed_on}: {res.outcome.value} ({res.reason_code}); "
            "a vendor asset id cannot create a security")
    sid = res.security_id

    owner = registry.resolve(IdentifierType.VENDOR_ASSET, value, obs.observed_on, include_unvalidated=True)
    if owner.candidates and sid not in owner.candidates:
        detail = (f"{value} is attached to {', '.join(owner.candidates)}, but symbol {obs.symbol} resolves to "
                  f"{sid} on {obs.observed_on}: the symbol or the asset moved")
        _flag(session, sid, FLAG_ASSET_CONFLICT, detail, source)
        return AssetAttachResult(FLAGGED, sid, detail)
    prefix = f"{obs.vendor}:"
    mine = [m for m in registry.mappings_for(sid, as_of=obs.observed_on)
            if m.id_type is IdentifierType.VENDOR_ASSET and m.value.startswith(prefix)]
    other = sorted({m.value for m in mine if m.value != value})
    if other:
        detail = (f"symbol {obs.symbol} now points at {value}; {sid} carries {', '.join(other)}: "
                  "the symbol points at a different asset than before")
        _flag(session, sid, FLAG_ASSET_CHANGED, detail, source)
        return AssetAttachResult(FLAGGED, sid, detail)
    added = registry.add_mapping(sid, IdentifierMapping(
        subject_key=f"{source}:{obs.symbol}", id_type=IdentifierType.VENDOR_ASSET, value=value,
        known_at=obs.observed_on, source=source, validation_status=status, valid_from=obs.observed_on))
    how = "observed ticker" if status is ValidationStatus.VALIDATED else "inferred ticker: stored unvalidated"
    return AssetAttachResult(ATTACHED if added else UNCHANGED, sid, f"{value} via {how} {obs.symbol}", status)


def status_evidence_from_asset(obs: Any) -> Optional[StatusEvidence]:
    """What an asset record is evidence of, on its fetch date. Never a terminal status.

    * active and tradable -> ``active``
    * found but inactive or not tradable -> ``missing_data`` (the vendor stopped
      carrying it; the cause is not established)
    * not found -> ``missing_data`` (this vendor never had the symbol; not proof of absence)
    * error -> None (no information)"""
    src = f"{obs.vendor}:assets:{obs.outcome}"
    if obs.outcome == "error":
        return None
    if obs.outcome == "not_found":
        return StatusEvidence(HistoryStatus.MISSING_DATA, src, obs.observed_on,
                              note=f"vendor has no asset record for {obs.symbol}; not proof of absence")
    if obs.status == "active" and obs.tradable is not False:
        return StatusEvidence(HistoryStatus.ACTIVE, src, obs.observed_on,
                              note=f"vendor asset {obs.asset_id} active on {obs.exchange or 'unknown exchange'}")
    return StatusEvidence(HistoryStatus.MISSING_DATA, src, obs.observed_on,
                          note=f"vendor asset {obs.asset_id} status={obs.status or 'unknown'} "
                               f"tradable={obs.tradable}; cause not established")


def ticker_observation_from_asset(security_id: str, obs: Any) -> Optional[TickerObservation]:
    """A found, active asset record as a *current* (not point-in-time) ticker observation
    for ``ticker_intervals``: it is compared with dated intervals and never extends one."""
    if not getattr(obs, "active", False):
        return None
    return TickerObservation(security_id, obs.symbol, obs.observed_on, obs.observed_on, f"{obs.vendor}:assets",
                             obs.observed_on, obs.exchange, pit_safe=False)
