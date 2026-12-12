"""Exchange halts -> typed data-quality events; listing snapshots -> dated ``active`` evidence.

Inputs come from ``data.providers.identifiers.exchange_halts`` (Nasdaq Trader halt
feed, NYSE halt download, Nasdaq Trader symbol directories). Those records are
keyed by symbol; this module attaches them to security IDs and hands them to the
existing stores. It adds no table.

Halts (``apply_halts``)
-----------------------
* The symbol is resolved on the halt date. Only ``resolved`` is used: an
  ambiguous, inferred-only or unknown symbol is reported as unresolved with the
  registry's reason, and nothing is written for it.
* One ``trading_halt`` event per (security, halt span), source ``*`` (a halt
  concerns the security whatever vendor series is read). Several halts of one
  security on the same span (a morning pause and an afternoon pause) are one
  event whose evidence lists every halt.
* Span and knowable date. A halt that resumed the same day, or has not resumed
  as far as the record says, is the halt date alone, knowable on the halt date.
  A halt that resumed on a later date spans halt date .. resumption date and is
  knowable on the resumption date: how long it lasted was not public before.
  When such a record arrives after a one-day event for the same halt was opened,
  the new event supersedes the old one (a resolution row; nothing is edited).
* The event is also not knowable before the ticker mapping that ties the symbol
  to the security: ``known_at`` is the later of the two.
* ``trading_halt`` is informational by default (it is the venue's statement that
  the security did not trade, not a defect in the data; sessions without bars
  are already ``missing_session`` events). ``blocking_kinds`` makes the halts of
  the named kinds blocking, for example ``{"regulatory_halt"}``.

Listing snapshots (``record_listing_evidence``)
-----------------------------------------------
A row of a dated symbol directory is positive evidence that the security was
listed on the file's creation date, so it becomes ``active`` status evidence for
that date. It is written only when the symbol resolves on that date with a
mapping already known on that date; test issues are skipped. The financial
status letter (D deficient, E delinquent, Q bankrupt, ...) goes into the note.
It is not a terminal status: a deficient or bankrupt issuer can still be listed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Collection, Dict, Iterable, List, Optional, Tuple

from sqlalchemy.orm import Session

from data.research_db.guard import require_research_bind

from app.models.security_master import SecurityStatusEvidence
from data.security_master.identifiers import IdentifierType, ValidationStatus
from data.security_master.quality import ANY_SOURCE, QualityEventType, QualityStore, Resolution
from data.security_master.registry import SecurityRegistry
from data.security_master.status import HistoryStatus, StatusEvidence, StatusStore

ACTOR = "halt_quality"
_SEVERITY = {"regulatory_halt": 2, "halt": 1, "volatility_pause": 0}


def halt_span(h: Any) -> Tuple[date, date, date]:
    """(start, end, known_at) of one ``HaltEvidence``. See the module docstring."""
    if h.end_date is None or h.end_date <= h.start_date:
        return h.start_date, h.start_date, h.known_at
    return h.start_date, h.end_date, max(h.known_at, h.end_date)


def _ticker_known_at(registry: SecurityRegistry, security_id: str, ticker: str, on: date) -> Optional[date]:
    dates = [m.known_at for m in registry.mappings_for(security_id, as_of=on)
             if m.id_type is IdentifierType.TICKER and m.value == ticker.upper()
             and m.validation_status is ValidationStatus.VALIDATED]
    return min(dates) if dates else None


@dataclass
class HaltApplyReport:
    opened: List[Tuple[str, int]] = field(default_factory=list)          # (security_id, event id)
    unchanged: int = 0
    superseded: List[int] = field(default_factory=list)                  # event ids
    unresolved: List[Tuple[Any, str]] = field(default_factory=list)     # (halt, reason)


def apply_halts(session: Session, halts: Iterable[Any], *, quality: Optional[QualityStore] = None,
                blocking_kinds: Collection[str] = ()) -> HaltApplyReport:
    """``exchange_halts.HaltEvidence`` rows -> ``trading_halt`` quality events. Idempotent."""
    require_research_bind(session)       # never the production database
    registry, q, report = SecurityRegistry(session), quality or QualityStore(session), HaltApplyReport()
    groups: Dict[Tuple[str, date, date], List[Tuple[Any, date]]] = {}
    for h in halts:
        res = registry.resolve(IdentifierType.TICKER, h.symbol, h.start_date)
        if not res.resolved:
            report.unresolved.append((h, f"symbol {h.symbol} on {h.start_date}: {res.outcome.value} "
                                         f"({res.reason_code})"))
            continue
        start, end, known = halt_span(h)
        mapping_known = _ticker_known_at(registry, res.security_id, h.symbol, h.start_date) or known
        groups.setdefault((res.security_id, start, end), []).append((h, max(known, mapping_known)))

    for (sid, start, end), items in sorted(groups.items()):
        items.sort(key=lambda x: (x[1], x[0].event_key))
        known = max(k for _, k in items)
        kind = max((h.kind for h, _ in items), key=lambda k: _SEVERITY.get(k, 1))
        evidence = {"halts": [{"symbol": h.symbol, "source": h.source, "kind": h.kind, "reason": h.reason,
                               "start": h.start_date.isoformat(),
                               "end": h.end_date.isoformat() if h.end_date else "",
                               "full_session": h.full_session, **h.evidence} for h, _ in items],
                    "span_rule": "same-day or unresumed: halt date only; resumed later: halt..resume, "
                                 "knowable on the resumption date"}
        reasons = ", ".join(sorted({h.reason or "?" for h, _ in items}))
        ev, created = q.open_event(
            sid, ANY_SOURCE, QualityEventType.TRADING_HALT, start, end, known_at=known,
            reason=f"{len(items)} exchange halt(s) {start}..{end} ({kind}; reason {reasons})",
            evidence=evidence, blocking=kind in blocking_kinds)
        if not created:
            report.unchanged += 1
            continue
        report.opened.append((sid, ev.id))
        if end > start:     # a shorter, earlier view of the same halt is superseded, never edited
            for old in q.events(sid, source=ANY_SOURCE, start=start, end=start, open_only=True,
                                event_type=QualityEventType.TRADING_HALT):
                if old.id != ev.id and old.source == ANY_SOURCE and old.start == start and old.end < end \
                        and old.known_at <= known:
                    q.resolve(old.id, resolved_on=known, reason=f"the halt resumed on {end}: event {ev.id} "
                                                                f"states its full span", actor=ACTOR,
                              resolution=Resolution.SUPERSEDED, superseded_by=ev.id)
                    report.superseded.append(old.id)
    return report


@dataclass
class ListingApplyReport:
    recorded: List[Tuple[str, str]] = field(default_factory=list)       # (security_id, symbol)
    unchanged: int = 0
    skipped: List[Tuple[Any, str]] = field(default_factory=list)


def record_listing_evidence(session: Session, rows: Iterable[Any]) -> ListingApplyReport:
    """``exchange_halts.ListingSnapshotRow`` rows -> ``active`` status evidence on the snapshot date."""
    require_research_bind(session)       # never the production database
    registry, store, report = SecurityRegistry(session), StatusStore(session), ListingApplyReport()
    for r in rows:
        if r.test_issue:
            report.skipped.append((r, "test issue"))
            continue
        res = registry.resolve(IdentifierType.TICKER, r.symbol, r.snapshot_date, knowledge_date=r.snapshot_date)
        if not res.resolved:
            report.skipped.append((r, f"symbol {r.symbol} on {r.snapshot_date}: {res.outcome.value} "
                                      f"({res.reason_code})"))
            continue
        source = f"{r.source}:{r.snapshot_date.isoformat()}"
        exists = (session.query(SecurityStatusEvidence)
                  .filter_by(security_id=res.security_id, evidence_source=source).first())
        if exists is not None:
            report.unchanged += 1
            continue
        status = f"; financial status {r.financial_status}" if r.financial_status else ""
        store.record(res.security_id, StatusEvidence(
            HistoryStatus.ACTIVE, source, r.snapshot_date,
            note=f"listed as {r.symbol} on {r.exchange} in the directory of {r.snapshot_date}{status}"))
        report.recorded.append((res.security_id, r.symbol))
    return report


__all__ = ["HaltApplyReport", "ListingApplyReport", "apply_halts", "halt_span", "record_listing_evidence"]
