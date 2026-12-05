"""Coverage intervals and data-quality events: append-only, with evidence, and a
coverage question that answers with reasons. Unknown is never 'covered'."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.models.pit_data import (PIT_DATA_TABLES, CoverageInterval, CoverageRetraction, DataQualityEvent,
                                 DataQualityResolution)
from app.models.security_master import ImmutableRecordError
from data.security_master.quality import (ANY_SOURCE, CoverageKind, CoverageStatus, QualityEventType,
                                          QualityStore, Resolution)
from data.security_master.raw_prices import RawBar, RawPriceStore
from data.security_master.registry import SecurityRegistry
from data.security_master.trading_calendar import TradingCalendar

SRC = "alpaca:sip:raw"
CAL = TradingCalendar()
START, END = date(2024, 3, 18), date(2024, 4, 5)        # holds Good Friday 2024-03-29
INGESTED = date(2024, 4, 8)
EVIDENCE = {"ingest": "test", "state": "stored"}


def bar(d: date, close: float = 50.0, volume: float = 1000.0) -> RawBar:
    return RawBar(d, close, close + 1, close - 1, close, volume)


@pytest.fixture
def sid(pit_session):
    return SecurityRegistry(pit_session).create_security("test")


def store_bars(session, sid, days, **kw):
    RawPriceStore(session).append_bars(sid, SRC, [bar(d, **kw) for d in days], price_basis="raw",
                                       recorded_at=datetime(2024, 4, 8, 12))


# ---------------------------------------------------------------------------
# Coverage derived from what is stored
# ---------------------------------------------------------------------------

def test_complete_ingest_gives_one_interval_and_a_covered_answer(pit_session, sid):
    sessions = CAL.sessions(START, END)
    store_bars(pit_session, sid, sessions)
    q = QualityStore(pit_session)
    out = q.derive_raw_coverage(sid, SRC, START, END, known_at=INGESTED, evidence=EVIDENCE)
    assert [(c.start, c.end, c.n_sessions, c.kind) for c in out.intervals] == [
        (START, END, len(sessions), CoverageKind.RAW_BARS)]
    assert out.events_opened == [] and date(2024, 3, 29) not in sessions       # the holiday is not a gap
    assert out.intervals[0].evidence["ingest"] == "test" and len(out.intervals[0].calendar_version) == 64

    answer = q.query(sid, SRC, START, END, as_of=INGESTED)
    assert (answer.status, answer.covered, answer.sessions_expected) == (CoverageStatus.COVERED, True, len(sessions))
    assert answer.uncovered_sessions == () and answer.blocking_events == ()
    assert "no open blocking event" in answer.reasons[-1]
    with pytest.raises(TypeError, match="not a boolean"):
        bool(answer)
    # Idempotent: deriving again adds nothing.
    again = q.derive_raw_coverage(sid, SRC, START, END, known_at=INGESTED, evidence=EVIDENCE)
    assert pit_session.query(CoverageInterval).count() == 1 and again.events_opened == []


def test_unknown_is_not_covered(pit_session, sid):
    store_bars(pit_session, sid, CAL.sessions(START, END))
    q = QualityStore(pit_session)
    q.derive_raw_coverage(sid, SRC, START, END, known_at=INGESTED, evidence=EVIDENCE)

    # A day before the first covered session: nothing vouches for it.
    wider = q.query(sid, SRC, date(2024, 3, 15), END, as_of=INGESTED)
    assert (wider.status, wider.covered) == (CoverageStatus.UNKNOWN, False)
    assert wider.uncovered_sessions == (("raw_bars", date(2024, 3, 15)),)
    assert "no raw_bars coverage for 1 of" in wider.reasons[0]
    # Before the coverage became known: unknown, although the bars are in the store.
    early = q.query(sid, SRC, START, date(2024, 4, 4), as_of=date(2024, 4, 5))
    assert early.status is CoverageStatus.UNKNOWN and len(early.uncovered_sessions) == early.sessions_expected
    # Past the as-of date: unknown.
    future = q.query(sid, SRC, START, END, as_of=date(2024, 4, 1))
    assert future.status is CoverageStatus.UNKNOWN and "after the as-of date" in future.reasons[0]
    # Another vendor series of the same security: unknown.
    assert q.query(sid, "alpaca:iex:raw", START, END, as_of=INGESTED).status is CoverageStatus.UNKNOWN
    # A kind nobody recorded: unknown.
    both = q.query(sid, SRC, START, END, as_of=INGESTED,
                   kinds=(CoverageKind.RAW_BARS, CoverageKind.ACTION_RECONCILIATION))
    assert both.status is CoverageStatus.UNKNOWN and {k for k, _ in both.uncovered_sessions} == {"action_reconciliation"}
    # A weekend holds no session: unknown, not vacuously covered.
    assert q.query(sid, SRC, date(2024, 3, 23), date(2024, 3, 24), as_of=INGESTED).status is CoverageStatus.UNKNOWN
    with pytest.raises(KeyError):
        q.query("QS999999999", SRC, START, END, as_of=INGESTED)


def test_a_gap_becomes_two_intervals_and_a_blocking_missing_session_event(pit_session, sid):
    sessions = CAL.sessions(START, END)
    gap = [date(2024, 3, 26), date(2024, 3, 27)]
    store_bars(pit_session, sid, [d for d in sessions if d not in gap])
    q = QualityStore(pit_session)
    out = q.derive_raw_coverage(sid, SRC, START, END, known_at=INGESTED, evidence=EVIDENCE)
    assert [(c.start, c.end) for c in out.intervals] == [(START, date(2024, 3, 25)), (date(2024, 3, 28), END)]
    (event,) = out.events_opened
    assert (event.event_type, event.blocking, event.start, event.end, event.known_at) == (
        QualityEventType.MISSING_SESSION, True, gap[0], gap[1], INGESTED)
    assert event.evidence["sessions_missing"] == 2 and event.is_open

    answer = q.query(sid, SRC, START, END, as_of=INGESTED)
    assert answer.status is CoverageStatus.NOT_COVERED and answer.blocking_events == (event,)
    assert answer.uncovered_sessions == (("raw_bars", gap[0]), ("raw_bars", gap[1]))
    assert any("open missing_session 2024-03-26..2024-03-27" in r for r in answer.reasons)
    # Either side of the gap is covered on its own.
    assert q.query(sid, SRC, START, date(2024, 3, 25), as_of=INGESTED).covered
    assert q.query(sid, SRC, date(2024, 3, 28), END, as_of=INGESTED).covered

    # The bars arrive later: the event is closed by a new row, the gap gets its own interval.
    store_bars(pit_session, sid, gap)
    later = date(2024, 4, 10)
    healed = q.derive_raw_coverage(sid, SRC, START, END, known_at=later, evidence=EVIDENCE)
    assert healed.events_closed == [event.id] and healed.events_opened == []
    assert q.query(sid, SRC, START, END, as_of=later).covered
    # History is not rewritten: as of the first ingest day the gap is still open.
    assert q.query(sid, SRC, START, END, as_of=INGESTED).status is CoverageStatus.NOT_COVERED
    (row,) = pit_session.query(DataQualityEvent).all()
    (res,) = pit_session.query(DataQualityResolution).all()
    assert (row.id, res.event_id, res.resolution, res.resolved_on, res.actor) == (
        event.id, event.id, "closed", later, "derive_raw_coverage")


def test_halted_and_off_calendar_bars(pit_session, sid):
    sessions = CAL.sessions(START, END)
    halted = date(2024, 3, 20)
    store_bars(pit_session, sid, [d for d in sessions if d != halted])
    store_bars(pit_session, sid, [halted], volume=0.0)
    store_bars(pit_session, sid, [date(2024, 3, 29)])              # a bar on Good Friday
    q = QualityStore(pit_session)
    out = q.derive_raw_coverage(sid, SRC, START, END, known_at=INGESTED, evidence=EVIDENCE)
    kinds = {e.event_type: e for e in out.events_opened}
    assert set(kinds) == {QualityEventType.HALTED_NO_VOLUME, QualityEventType.OFF_CALENDAR_BAR}
    assert (kinds[QualityEventType.HALTED_NO_VOLUME].blocking, kinds[QualityEventType.OFF_CALENDAR_BAR].blocking) == (
        False, True)
    assert kinds[QualityEventType.OFF_CALENDAR_BAR].evidence["calendar"] == "holiday"

    # The halted session is covered and reported; it does not block.
    week = q.query(sid, SRC, START, date(2024, 3, 22), as_of=INGESTED)
    assert week.covered and [e.event_type for e in week.informational_events] == [QualityEventType.HALTED_NO_VOLUME]
    # The off-calendar bar blocks any interval that contains its day.
    assert q.query(sid, SRC, date(2024, 3, 28), date(2024, 4, 1), as_of=INGESTED).status is CoverageStatus.NOT_COVERED


# ---------------------------------------------------------------------------
# Events: typed, with evidence, closed or superseded without rewriting history
# ---------------------------------------------------------------------------

def test_every_event_type_can_be_opened_and_four_are_informational(pit_session, sid):
    q = QualityStore(pit_session)
    blocking = {}
    for i, kind in enumerate(QualityEventType):
        d = date(2024, 5, 1) + timedelta(days=i)
        event, created = q.open_event(sid, SRC, kind, d, d, known_at=date(2024, 6, 1), reason=f"test {kind.value}",
                                      evidence={"n": i})
        assert created and event.evidence == {"n": i}
        blocking[kind.value] = event.blocking
    assert {k for k, v in blocking.items() if not v} == {"halted_no_volume", "restated_bar",
                                                         "unconfirmed_small_action", "trading_halt"}
    assert set(blocking) == {"missing_session", "fetch_unresolved", "quarantined_rename", "fingerprint_mismatch",
                             "unresolved_action_interval", "halted_no_volume", "restated_bar", "off_calendar_bar",
                             "unconfirmed_small_action", "trading_halt"}
    with pytest.raises(ValueError, match="needs a reason"):
        q.open_event(sid, SRC, QualityEventType.MISSING_SESSION, START, END, known_at=INGESTED, reason=" ")
    with pytest.raises(ValueError, match="not ordered"):
        q.open_event(sid, SRC, QualityEventType.MISSING_SESSION, END, START, known_at=INGESTED, reason="x")
    with pytest.raises(KeyError):
        q.open_event("QS999999999", SRC, QualityEventType.MISSING_SESSION, START, END, known_at=INGESTED, reason="x")


def test_open_is_idempotent_while_open_and_a_recurrence_after_closing_is_a_new_event(pit_session, sid):
    q = QualityStore(pit_session)
    args = (sid, SRC, QualityEventType.FINGERPRINT_MISMATCH, START, END)
    first, created = q.open_event(*args, known_at=INGESTED, reason="series no longer matches")
    same, created_again = q.open_event(*args, known_at=date(2024, 4, 9), reason="series no longer matches")
    assert (created, created_again, same.id) == (True, False, first.id)

    with pytest.raises(ValueError, match="before the event was opened"):
        q.resolve(first.id, resolved_on=date(2024, 4, 1), reason="x", actor="me")
    with pytest.raises(ValueError, match="reason and an actor"):
        q.resolve(first.id, resolved_on=date(2024, 4, 20), reason="x", actor="")
    q.resolve(first.id, resolved_on=date(2024, 4, 20), reason="vendor corrected the series", actor="reviewer:test",
              evidence={"ticket": 1})
    with pytest.raises(ValueError, match="already resolved"):
        q.resolve(first.id, resolved_on=date(2024, 4, 21), reason="again", actor="me")

    second, created = q.open_event(*args, known_at=date(2024, 5, 2), reason="mismatch again")
    assert created and second.id != first.id and second.event_key.endswith("#2")

    def open_ids(as_of):
        return [e.id for e in q.events(sid, source=SRC, as_of=as_of, open_only=True)]

    assert open_ids(date(2024, 4, 7)) == []                    # not yet known
    assert open_ids(date(2024, 4, 19)) == [first.id]           # open
    assert open_ids(date(2024, 4, 20)) == []                   # closed that day
    assert open_ids(date(2024, 5, 2)) == [second.id]
    closed = q.events(sid, as_of=date(2024, 5, 2))[0]
    assert (closed.resolution, closed.resolved_on) == (Resolution.CLOSED, date(2024, 4, 20))
    # As of a date before the resolution the same event reads as open.
    assert q.events(sid, as_of=date(2024, 4, 19))[0].resolution is None


def test_superseding_names_the_replacement(pit_session, sid):
    q = QualityStore(pit_session)
    wide, _ = q.open_event(sid, SRC, QualityEventType.FETCH_UNRESOLVED, START, END, known_at=INGESTED,
                           reason="empty_200")
    narrow, _ = q.open_event(sid, SRC, QualityEventType.MISSING_SESSION, date(2024, 3, 26), date(2024, 3, 26),
                             known_at=date(2024, 4, 9), reason="one session still missing")
    with pytest.raises(ValueError, match="needs the id"):
        q.resolve(wide.id, resolved_on=date(2024, 4, 9), reason="narrowed", actor="me", resolution="superseded")
    q.resolve(wide.id, resolved_on=date(2024, 4, 9), reason="narrowed to the one missing session", actor="me",
              resolution=Resolution.SUPERSEDED, superseded_by=narrow.id)
    old = [e for e in q.events(sid) if e.id == wide.id][0]
    assert (old.resolution, old.superseded_by) == (Resolution.SUPERSEDED, narrow.id)
    assert [e.id for e in q.events(sid, open_only=True)] == [narrow.id]


def test_events_are_scoped_to_their_vendor_series_unless_recorded_for_any(pit_session, sid):
    q = QualityStore(pit_session)
    q.open_event(sid, "alpaca:iex:raw", QualityEventType.FINGERPRINT_MISMATCH, START, END, known_at=INGESTED,
                 reason="iex series")
    assert q.events(sid, source=SRC) == []
    q.open_event(sid, ANY_SOURCE, QualityEventType.QUARANTINED_RENAME, START, END, known_at=INGESTED,
                 reason="rename not reconciled")
    assert [e.event_type for e in q.events(sid, source=SRC)] == [QualityEventType.QUARANTINED_RENAME]
    assert q.query(sid, SRC, START, END, as_of=INGESTED).status is CoverageStatus.NOT_COVERED


def test_coverage_retraction_and_a_calendar_that_changed(pit_session, sid):
    q = QualityStore(pit_session)
    with pytest.raises(ValueError, match="needs evidence"):
        q.record_coverage(sid, SRC, CoverageKind.RAW_BARS, START, END, known_at=INGESTED, evidence={})
    with pytest.raises(ValueError, match="no trading session"):
        q.record_coverage(sid, SRC, CoverageKind.RAW_BARS, date(2024, 3, 23), date(2024, 3, 24), known_at=INGESTED,
                          evidence=EVIDENCE)
    rec, created = q.record_coverage(sid, SRC, CoverageKind.RAW_BARS, START, END, known_at=INGESTED,
                                     evidence=EVIDENCE)
    assert created and q.query(sid, SRC, START, END, as_of=INGESTED).covered

    q.retract_coverage(rec.id, retracted_on=date(2024, 4, 15), reason="ingest later found to be truncated")
    assert q.query(sid, SRC, START, END, as_of=date(2024, 4, 14)).covered            # history kept
    after = q.query(sid, SRC, START, END, as_of=date(2024, 4, 15))
    assert after.status is CoverageStatus.UNKNOWN
    assert [c.retracted_on for c in q.coverage_intervals(sid, SRC, CoverageKind.RAW_BARS, include_retracted=True)] == [
        date(2024, 4, 15)]
    with pytest.raises(ValueError, match="already retracted"):
        q.retract_coverage(rec.id, retracted_on=date(2024, 4, 16), reason="again")

    # A calendar that now has one session fewer does not rely on the old count.
    class NewClosure(TradingCalendar):
        def is_session(self, d):
            return d != date(2024, 4, 3) and super().is_session(d)

    rec2, _ = q.record_coverage(sid, SRC, CoverageKind.RAW_BARS, START, END, known_at=date(2024, 4, 20),
                                evidence=EVIDENCE)
    changed = QualityStore(pit_session, calendar=NewClosure()).query(sid, SRC, START, END, as_of=date(2024, 4, 20))
    assert changed.status is CoverageStatus.UNKNOWN and "the calendar now has" in changed.reasons[0]


# ---------------------------------------------------------------------------
# Ingest outcomes
# ---------------------------------------------------------------------------

def outcome(state, sid, **kw):
    base = dict(symbol="TEST", security_id=sid, state=state, detail="detail text", source_id=SRC, asof="2024-04-05",
                inserted=0, unchanged=0, restated=0, first_bar=None, last_bar=None)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.parametrize("state, expected", [
    ("empty_200", QualityEventType.FETCH_UNRESOLVED), ("rate_limited", QualityEventType.FETCH_UNRESOLVED),
    ("error", QualityEventType.FETCH_UNRESOLVED), ("not_found", QualityEventType.FETCH_UNRESOLVED),
    ("blocked_pending_rename", QualityEventType.QUARANTINED_RENAME),
    ("fingerprint_mismatch", QualityEventType.FINGERPRINT_MISMATCH),
])
def test_an_ingest_that_stored_nothing_opens_a_blocking_event_and_no_coverage(pit_session, sid, state, expected):
    q = QualityStore(pit_session)
    out = q.record_ingest_outcome(outcome(state, sid), START, END, observed_on=INGESTED)
    (event,) = out.events_opened
    assert (event.event_type, event.blocking, event.start, event.end) == (expected, True, START, END)
    assert event.evidence["ingest_state"] == state and out.intervals == []
    assert q.query(sid, SRC, START, END, as_of=INGESTED).status is CoverageStatus.NOT_COVERED
    assert pit_session.query(CoverageInterval).count() == 0


def test_a_stored_ingest_derives_coverage_closes_the_fetch_event_and_notes_restatements(pit_session, sid):
    q = QualityStore(pit_session)
    q.record_ingest_outcome(outcome("empty_200", sid), START, END, observed_on=INGESTED)
    store_bars(pit_session, sid, CAL.sessions(START, END))
    later = date(2024, 4, 9)
    out = q.record_ingest_outcome(outcome("stored", sid, inserted=13, restated=2, first_bar="2024-03-18",
                                          last_bar="2024-04-05"), START, END, observed_on=later)
    assert len(out.intervals) == 1 and len(out.events_closed) == 1
    (restated,) = out.events_opened
    assert (restated.event_type, restated.blocking) == (QualityEventType.RESTATED_BAR, False)
    answer = q.query(sid, SRC, START, END, as_of=later)
    assert answer.covered and [e.event_type for e in answer.informational_events] == [QualityEventType.RESTATED_BAR]
    assert q.record_ingest_outcome(outcome("unresolved_security", None), START, END, observed_on=later) is None


# ---------------------------------------------------------------------------
# Append-only
# ---------------------------------------------------------------------------

def test_every_pit_table_refuses_update_and_delete(pit_session, sid):
    q = QualityStore(pit_session)
    rec, _ = q.record_coverage(sid, SRC, CoverageKind.RAW_BARS, START, END, known_at=INGESTED, evidence=EVIDENCE)
    event, _ = q.open_event(sid, SRC, QualityEventType.MISSING_SESSION, START, START, known_at=INGESTED, reason="x")
    q.resolve(event.id, resolved_on=INGESTED, reason="y", actor="me")
    q.retract_coverage(rec.id, retracted_on=INGESTED, reason="z")
    pit_session.commit()
    assert {m.__tablename__ for m in PIT_DATA_TABLES} == {
        "pit_coverage_intervals", "pit_coverage_retractions", "pit_data_quality_events",
        "pit_data_quality_resolutions", "pit_action_verifications", "pit_snapshots"}
    for model, attr, value in ((CoverageInterval, "end_date", date(2030, 1, 1)), (DataQualityEvent, "reason", "edited"),
                               (DataQualityResolution, "reason", "edited"), (CoverageRetraction, "reason", "edited")):
        row = pit_session.query(model).first()
        setattr(row, attr, value)
        with pytest.raises(ImmutableRecordError):
            pit_session.flush()
        pit_session.rollback()
        pit_session.delete(pit_session.query(model).first())
        with pytest.raises(ImmutableRecordError):
            pit_session.flush()
        pit_session.rollback()


def test_a_pinned_store_reads_only_rows_up_to_its_high_water_mark_and_cannot_write(pit_session, sid):
    q = QualityStore(pit_session)
    first, _ = q.open_event(sid, SRC, QualityEventType.MISSING_SESSION, START, START, known_at=INGESTED, reason="a")
    marks = {"pit_data_quality_events": first.id, "pit_data_quality_resolutions": 0,
             "pit_coverage_intervals": 0, "pit_coverage_retractions": 0}
    q.open_event(sid, SRC, QualityEventType.MISSING_SESSION, END, END, known_at=INGESTED, reason="b")
    q.resolve(first.id, resolved_on=INGESTED, reason="closed later", actor="me")
    pinned = QualityStore(pit_session, high_water=marks)
    assert [(e.id, e.is_open) for e in pinned.events(sid)] == [(first.id, True)]
    with pytest.raises(RuntimeError, match="read-only"):
        pinned.open_event(sid, SRC, QualityEventType.MISSING_SESSION, START, START, known_at=INGESTED, reason="c")
