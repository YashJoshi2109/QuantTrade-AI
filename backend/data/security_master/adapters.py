"""Thin adapters between the security master and its neighbours.

Nothing here imports the neighbouring packages; the adapters are duck-typed on
attribute names so they work whether or not those packages are installed.

Discovery -> security master
----------------------------
``data.providers.identifiers.records`` emits ``IdentifierMappingRecord``
(id_type, id_value, source, knowable_at, pit_safe, validation_status,
valid_from, valid_to, attributes, flags) and ``DelistingEvidenceRecord``
(event, source, knowable_at, event_date, id_type, id_value, name, reference).

* ``mappings_from_discovery_records`` turns mapping records into the
  ``IdentifierMapping`` rows ``SecurityRegistry.ingest`` consumes.
* ``apply_delisting_evidence`` resolves each delisting record to a security ID
  and records history-status evidence. A record that does not resolve to
  exactly one security is reported, not applied.

Security master -> backtest
---------------------------
``ml.research_backtest.terminal`` expects ``get_status(security_id)`` and
``get_terminal_evidence(security_id)``. ``BacktestHistoryAdapter`` provides
both, bound to an as-of date and a raw-price vendor series.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy.orm import Session

from app.models.security_master import Security
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.raw_prices import RawPriceStore
from data.security_master.registry import ResolutionOutcome, SecurityRegistry
from data.security_master.status import (HistoryStatus, StatusEvidence, StatusStore, TerminalReturnBasis)

# Discovery validation_status values that mean "this identifier is good".
_DISCOVERY_OK = frozenset({"ok", "mapped"})

# DelistingEvidenceRecord.event -> history status. Only a Form 25 (removal from
# listing on an exchange) is treated as a delisting, and never as a confirmed
# failure: it is also filed for mergers, going-private deals and venue moves.
# Everything else says something ended without saying what, so it is recorded
# as missing_data evidence.
_DELISTING_EVENTS = {"form_25": HistoryStatus.DELISTED, "form_25_nse": HistoryStatus.DELISTED}


def _to_date(v: Any) -> Optional[date]:
    if v is None:
        return None
    try:
        if v != v:  # NaN / NaT
            return None
    except Exception:
        pass
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if hasattr(v, "date"):
        return v.date()
    return date.fromisoformat(str(v)[:10])


# Discovery flags that put the identity of the record itself in doubt. A record
# carrying one is reported and not ingested: a person decides.
_BLOCKING_FLAGS = frozenset({"possible_cusip_reuse"})


def _flags(rec: Any) -> frozenset:
    return frozenset(f.strip() for f in str(getattr(rec, "flags", "") or "").split(";") if f.strip())


def mappings_from_discovery_records(
    records: Iterable[Any],
    *,
    security_classes: Optional[Iterable[str]] = None,
) -> Tuple[List[IdentifierMapping], List[Tuple[Any, str]]]:
    """Discovery mapping records -> (rows for ``SecurityRegistry.ingest``, skipped with reason).

    Rules, per record (all rows of one CUSIP share ``subject_key = "cusip:<value>"``):

    * records whose ``validation_status`` is not ``ok``/``mapped`` or that have
      no ``knowable_at`` are skipped (ambiguous, unmapped, bad check digit,
      error, never fetched): no row is emitted, nothing is guessed
    * a record flagged ``possible_cusip_reuse`` (the same CUSIP under two
      issuer names that share no word) is skipped: it may be two securities
    * ``security_classes``: when given, a ``sec_13f_list`` record whose
      ``security_class`` attribute is not in it is skipped (pass the discovery
      layer's mappable classes to keep notes, warrants and options out)
    * CINS is carried as a CUSIP (same format and check digit)
    * ``known_at`` = ``knowable_at``. For OpenFIGI (``pit_safe=False``) that is
      the fetch date, so a point-in-time resolve with an earlier
      ``knowledge_date`` does not see it
    * ``sec_13f_list``: a validated CUSIP row from ``valid_from``, open-ended
      (the source's ``valid_to`` means "last seen", not "ended"). Only when the
      LAST list that shows the CUSIP marks it deleted (``deleted_quarter`` ==
      ``last_quarter``) a second version closes the interval at ``valid_to``,
      known on ``last_available_at`` (the day that list became public), never
      on the day the CUSIP was first seen. A CUSIP deleted and listed again
      gets a second open version known on ``last_available_at``.
    * ``sec_ftd``: a validated CUSIP row from the first settlement date, and a
      validated ticker row for exactly the observed settlement window
    * ``openfigi``: a validated CUSIP row, one FIGI row (composite FIGI, else
      share-class FIGI, else exchange-level FIGI), and the latest ticker as a
      one-day observation on the fetch date. That ticker is UNVALIDATED: it is
      what the security is called today, fetched today, so it is stored but it
      never resolves a ticker and never decides universe membership.
    """
    out: List[IdentifierMapping] = []
    skipped: List[Tuple[Any, str]] = []
    classes = None if security_classes is None else frozenset(security_classes)
    for rec in records:
        status = str(getattr(rec, "validation_status", "") or "")
        if status not in _DISCOVERY_OK:
            skipped.append((rec, f"validation_status={status or 'missing'}"))
            continue
        known = _to_date(getattr(rec, "knowable_at", None))
        if known is None:
            skipped.append((rec, "no knowable_at"))
            continue
        blocking = sorted(_flags(rec) & _BLOCKING_FLAGS)
        if blocking:
            skipped.append((rec, f"flagged {', '.join(blocking)}: needs review"))
            continue
        id_type = str(rec.id_type).upper()
        source = str(rec.source)
        attrs = dict(getattr(rec, "attributes", None) or {})
        pit_safe = bool(getattr(rec, "pit_safe", True))
        valid_from, valid_to = _to_date(rec.valid_from), _to_date(rec.valid_to)
        rows: List[dict] = []
        if id_type in ("CUSIP", "CINS"):
            subject = f"cusip:{str(rec.id_value).strip().upper()}"
            security_class = str(attrs.get("security_class") or "")
            if classes is not None and source == "sec_13f_list" and security_class not in classes:
                skipped.append((rec, f"security_class={security_class or 'missing'} is not ingested"))
                continue
            rows.append(dict(id_type=IdentifierType.CUSIP, value=rec.id_value, valid_from=valid_from,
                             valid_to=None))
            deleted_q = str(attrs.get("deleted_quarter") or "").strip()
            if deleted_q:
                last_q = str(attrs.get("last_quarter") or "").strip()
                later = _to_date(attrs.get("last_available_at")) or known
                ended = not last_q or deleted_q == last_q
                rows.append(dict(id_type=IdentifierType.CUSIP, value=rec.id_value, valid_from=valid_from,
                                 valid_to=valid_to if ended else None, known_at=later))
            if source == "sec_ftd" and attrs.get("ticker"):
                rows.append(dict(id_type=IdentifierType.TICKER, value=attrs["ticker"],
                                 valid_from=valid_from, valid_to=valid_to))
            if source == "openfigi":
                figi = attrs.get("composite_figi") or attrs.get("share_class_figi") or attrs.get("figi")
                if figi:
                    rows.append(dict(id_type=IdentifierType.FIGI, value=figi))
                if attrs.get("latest_ticker"):
                    rows.append(dict(id_type=IdentifierType.TICKER, value=attrs["latest_ticker"],
                                     valid_from=known, valid_to=known, exchange=attrs.get("exch_code"),
                                     validation_status=(ValidationStatus.VALIDATED if pit_safe
                                                        else ValidationStatus.UNVALIDATED)))
        elif id_type == "TICKER":
            subject = f"ticker:{str(rec.id_value).strip().upper()}"
            rows.append(dict(id_type=IdentifierType.TICKER, value=rec.id_value, valid_from=valid_from,
                             valid_to=valid_to))
        else:
            skipped.append((rec, f"unsupported id_type {id_type}"))
            continue
        try:
            built = [IdentifierMapping(**{"subject_key": subject, "known_at": known, "source": source,
                                          "validation_status": ValidationStatus.VALIDATED, **r}) for r in rows]
        except ValueError as e:
            skipped.append((rec, f"malformed identifier: {e}"))
            continue
        out.extend(built)
    return out, skipped


@dataclass
class DelistingApplyReport:
    applied: List[Tuple[str, str]] = field(default_factory=list)         # (security_id, status)
    unresolved: List[Tuple[Any, str]] = field(default_factory=list)      # (record, reason)


def status_evidence_from_delisting_record(rec: Any) -> StatusEvidence:
    """One discovery delisting record -> status evidence (never a terminal return:
    the source gives an event only, no price, return or recovery value)."""
    event = str(rec.event)
    status = _DELISTING_EVENTS.get(event, HistoryStatus.MISSING_DATA)
    source = f"{rec.source}:{event}" + (f":{rec.reference}" if getattr(rec, "reference", "") else "")
    note = ("Form 25: removed from listing; reason not stated (failure not confirmed)"
            if status is HistoryStatus.DELISTED
            else f"{event}: the source reports an ending without a reason; not treated as a delisting")
    return StatusEvidence(
        status=status, evidence_source=source[:200], evidence_date=_to_date(rec.knowable_at),
        effective_date=_to_date(getattr(rec, "event_date", None)) if status is HistoryStatus.DELISTED else None,
        note=note,
    )


def apply_delisting_evidence(session: Session, records: Iterable[Any]) -> DelistingApplyReport:
    """Record discovery delisting evidence against the securities it resolves to.

    The identifier (CUSIP or CIK) is resolved as of the event date, falling back
    to the knowable date. A CIK that covers several share classes is ambiguous
    and is reported, not applied to all of them."""
    registry, store, report = SecurityRegistry(session), StatusStore(session), DelistingApplyReport()
    for rec in records:
        id_type = {"CUSIP": IdentifierType.CUSIP, "CINS": IdentifierType.CUSIP,
                   "CIK": IdentifierType.CIK}.get(str(rec.id_type).upper())
        if id_type is None:
            report.unresolved.append((rec, f"unsupported id_type {rec.id_type}"))
            continue
        on = _to_date(getattr(rec, "event_date", None)) or _to_date(rec.knowable_at)
        res = registry.resolve(id_type, str(rec.id_value), on)
        if res.outcome is not ResolutionOutcome.RESOLVED:
            report.unresolved.append((rec, f"{res.outcome.value}: {res.reason}"))
            continue
        evidence = status_evidence_from_delisting_record(rec)
        store.record(res.security_id, evidence)
        report.applied.append((res.security_id, evidence.status.value))
    return report


# ---------------------------------------------------------------------------
# Backtest side
# ---------------------------------------------------------------------------

# The backtest names the acquired/merged class "acquired".
_BACKTEST_STATUS_NAME = {HistoryStatus.ACQUIRED_MERGED: "acquired"}


@dataclass(frozen=True)
class BacktestStatusRow:
    """Field-for-field ``ml.research_backtest.terminal.SecurityStatus`` (status as its string value)."""
    security_id: str
    status: str
    effective_date: Optional[date] = None
    failure_confirmed: bool = False
    evidence_source: Optional[str] = None
    evidence_date: Optional[date] = None        # extra: the backtest type has no such field


@dataclass(frozen=True)
class BacktestEvidenceRow:
    """Field-for-field ``ml.research_backtest.terminal.TerminalEvidence`` (kind as its string value)."""
    kind: str
    value: float
    source: str
    reference_price: Optional[float] = None
    as_of: Optional[date] = None
    verified: bool = False


class BacktestHistoryAdapter:
    """``HistoryStatusProvider`` + ``TerminalEvidenceProvider`` for the backtest.

    Bound to ``as_of`` (only evidence dated on or before it is read) and to
    ``price_source`` (the raw vendor series whose last close on or before
    ``as_of`` is the ``reference_price`` of price-based evidence).

    The backtest compares enum members by identity, so pass factories that
    build its own types from the neutral rows, for example::

        from ml.research_backtest import terminal as t
        adapter = BacktestHistoryAdapter(
            session, as_of, "vendor",
            status_factory=lambda r: t.SecurityStatus(
                r.security_id, t.HistoryStatus(r.status), r.effective_date,
                r.failure_confirmed, r.evidence_source),
            evidence_factory=lambda r: t.TerminalEvidence(
                t.TerminalBasis(r.kind), r.value, r.source, r.reference_price, r.as_of, r.verified),
        )

    Without factories the neutral rows are returned.
    """

    def __init__(self, session: Session, as_of: date, price_source: Optional[str] = None, *,
                 status_factory: Optional[Callable[[BacktestStatusRow], Any]] = None,
                 evidence_factory: Optional[Callable[[BacktestEvidenceRow], Any]] = None) -> None:
        self.session = session
        self.as_of = as_of
        self.price_source = price_source
        self._status_factory = status_factory or (lambda r: r)
        self._evidence_factory = evidence_factory or (lambda r: r)

    def get_status(self, security_id: str) -> Optional[Any]:
        """Status as of ``as_of``; None when the security ID is not known at all.

        A known security with no evidence is returned as ``unresolved`` with
        ``evidence_source=None``: unresolved is a classification, not an absence."""
        if self.session.get(Security, security_id) is None:
            return None
        st = StatusStore(self.session).status_as_of(security_id, self.as_of)
        return self._status_factory(BacktestStatusRow(
            security_id=security_id,
            status=_BACKTEST_STATUS_NAME.get(st.status, st.status.value),
            effective_date=st.effective_date,
            failure_confirmed=st.confirmed_failure,
            evidence_source=st.evidence_source,
            evidence_date=st.evidence_date,
        ))

    def get_terminal_evidence(self, security_id: str) -> Sequence[Any]:
        """Every terminal evidence row for the current terminal status, each
        with its own reference price and source. Empty when the security is not
        terminal or nothing states a return or value (the backtest then reports
        ``unavailable``)."""
        if self.session.get(Security, security_id) is None:
            return ()
        ref = None
        if self.price_source:
            bars = RawPriceStore(self.session).get_bars(security_id, self.price_source, end=self.as_of)
            ref = bars[-1].close if bars else None
        out = []
        for e in StatusStore(self.session).terminal_evidence(security_id, self.as_of):
            verified = e.terminal_basis is TerminalReturnBasis.VERIFIED_DELISTING_RETURN
            out.append(self._evidence_factory(BacktestEvidenceRow(
                kind=e.terminal_basis.value,
                value=e.terminal_return if verified else e.terminal_value_per_share,
                source=e.evidence_source,
                reference_price=None if verified else ref,
                as_of=e.evidence_date,
                verified=verified,
            )))
        return tuple(out)
