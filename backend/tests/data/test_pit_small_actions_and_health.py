"""Small corporate actions the prices cannot confirm, end to end; the data-health
adapter for the monitoring job; and coverage recorded by the ingest itself."""
from __future__ import annotations

import inspect
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

import pit_service_fixture as fx
from alpaca_fake import make_http, now_fn
from app.models.pit_data import CoverageInterval, DataQualityEvent
from data.ingestion.alpaca_raw import AlpacaRawIngestion, RawIngestTarget
from data.providers.ohlcv.alpaca import AlpacaRawProvider
from data.security_master.action_reconcile import ActionReconciler
from data.security_master.corporate_actions import ActionType
from data.security_master.data_health import INPUT_ACTIONS, INPUT_RAW_BARS, PitDataHealth
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.market_data import (PointInTimeMarketData, RealizedReturn, RealizedReturnRefused)
from data.security_master.pit_policy import DEFAULT_POLICY, POLICY_VERSION, PitPolicy
from data.security_master.quality import CoverageKind, CoverageStatus, QualityEventType, QualityStore
from data.security_master.raw_prices import RawPriceStore
from data.security_master.registry import SecurityRegistry
from data.security_master.snapshot import PinnedData, SnapshotStore, UniverseDefinition
from data.security_master.trading_calendar import TradingCalendar
from ml.monitoring import job as monitoring_job
from ml.monitoring.interfaces import DataHealthSource, InMemoryDataHealth

CAL = TradingCalendar()
KNOWLEDGE = date(2024, 7, 2)
SIGNAL, HOLD_END = date(2024, 5, 10), date(2024, 5, 24)
EX = fx.DIVIDEND_EX


def snapshot(session, world, knowledge: date = KNOWLEDGE):
    return SnapshotStore(session).create(
        knowledge_date=knowledge, price_source=fx.SOURCE,
        universe=UniverseDefinition("fixture", (world.security_id,), "the fixture security"))


def closes(session, world) -> dict:
    return {b.bar_date: b.close for b in RawPriceStore(session).get_bars(world.security_id, fx.SOURCE)}


# ---------------------------------------------------------------------------
# The realized view over a small unconfirmable dividend
# ---------------------------------------------------------------------------

def test_the_nvda_shaped_label_is_produced_and_flagged_with_its_error_bound(pit_session):
    world = fx.build_world(pit_session, fake=fx.small_dividend_world())
    sid, c = world.security_id, closes(pit_session, world)
    md = PointInTimeMarketData(pit_session, snapshot(pit_session, world))
    (fact,) = world.result.unconfirmed

    label = md.realized(sid, SIGNAL, HOLD_END)
    assert type(label) is RealizedReturn and label.rests_on_unconfirmed_actions is True
    assert [(a.action_key, a.cash_amount) for a in label.unconfirmed_actions] == [
        ("alpaca:fixture-dividend", fx.SMALL_DIVIDEND)]
    assert label.unconfirmed_error_bound == pytest.approx(fact.return_error_bound)
    assert 0 < label.unconfirmed_error_bound < DEFAULT_POLICY.max_unconfirmed_error_bound_per_period
    assert label.policy_version == POLICY_VERSION
    # The reported dividend is applied, and what it adds is inside the stated bound.
    price_only = c[HOLD_END] / c[SIGNAL] - 1.0
    assert label.value == pytest.approx((c[HOLD_END] / c[SIGNAL]) * (c[EX] + fx.SMALL_DIVIDEND) / c[EX] - 1.0)
    assert 0 < label.value - price_only <= label.unconfirmed_error_bound
    assert [a.action_key for a in label.actions_applied] == ["alpaca:fixture-dividend"]

    # A period without it carries no flag; one across the verified split is unflagged too.
    clean = md.realized(sid, date(2024, 6, 3), date(2024, 6, 20))
    assert (clean.rests_on_unconfirmed_actions, clean.unconfirmed_actions, clean.unconfirmed_error_bound) == (
        False, (), 0.0)
    across_split = md.realized(sid, date(2024, 4, 12), date(2024, 4, 16))
    assert across_split.rests_on_unconfirmed_actions is False and abs(across_split.value) < 0.01
    # The whole range holds one small dividend and one verified split.
    whole = md.realized(sid, fx.FIRST_DAY, fx.LAST_DAY)
    assert [a.action_type for a in whole.actions_applied] == [ActionType.SPLIT, ActionType.CASH_DIVIDEND]
    assert [a.action_type for a in whole.unconfirmed_actions] == [ActionType.CASH_DIVIDEND]

    # The predictive view treats it like any other action: by its known-at date.
    assert [a.action_type for a in md.predictive(sid, fx.DIVIDEND_KNOWN - timedelta(days=1)).actions] == [
        ActionType.SPLIT]
    assert [a.action_type for a in md.predictive(sid, fx.DIVIDEND_KNOWN).actions] == [
        ActionType.SPLIT, ActionType.CASH_DIVIDEND]
    # The informational event is there to read and does not make the period "not covered".
    answer = md.quality(sid, SIGNAL, HOLD_END, kinds=(CoverageKind.RAW_BARS, CoverageKind.ACTION_RECONCILIATION))
    assert answer.status is CoverageStatus.COVERED
    assert [e.event_type for e in answer.informational_events] == [QualityEventType.UNCONFIRMED_SMALL_ACTION]


def test_a_period_whose_summed_bound_exceeds_the_limit_is_refused_with_its_own_code(pit_session):
    world = fx.build_world(pit_session, fake=fx.small_dividend_world())
    sid = world.security_id
    manifest = snapshot(pit_session, world)
    bound = world.result.unconfirmed[0].return_error_bound
    tight = PitPolicy(version="test:tight", max_unconfirmed_error_bound_per_period=bound * 0.5)
    md = PointInTimeMarketData(pit_session, manifest, policy=tight)
    with pytest.raises(RealizedReturnRefused) as err:
        md.realized(sid, SIGNAL, HOLD_END)
    assert err.value.codes == ("unconfirmed_action_bound_exceeded",)
    assert "above the limit" in str(err.value) and "test:tight" in str(err.value)
    assert md.realized(sid, date(2024, 6, 3), date(2024, 6, 20)).value > 0          # no small action: unaffected
    # Exactly at the limit is still a label, and it names the policy that allowed it.
    at_limit = PointInTimeMarketData(pit_session, manifest, policy=replace(
        tight, max_unconfirmed_error_bound_per_period=bound)).realized(sid, SIGNAL, HOLD_END)
    assert at_limit.policy_version == "test:tight" and at_limit.unconfirmed_error_bound == pytest.approx(bound)


def test_a_small_dividend_the_prices_contradict_still_refuses_the_label(pit_session):
    """The vendor reports 0.0001; its own adjusted prices contain 0.50."""
    world = fx.build_world(pit_session, fake=fx.fake_world(dividend_rate=fx.SMALL_DIVIDEND))
    assert world.result.unconfirmed == [] and [u.kind.value for u in world.result.unresolved] == ["amount_mismatch"]
    assert world.persisted.events_opened and world.persisted.unconfirmed == 0
    md = PointInTimeMarketData(pit_session, snapshot(pit_session, world))
    with pytest.raises(RealizedReturnRefused) as err:
        md.realized(world.security_id, SIGNAL, HOLD_END)
    assert err.value.codes == ("open_quality_exclusion",)


def test_a_snapshot_pins_the_unconfirmable_status(pit_session):
    world = fx.build_world(pit_session, fake=fx.small_dividend_world())
    sid = world.security_id
    manifest = snapshot(pit_session, world)
    pinned = PinnedData(pit_session, manifest)
    before = pinned.effective_actions_with_status(sid, fx.FIRST_DAY, fx.LAST_DAY)
    assert [(a.record.action_key, a.status) for a in before] == [
        ("alpaca:fixture-split", "verified"), ("alpaca:fixture-dividend", "reported_unconfirmable")]
    assert before[1].return_error_bound == pytest.approx(world.result.unconfirmed[0].return_error_bound)
    assert (before[0].return_error_bound, before[1].policy_version) == (None, POLICY_VERSION)
    # The older accessor never calls it verified.
    assert pinned.effective_actions(sid, fx.FIRST_DAY, fx.LAST_DAY) == [
        (before[0].record, True), (before[1].record, False)]
    label = PointInTimeMarketData(pit_session, manifest).realized(sid, SIGNAL, HOLD_END)

    # Afterwards the status is revoked (the evidence for that interval is gone) and an exclusion opens.
    rec = ActionReconciler(pit_session)
    holed = replace(world.adjusted, closes={d: c for d, c in world.adjusted.closes.items() if d != EX})
    later = rec.persist(rec.reconcile(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, reported=world.reported,
                                      adjusted=holed), known_on=fx.KNOWN_ON)
    assert later.revoked == 1 and later.events_opened
    pit_session.commit()

    reopened = PinnedData(pit_session, SnapshotStore(pit_session).load(manifest.snapshot_id))
    assert reopened.effective_actions_with_status(sid, fx.FIRST_DAY, fx.LAST_DAY) == before
    assert PointInTimeMarketData(pit_session, manifest).realized(sid, SIGNAL, HOLD_END) == label
    # A snapshot taken now sees the revocation and the exclusion.
    now = PointInTimeMarketData(pit_session, snapshot(pit_session, world))
    assert [a.status for a in now.pinned.effective_actions_with_status(sid, fx.FIRST_DAY, fx.LAST_DAY)] == [
        "verified", "revoked"]
    with pytest.raises(RealizedReturnRefused) as err:
        now.realized(sid, SIGNAL, HOLD_END)
    assert set(err.value.codes) == {"open_quality_exclusion", "unverified_action"}


# ---------------------------------------------------------------------------
# Data health for the monitoring job
# ---------------------------------------------------------------------------

PROTOCOL_METHODS = ("newest_input_at", "expected_universe", "covered", "open_quality_events", "quarantined_items")


def test_the_adapter_has_exactly_the_protocols_methods_with_the_protocols_signatures():
    declared = [n for n, v in vars(DataHealthSource).items() if inspect.isfunction(v) and not n.startswith("_")]
    assert sorted(declared) == sorted(PROTOCOL_METHODS)
    for name in PROTOCOL_METHODS:
        ours, theirs = inspect.signature(getattr(PitDataHealth, name)), inspect.signature(getattr(DataHealthSource, name))
        assert list(ours.parameters) == list(theirs.parameters) == ["self"], name
        assert inspect.signature(getattr(InMemoryDataHealth, name)).parameters.keys() == ours.parameters.keys()


def test_the_monitoring_jobs_own_checks_run_on_the_adapter(pit_session):
    world = fx.build_world(pit_session, fake=fx.small_dividend_world())
    sid = world.security_id
    other = SecurityRegistry(pit_session).create_security("test:no-data")
    health: DataHealthSource = PitDataHealth(pit_session, [sid, other], fx.SOURCE, as_of=KNOWLEDGE)

    newest = health.newest_input_at()
    assert set(newest) == {INPUT_RAW_BARS, INPUT_ACTIONS}
    assert newest[INPUT_RAW_BARS] == datetime(2024, 6, 28, 20, 0, tzinfo=timezone.utc)       # 16:00 Eastern
    assert newest[INPUT_ACTIONS].tzinfo is timezone.utc
    assert health.expected_universe() == sorted([sid, other])
    # Covered: the latest session on or before the as-of date. 2024-07-02 has no bar: nobody is covered.
    assert health.covered() == []
    at_last_bar = PitDataHealth(pit_session, [sid, other], fx.SOURCE, as_of=fx.KNOWN_ON)
    assert at_last_bar.covered() == []                           # 07-01 is a session without a bar
    on_data = PitDataHealth(pit_session, [sid, other], fx.SOURCE, as_of=date(2024, 6, 30))
    assert on_data.covered() == []                               # the coverage only became known on 07-01
    # The small dividend is informational: it is not counted as an open quality event.
    assert (health.open_quality_events(), health.open_informational_events(), health.quarantined_items()) == (0, 1, 0)

    thresholds = {"warn_age_days": 3, "breach_age_days": 7, "warn_below": 0.98, "breach_below": 0.9,
                  "warn_open_events": 1, "breach_open_events": 10, "warn_quarantined": 1, "breach_quarantined": 5}
    now = datetime(2024, 7, 2, 12, 0, tzinfo=timezone.utc)
    fresh = monitoring_job.check_freshness(health, thresholds, now)
    assert fresh["inputs"][INPUT_RAW_BARS]["age_days"] == pytest.approx(3.667, abs=0.001)
    coverage = monitoring_job.check_coverage(health, thresholds)
    assert (coverage["expected"], coverage["covered"], coverage["status"]) == (2, 0, monitoring_job.BREACH)
    quality = monitoring_job.check_data_quality(health, thresholds)
    assert (quality["status"], quality["open_quality_events"], quality["quarantined_items"]) == (
        monitoring_job.OK, 0, 0)

    # A blocking event is counted, and makes the security uncovered.
    QualityStore(pit_session).open_event(sid, fx.SOURCE, QualityEventType.FINGERPRINT_MISMATCH, fx.FIRST_DAY,
                                         fx.LAST_DAY, known_at=fx.KNOWN_ON, reason="series changed")
    assert health.open_quality_events() == 1
    assert monitoring_job.check_data_quality(health, thresholds)["status"] == monitoring_job.WARN


def test_covered_follows_the_coverage_query_and_the_snapshot_pin(pit_session):
    world = fx.build_world(pit_session, end=date(2024, 6, 28), known_on=date(2024, 6, 29))
    sid = world.security_id
    health = PitDataHealth(pit_session, [sid], fx.SOURCE, as_of=date(2024, 6, 30), lookback_sessions=5)
    assert health.covered() == [sid]                             # the five sessions to 06-28 are covered
    manifest = snapshot(pit_session, world, knowledge=date(2024, 6, 30))
    pinned = PitDataHealth.from_snapshot(PinnedData(pit_session, manifest), lookback_sessions=5)
    assert (pinned.covered(), pinned.open_quality_events()) == ([sid], 0)

    QualityStore(pit_session).open_event(sid, fx.SOURCE, QualityEventType.MISSING_SESSION, date(2024, 6, 27),
                                         date(2024, 6, 27), known_at=date(2024, 6, 29), reason="found later")
    assert (health.covered(), health.open_quality_events()) == ([], 1)
    assert (pinned.covered(), pinned.open_quality_events()) == ([sid], 0)            # the snapshot did not move
    # An empty universe and a session without the rename tables.
    empty = PitDataHealth(pit_session, [], fx.SOURCE, as_of=date(2024, 6, 30))
    assert (empty.newest_input_at(), empty.covered(), empty.open_quality_events(), empty.quarantined_items()) == (
        {INPUT_RAW_BARS: None, INPUT_ACTIONS: None}, [], 0, 0)


def test_quarantine_is_not_exposed_without_the_rename_tables_and_no_ml_import_is_needed():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base
    from app.models.pit_data import PIT_DATA_TABLES
    from app.models.security_master import SECURITY_MASTER_TABLES

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in SECURITY_MASTER_TABLES + PIT_DATA_TABLES])
    session = sessionmaker(bind=engine)()
    sid = SecurityRegistry(session).create_security("test")
    assert PitDataHealth(session, [sid], fx.SOURCE, as_of=KNOWLEDGE).quarantined_items() is None
    session.close()
    engine.dispose()
    source = inspect.getsource(inspect.getmodule(PitDataHealth))
    assert "import ml" not in source and "from ml" not in source


# ---------------------------------------------------------------------------
# The ingest records coverage itself
# ---------------------------------------------------------------------------

def _ingest_world(session):
    fake = fx.fake_world()
    provider = AlpacaRawProvider(make_http(fake), feed="sip", now=now_fn)
    reg = SecurityRegistry(session)
    sid = reg.create_security("test:ingest")
    reg.add_mapping(sid, IdentifierMapping(
        subject_key="fixture", id_type=IdentifierType.TICKER, value=fx.SYMBOL, known_at=date(2024, 1, 2),
        source="fixture", validation_status=ValidationStatus.VALIDATED, valid_from=fx.FIRST_DAY))
    return fake, provider, sid


def test_a_stored_ingest_records_its_coverage_and_a_failed_one_a_blocking_event(pit_session):
    fake, provider, sid = _ingest_world(pit_session)
    ingest = AlpacaRawIngestion(pit_session, provider)
    start, end = date(2024, 3, 1), date(2024, 3, 28)

    fake.empty_symbols.add(fx.SYMBOL)
    (failed,) = ingest.run([RawIngestTarget(fx.SYMBOL)], start.isoformat(), end.isoformat()).outcomes
    assert (failed.state, failed.coverage_recorded) == ("empty_200", True)
    q = QualityStore(pit_session)
    observed = date(2026, 12, 3)                                   # the fake clock's Eastern date
    (event,) = q.events(sid, open_only=True)
    assert (event.event_type, event.blocking, event.start, event.end, event.known_at) == (
        QualityEventType.FETCH_UNRESOLVED, True, start, end, observed)
    assert pit_session.query(CoverageInterval).count() == 0
    assert q.query(sid, fx.SOURCE, start, end, as_of=observed).status is CoverageStatus.NOT_COVERED

    fake.empty_symbols.clear()
    (stored,) = ingest.run([RawIngestTarget(fx.SYMBOL)], start.isoformat(), end.isoformat()).outcomes
    assert (stored.state, stored.coverage_recorded, stored.inserted) == ("stored", True, len(CAL.sessions(start, end)))
    (interval,) = q.coverage_intervals(sid, fx.SOURCE, CoverageKind.RAW_BARS)
    assert (interval.start, interval.end, interval.known_at) == (start, end, observed)
    assert interval.evidence["ingest_state"] == "stored" and interval.evidence["symbol"] == fx.SYMBOL
    assert q.events(sid, open_only=True) == []                     # the fetch event was closed by a new row
    assert q.query(sid, fx.SOURCE, start, end, as_of=observed).covered
    # A ticker the registry cannot resolve has no security to record against.
    (unknown,) = ingest.run([RawIngestTarget("NOPE")], start.isoformat(), end.isoformat()).outcomes
    assert (unknown.state, unknown.coverage_recorded) == ("unresolved_security", False)


def test_the_ingest_is_unchanged_when_the_point_in_time_tables_do_not_exist(sm_session):
    fake, provider, sid = _ingest_world(sm_session)
    ingest = AlpacaRawIngestion(sm_session, provider)
    (stored,) = ingest.run([RawIngestTarget(fx.SYMBOL)], "2024-03-01", "2024-03-28").outcomes
    assert (stored.state, stored.coverage_recorded, stored.inserted) == ("stored", False, 20)
    fake.empty_symbols.add(fx.SYMBOL)
    (failed,) = ingest.run([RawIngestTarget(fx.SYMBOL)], "2024-04-01", "2024-04-05").outcomes
    assert (failed.state, failed.coverage_recorded, failed.retryable) == ("empty_200", False, True)
    from sqlalchemy import inspect as sa_inspect

    names = set(sa_inspect(sm_session.connection()).get_table_names())
    assert DataQualityEvent.__tablename__ not in names and not any(n.startswith("pit_") for n in names)
