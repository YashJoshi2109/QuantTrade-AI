"""Coverage intervals and data-quality events: what is known complete, and what is known wrong.

Two append-only records per security and source (tables in ``app.models.pit_data``):

* a **coverage interval** says "every trading session of [start, end] is
  accounted for". ``raw_bars`` coverage is derived from the bars actually in
  the raw price store after a verified ingest, counted against the trading
  calendar; ``action_reconciliation`` coverage is written by
  ``action_reconcile`` for the range it compared.
* a **data-quality event** is a typed problem over a date interval, with
  evidence. A *blocking* event is a quality exclusion that consumers must
  honour; an informational one is reported and does not block.

Nothing is edited. A coverage interval is withdrawn by a retraction row, an
event is closed or superseded by a resolution row, and both carry the date the
change became known, so the state "as of D" can always be rebuilt:

    event open on D      known_at <= D and no resolution with resolved_on <= D
    coverage valid on D  known_at <= D and no retraction with retracted_on <= D

The question consumers ask is ``QualityStore.query``: is [security, start,
end] fully covered and free of open blocking events as of D? The answer is a
``CoverageAnswer`` with a three-valued status and the reasons:

    NOT_COVERED  an open blocking event overlaps the interval
    UNKNOWN      nothing vouches for at least one session (or the interval
                 reaches past D, or holds no session). Unknown is not covered.
    COVERED      every session lies in a valid coverage interval of every
                 requested kind, and no open blocking event overlaps

``CoverageAnswer`` refuses ``bool()``: a caller has to read ``.covered`` or
``.status``, so an answer object can never be mistaken for a yes.

Blocking by default: missing_session, fetch_unresolved, quarantined_rename,
fingerprint_mismatch, unresolved_action_interval, off_calendar_bar.
Informational by default: halted_no_volume (the bar is a valid mark; whether
it can fill an order is the backtest's rule, ``Bar.tradable``), restated_bar
(both versions are stored; a snapshot pins which one is read) and
unconfirmed_small_action (a reported corporate action too small for the prices
to confirm and contradicted by nothing; the realized-return view applies it
and reports the error bound, see ``action_reconcile`` and ``pit_policy``) and
trading_halt (an exchange's published halt or pause, see ``halt_quality``: the
venue's statement that the security did not trade, not a defect of the data).
"""
from __future__ import annotations

import json
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy.orm import Session

from app.models.pit_data import CoverageInterval, CoverageRetraction, DataQualityEvent, DataQualityResolution
from app.models.security_master import Security
from data.research_db.guard import require_research_bind
from data.security_master.raw_prices import RawPriceStore
from data.security_master.trading_calendar import CALENDAR_EPOCH, TradingCalendar, pinned_cache_securities

ANY_SOURCE = "*"                 # an event that concerns the security whatever the vendor series


class QualityEventType(str, Enum):
    MISSING_SESSION = "missing_session"
    FETCH_UNRESOLVED = "fetch_unresolved"
    QUARANTINED_RENAME = "quarantined_rename"
    FINGERPRINT_MISMATCH = "fingerprint_mismatch"
    UNRESOLVED_ACTION_INTERVAL = "unresolved_action_interval"
    HALTED_NO_VOLUME = "halted_no_volume"
    RESTATED_BAR = "restated_bar"
    OFF_CALENDAR_BAR = "off_calendar_bar"
    UNCONFIRMED_SMALL_ACTION = "unconfirmed_small_action"
    TRADING_HALT = "trading_halt"


INFORMATIONAL_TYPES = frozenset({QualityEventType.HALTED_NO_VOLUME, QualityEventType.RESTATED_BAR,
                                 QualityEventType.UNCONFIRMED_SMALL_ACTION, QualityEventType.TRADING_HALT})


class CoverageKind(str, Enum):
    RAW_BARS = "raw_bars"
    ACTION_RECONCILIATION = "action_reconciliation"


class CoverageStatus(str, Enum):
    COVERED = "covered"
    NOT_COVERED = "not_covered"
    UNKNOWN = "unknown"


class Resolution(str, Enum):
    CLOSED = "closed"
    SUPERSEDED = "superseded"


@dataclass(frozen=True)
class QualityEvent:
    id: int
    security_id: str
    source: str
    event_type: QualityEventType
    blocking: bool
    start: date
    end: date
    known_at: date
    reason: str
    evidence: Dict[str, Any]
    event_key: str
    resolution: Optional[Resolution] = None        # as of the date the event was read for
    resolved_on: Optional[date] = None
    superseded_by: Optional[int] = None

    @property
    def is_open(self) -> bool:
        return self.resolution is None

    def overlaps(self, start: date, end: date) -> bool:
        return self.start <= end and start <= self.end


@dataclass(frozen=True)
class CoverageRecord:
    id: int
    security_id: str
    source: str
    kind: CoverageKind
    start: date
    end: date
    n_sessions: int
    calendar_version: str
    known_at: date
    evidence: Dict[str, Any]
    retracted_on: Optional[date] = None


@dataclass(frozen=True)
class CoverageAnswer:
    security_id: str
    source: str
    start: date
    end: date
    as_of: date
    kinds: Tuple[CoverageKind, ...]
    status: CoverageStatus
    reasons: Tuple[str, ...]
    sessions_expected: int
    uncovered_sessions: Tuple[Tuple[str, date], ...]        # (kind, session) nothing vouches for
    blocking_events: Tuple[QualityEvent, ...]
    informational_events: Tuple[QualityEvent, ...]

    @property
    def covered(self) -> bool:
        return self.status is CoverageStatus.COVERED

    def __bool__(self) -> bool:
        raise TypeError("a CoverageAnswer is not a boolean: read .covered or .status and the reasons")


@dataclass
class CoverageDerivation:
    intervals: List[CoverageRecord] = field(default_factory=list)
    events_opened: List[QualityEvent] = field(default_factory=list)
    events_closed: List[int] = field(default_factory=list)


def _dumps(obj: Optional[Mapping[str, Any]]) -> str:
    return json.dumps(obj or {}, sort_keys=True, default=str)


def _runs(sessions: Sequence[date], have: Iterable[date]) -> Tuple[List[Tuple[date, date, int]],
                                                                 List[Tuple[date, date, int]]]:
    """Split an ordered session list into maximal runs that are / are not in ``have``."""
    have = set(have)
    present: List[Tuple[date, date, int]] = []
    absent: List[Tuple[date, date, int]] = []
    i = 0
    while i < len(sessions):
        flag = sessions[i] in have
        j = i
        while j + 1 < len(sessions) and (sessions[j + 1] in have) == flag:
            j += 1
        (present if flag else absent).append((sessions[i], sessions[j], j - i + 1))
        i = j + 1
    return present, absent


class QualityStore:
    """Reads and appends coverage intervals and quality events.

    ``high_water`` (table name -> highest row id) restricts every read to the
    rows that existed when a snapshot was taken; writes are refused then."""

    def __init__(self, session: Session, *, calendar: Optional[TradingCalendar] = None,
                 high_water: Optional[Mapping[str, int]] = None) -> None:
        require_research_bind(session)       # never the production database
        self.session = session
        self.calendar = calendar or TradingCalendar()
        self.high_water = dict(high_water) if high_water is not None else None

    # ------------------------------------------------------------------ helpers

    def _q(self, model):
        q = self.session.query(model)
        if self.high_water is not None:
            q = q.filter(model.id <= self.high_water.get(model.__tablename__, 0))
        return q

    def _writable(self) -> None:
        if self.high_water is not None:
            raise RuntimeError("this QualityStore is pinned to a snapshot and is read-only")

    def _require_security(self, security_id: str) -> None:
        if self.session.get(Security, security_id) is None:
            raise KeyError(f"unknown security_id {security_id!r}")

    def _event(self, row: DataQualityEvent, res: Optional[DataQualityResolution]) -> QualityEvent:
        return QualityEvent(
            id=row.id, security_id=row.security_id, source=row.source,
            event_type=QualityEventType(row.event_type), blocking=bool(row.blocking), start=row.start_date,
            end=row.end_date, known_at=row.known_at, reason=row.reason, evidence=json.loads(row.evidence),
            event_key=row.event_key,
            resolution=Resolution(res.resolution) if res is not None else None,
            resolved_on=res.resolved_on if res is not None else None,
            superseded_by=res.superseded_by_event_id if res is not None else None)

    # ------------------------------------------------------------------- events

    def open_event(self, security_id: str, source: str, event_type: QualityEventType, start: date, end: date, *,
                   known_at: date, reason: str, evidence: Optional[Mapping[str, Any]] = None,
                   blocking: Optional[bool] = None) -> Tuple[QualityEvent, bool]:
        """Open an event. Returns (event, created). The same problem reported
        again while it is still open is the same event (idempotent); after it
        was resolved, a new event is opened."""
        self._writable()
        self._require_security(security_id)
        event_type = QualityEventType(event_type)
        if end < start:
            raise ValueError(f"event interval {start}..{end} is not ordered")
        if not (reason or "").strip():
            raise ValueError("an event needs a reason")
        base = f"{security_id}|{source}|{event_type.value}|{start.isoformat()}|{end.isoformat()}"
        same = self.session.query(DataQualityEvent).filter(
            (DataQualityEvent.event_key == base) | DataQualityEvent.event_key.like(base + "#%")).all()
        for row in same:
            if self.session.query(DataQualityResolution).filter_by(event_id=row.id).first() is None:
                return self._event(row, None), False
        key = base if not same else f"{base}#{len(same) + 1}"
        row = DataQualityEvent(
            security_id=security_id, source=source, event_type=event_type.value,
            blocking=(event_type not in INFORMATIONAL_TYPES) if blocking is None else bool(blocking),
            start_date=start, end_date=end, known_at=known_at, reason=reason, evidence=_dumps(evidence),
            event_key=key)
        self.session.add(row)
        self.session.flush()
        return self._event(row, None), True

    def resolve(self, event_id: int, *, resolved_on: date, reason: str, actor: str,
                resolution: Resolution = Resolution.CLOSED, superseded_by: Optional[int] = None,
                evidence: Optional[Mapping[str, Any]] = None) -> None:
        """Close or supersede an event with a new row; the event itself is never edited."""
        self._writable()
        resolution = Resolution(resolution)
        row = self.session.get(DataQualityEvent, event_id)
        if row is None:
            raise KeyError(f"no quality event {event_id}")
        if not (reason or "").strip() or not (actor or "").strip():
            raise ValueError("a resolution needs a reason and an actor")
        if resolved_on < row.known_at:
            raise ValueError(f"resolved_on {resolved_on} is before the event was opened ({row.known_at})")
        if self.session.query(DataQualityResolution).filter_by(event_id=event_id).first() is not None:
            raise ValueError(f"quality event {event_id} is already resolved; open a new event instead")
        if resolution is Resolution.SUPERSEDED:
            if superseded_by is None or self.session.get(DataQualityEvent, superseded_by) is None:
                raise ValueError("superseded needs the id of the event that replaces this one")
        elif superseded_by is not None:
            raise ValueError("superseded_by is only for a superseded resolution")
        self.session.add(DataQualityResolution(
            event_id=event_id, resolution=resolution.value, resolved_on=resolved_on,
            superseded_by_event_id=superseded_by, reason=reason, evidence=_dumps(evidence), actor=actor))
        self.session.flush()

    def events(self, security_id: str, *, source: Optional[str] = None, start: Optional[date] = None,
               end: Optional[date] = None, as_of: Optional[date] = None, open_only: bool = False,
               event_type: Optional[QualityEventType] = None) -> List[QualityEvent]:
        """Events of a security overlapping [start, end], as they stood on ``as_of``.

        ``source`` keeps the events of that vendor series and the ones recorded
        for any series (``ANY_SOURCE``)."""
        if self.high_water is not None:
            return self._pinned_events(security_id, source, start, end, as_of, open_only, event_type)
        q = self._q(DataQualityEvent).filter(DataQualityEvent.security_id == security_id)
        if source is not None:
            q = q.filter(DataQualityEvent.source.in_([source, ANY_SOURCE]))
        if event_type is not None:
            q = q.filter(DataQualityEvent.event_type == QualityEventType(event_type).value)
        if start is not None:
            q = q.filter(DataQualityEvent.end_date >= start)
        if end is not None:
            q = q.filter(DataQualityEvent.start_date <= end)
        if as_of is not None:
            q = q.filter(DataQualityEvent.known_at <= as_of)
        rows = q.order_by(DataQualityEvent.start_date, DataQualityEvent.id).all()
        if not rows:
            return []
        res_q = self._q(DataQualityResolution).filter(DataQualityResolution.event_id.in_([r.id for r in rows]))
        if as_of is not None:
            res_q = res_q.filter(DataQualityResolution.resolved_on <= as_of)
        resolutions = {r.event_id: r for r in res_q.all()}
        out = [self._event(r, resolutions.get(r.id)) for r in rows]
        return [e for e in out if e.is_open] if open_only else out

    # A pinned store reads rows that can no longer change (ids at or below the high-water mark;
    # events, resolutions, intervals and retractions are append-only), so it reads each
    # security's rows once and applies the same filters in memory. The dataset builder asks
    # the same questions once per signal date; each answer cost two database round trips.
    PINNED_CACHE_SECURITIES = pinned_cache_securities()

    def _pinned_cache(self, name: str, security_id: str, load):
        cache = self.__dict__.setdefault(f"_cache_{name}", OrderedDict())
        hit = cache.get(security_id)
        if hit is None:
            hit = cache[security_id] = load()
            if len(cache) > self.PINNED_CACHE_SECURITIES:
                cache.popitem(last=False)
        else:
            cache.move_to_end(security_id)
        return hit

    def _pinned_events(self, security_id, source, start, end, as_of, open_only, event_type) -> List[QualityEvent]:
        def load():
            rows = (self._q(DataQualityEvent).filter(DataQualityEvent.security_id == security_id)
                    .order_by(DataQualityEvent.start_date, DataQualityEvent.id).all())
            res = {}
            if rows:
                for r in self._q(DataQualityResolution).filter(
                        DataQualityResolution.event_id.in_([r.id for r in rows])).all():
                    res[r.event_id] = r
            return rows, res

        rows, resolutions = self._pinned_cache("events", security_id, load)
        kind = QualityEventType(event_type).value if event_type is not None else None
        out = []
        for r in rows:
            if ((source is not None and r.source not in (source, ANY_SOURCE))
                    or (kind is not None and r.event_type != kind)
                    or (start is not None and r.end_date < start) or (end is not None and r.start_date > end)
                    or (as_of is not None and r.known_at > as_of)):
                continue
            res = resolutions.get(r.id)
            if res is not None and as_of is not None and res.resolved_on > as_of:
                res = None
            e = self._event(r, res)
            if not open_only or e.is_open:
                out.append(e)
        return out

    # ----------------------------------------------------------------- coverage

    def _coverage(self, row: CoverageInterval, retracted_on: Optional[date]) -> CoverageRecord:
        return CoverageRecord(row.id, row.security_id, row.source, CoverageKind(row.kind), row.start_date,
                              row.end_date, row.n_sessions, row.calendar_version, row.known_at,
                              json.loads(row.evidence), retracted_on)

    def record_coverage(self, security_id: str, source: str, kind: CoverageKind, start: date, end: date, *,
                        known_at: date, evidence: Mapping[str, Any]) -> Tuple[CoverageRecord, bool]:
        """Vouch for [start, end]. Returns (record, created); identical input is a no-op."""
        self._writable()
        self._require_security(security_id)
        kind = CoverageKind(kind)
        sessions = self.calendar.sessions(start, end)
        if end < start or not sessions:
            raise ValueError(f"coverage interval {start}..{end} holds no trading session")
        if not evidence:
            raise ValueError("coverage needs evidence: what established that the interval is complete")
        key = f"{security_id}|{source}|{kind.value}|{start.isoformat()}|{end.isoformat()}|{known_at.isoformat()}"
        row = self.session.query(CoverageInterval).filter_by(interval_key=key).first()
        if row is not None:
            return self._coverage(row, None), False
        row = CoverageInterval(
            security_id=security_id, source=source, kind=kind.value, start_date=start, end_date=end,
            n_sessions=len(sessions), calendar_version=self.calendar.version(CALENDAR_EPOCH, end),
            known_at=known_at, evidence=_dumps(evidence), interval_key=key)
        self.session.add(row)
        self.session.flush()
        return self._coverage(row, None), True

    def retract_coverage(self, coverage_id: int, *, retracted_on: date, reason: str,
                         evidence: Optional[Mapping[str, Any]] = None) -> None:
        self._writable()
        row = self.session.get(CoverageInterval, coverage_id)
        if row is None:
            raise KeyError(f"no coverage interval {coverage_id}")
        if not (reason or "").strip():
            raise ValueError("a retraction needs a reason")
        if retracted_on < row.known_at:
            raise ValueError(f"retracted_on {retracted_on} is before the interval was recorded ({row.known_at})")
        if self.session.query(CoverageRetraction).filter_by(coverage_id=coverage_id).first() is not None:
            raise ValueError(f"coverage interval {coverage_id} is already retracted")
        self.session.add(CoverageRetraction(coverage_id=coverage_id, retracted_on=retracted_on, reason=reason,
                                            evidence=_dumps(evidence)))
        self.session.flush()

    def coverage_intervals(self, security_id: str, source: str, kind: CoverageKind, *,
                           as_of: Optional[date] = None, include_retracted: bool = False) -> List[CoverageRecord]:
        if self.high_water is not None:
            def load():
                rows = (self._q(CoverageInterval).filter_by(security_id=security_id)
                        .order_by(CoverageInterval.start_date, CoverageInterval.id).all())
                ret = {}
                if rows:
                    for r in self._q(CoverageRetraction).filter(
                            CoverageRetraction.coverage_id.in_([r.id for r in rows])).all():
                        ret[r.coverage_id] = r.retracted_on
                return rows, ret

            rows, retractions = self._pinned_cache("coverage", security_id, load)
            want = CoverageKind(kind).value
            out = []
            for r in rows:
                if r.source != source or r.kind != want or (as_of is not None and r.known_at > as_of):
                    continue
                on = retractions.get(r.id)
                if on is not None and as_of is not None and on > as_of:
                    on = None
                if include_retracted or on is None:
                    out.append(self._coverage(r, on))
            return out
        q = self._q(CoverageInterval).filter_by(security_id=security_id, source=source,
                                                kind=CoverageKind(kind).value)
        if as_of is not None:
            q = q.filter(CoverageInterval.known_at <= as_of)
        rows = q.order_by(CoverageInterval.start_date, CoverageInterval.id).all()
        if not rows:
            return []
        ret_q = self._q(CoverageRetraction).filter(CoverageRetraction.coverage_id.in_([r.id for r in rows]))
        if as_of is not None:
            ret_q = ret_q.filter(CoverageRetraction.retracted_on <= as_of)
        retracted = {r.coverage_id: r.retracted_on for r in ret_q.all()}
        out = [self._coverage(r, retracted.get(r.id)) for r in rows]
        return out if include_retracted else [c for c in out if c.retracted_on is None]

    # -------------------------------------------------------------------- query

    def query(self, security_id: str, source: str, start: date, end: date, *, as_of: date,
              kinds: Sequence[CoverageKind] = (CoverageKind.RAW_BARS,)) -> CoverageAnswer:
        """Is [start, end] fully covered and free of open blocking events as of ``as_of``?"""
        self._require_security(security_id)
        if end < start:
            raise ValueError(f"interval {start}..{end} is not ordered")
        kinds = tuple(CoverageKind(k) for k in kinds)
        if not kinds:
            raise ValueError("at least one coverage kind is required")
        sessions = self.calendar.sessions(start, end)
        events = self.events(security_id, source=source, start=start, end=end, as_of=as_of, open_only=True)
        blocking = tuple(e for e in events if e.blocking)
        informational = tuple(e for e in events if not e.blocking)

        reasons: List[str] = []
        uncovered: List[Tuple[str, date]] = []
        unknown = False
        if end > as_of:
            unknown = True
            reasons.append(f"the interval ends {end}, after the as-of date {as_of}: nothing later is known")
        if not sessions:
            unknown = True
            reasons.append(f"{start}..{end} holds no trading session")
        for kind in kinds:
            vouched: set = set()
            for c in self.coverage_intervals(security_id, source, kind, as_of=as_of):
                now = self.calendar.sessions(c.start, c.end)
                if len(now) != c.n_sessions:
                    reasons.append(
                        f"{kind.value} coverage {c.start}..{c.end} was recorded for {c.n_sessions} sessions but "
                        f"the calendar now has {len(now)}: not relied on")
                    continue
                vouched.update(now)
            missing = [d for d in sessions if d not in vouched]
            if missing:
                unknown = True
                uncovered += [(kind.value, d) for d in missing]
                reasons.append(f"no {kind.value} coverage for {len(missing)} of {len(sessions)} session(s) "
                               f"(first {missing[0]}, last {missing[-1]})")
        for e in blocking:
            reasons.append(f"open {e.event_type.value} {e.start}..{e.end} (event {e.id}): {e.reason}")

        if blocking:
            status = CoverageStatus.NOT_COVERED
        elif unknown:
            status = CoverageStatus.UNKNOWN
        else:
            status = CoverageStatus.COVERED
            reasons.append(f"all {len(sessions)} session(s) covered ({', '.join(k.value for k in kinds)}); "
                           "no open blocking event")
        return CoverageAnswer(security_id, source, start, end, as_of, kinds, status, tuple(reasons), len(sessions),
                              tuple(uncovered), blocking, informational)

    # --------------------------------------------------------------- derivation

    def derive_raw_coverage(self, security_id: str, source: str, start: date, end: date, *, known_at: date,
                            evidence: Mapping[str, Any]) -> CoverageDerivation:
        """After a verified ingest of [start, end]: turn what is actually in
        the raw price store into coverage intervals and events.

        * each maximal run of sessions that all have a bar -> a ``raw_bars`` interval
        * each maximal run of sessions without a bar -> one blocking ``missing_session`` event
        * a stored bar on a day the calendar calls closed -> blocking ``off_calendar_bar``
        * a bar with volume <= 0 -> informational ``halted_no_volume``
        * an open ``missing_session`` / ``fetch_unresolved`` / ``quarantined_rename``
          event of this series whose every session now has a bar is closed

        The caller states (in ``evidence``) which ingest verified the range;
        this function only ever vouches for sessions whose bar it has read."""
        self._writable()
        self._require_security(security_id)
        out = CoverageDerivation()
        bars = RawPriceStore(self.session).get_bars(security_id, source, start=start, end=end)
        by_date = {b.bar_date: b for b in bars}
        sessions = self.calendar.sessions(start, end)
        present, absent = _runs(sessions, by_date)
        for a, b, n in present:
            rec, _ = self.record_coverage(security_id, source, CoverageKind.RAW_BARS, a, b, known_at=known_at,
                                          evidence={**evidence, "bars": n, "derived_from": "raw price store"})
            out.intervals.append(rec)
        for a, b, n in absent:
            ev, created = self.open_event(
                security_id, source, QualityEventType.MISSING_SESSION, a, b, known_at=known_at,
                reason=f"{n} trading session(s) without a raw bar after an ingest of {start}..{end}",
                evidence={**evidence, "sessions_missing": n})
            if created:
                out.events_opened.append(ev)
        session_set = set(sessions)
        for d in sorted(set(by_date) - session_set):
            ev, created = self.open_event(
                security_id, source, QualityEventType.OFF_CALENDAR_BAR, d, d, known_at=known_at,
                reason=f"a raw bar is stored for {d}, which the trading calendar says is not a session",
                evidence={**evidence, "calendar": self.calendar.provenance(d).kind.value})
            if created:
                out.events_opened.append(ev)
        for d in sorted(d for d, b in by_date.items() if b.volume <= 0 and d in session_set):
            ev, created = self.open_event(
                security_id, source, QualityEventType.HALTED_NO_VOLUME, d, d, known_at=known_at,
                reason=f"the bar of {d} has volume {by_date[d].volume:g}: a mark, not a tradable print",
                evidence={**evidence, "close": by_date[d].close})
            if created:
                out.events_opened.append(ev)
        healable = (QualityEventType.MISSING_SESSION, QualityEventType.FETCH_UNRESOLVED,
                    QualityEventType.QUARANTINED_RENAME)
        for e in self.events(security_id, source=source, start=start, end=end, open_only=True):
            if e.source != source or e.event_type not in healable or e.known_at > known_at:
                continue
            wanted = self.calendar.sessions(e.start, e.end)
            if wanted and all(d in by_date for d in wanted):
                self.resolve(e.id, resolved_on=known_at, actor="derive_raw_coverage",
                             reason=f"all {len(wanted)} session(s) of the event now have a stored raw bar",
                             evidence=dict(evidence))
                out.events_closed.append(e.id)
        return out

    def record_ingest_outcome(self, outcome: Any, start: date, end: date, *,
                              observed_on: date) -> Optional[CoverageDerivation]:
        """One ``SymbolIngestOutcome`` of ``data.ingestion.alpaca_raw`` -> coverage and events.

        stored                  coverage derived from the store; restated bars noted
        blocked_pending_rename  blocking ``quarantined_rename`` over the requested range
        fingerprint_mismatch    blocking ``fingerprint_mismatch`` over the requested range
        any fetch status        blocking ``fetch_unresolved`` over the requested range
        unresolved_security     nothing (there is no security to attach it to): None
        """
        security_id, source, state = outcome.security_id, outcome.source_id, outcome.state
        if not security_id:
            return None
        evidence = {"ingest_state": state, "symbol": outcome.symbol, "requested": [start.isoformat(), end.isoformat()],
                    "asof": getattr(outcome, "asof", ""), "detail": (outcome.detail or "")[:500]}
        if state == "stored":
            evidence.update(inserted=outcome.inserted, unchanged=outcome.unchanged, restated=outcome.restated,
                            first_bar=outcome.first_bar, last_bar=outcome.last_bar)
            out = self.derive_raw_coverage(security_id, source, start, end, known_at=observed_on, evidence=evidence)
            if outcome.restated:
                ev, created = self.open_event(
                    security_id, source, QualityEventType.RESTATED_BAR, start, end, known_at=observed_on,
                    reason=f"{outcome.restated} bar(s) were restated by the vendor in this delivery; the "
                           "earlier versions remain stored", evidence=evidence)
                if created:
                    out.events_opened.append(ev)
            return out
        kind = {"blocked_pending_rename": QualityEventType.QUARANTINED_RENAME,
                "fingerprint_mismatch": QualityEventType.FINGERPRINT_MISMATCH}.get(
                    state, QualityEventType.FETCH_UNRESOLVED)
        ev, created = self.open_event(security_id, source, kind, start, end, known_at=observed_on,
                                      reason=f"ingest of {start}..{end} ended as {state}: "
                                             f"{(outcome.detail or 'no detail')[:300]}", evidence=evidence)
        return CoverageDerivation(events_opened=[ev] if created else [])


__all__ = ["ANY_SOURCE", "CoverageAnswer", "CoverageDerivation", "CoverageKind", "CoverageRecord",
           "CoverageStatus", "INFORMATIONAL_TYPES", "QualityEvent", "QualityEventType", "QualityStore",
           "Resolution"]
