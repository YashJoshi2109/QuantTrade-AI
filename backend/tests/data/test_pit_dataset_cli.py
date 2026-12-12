"""``python -m ml.pit_dataset build`` over the invented securities of the ML dataset fixture.

Found in the dress rehearsal (2026-12-11): there was no entry point from a backfilled research
database to a stored manifest (zone 07 needs ``--manifest-hash``), and a snapshot pinned at the
last bar date does not know the coverage recorded the day after, so every row was excluded.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

import ml_dataset_fixture as fx
from app.models.pit_data import CoverageInterval
from data.security_master.trading_calendar import TradingCalendar
from ml.pit_dataset.__main__ import build
from ml.pit_dataset.manifest import DatasetManifestStore


@pytest.fixture
def env():
    session, engine = fx.make_session()
    fx.build_world(session)
    session.commit()
    yield session
    session.close()
    engine.dispose()


def test_the_default_knowledge_date_is_when_the_store_learned_the_coverage_not_the_last_bar(env, tmp_path):
    cfg = tmp_path / "pit.yaml"
    cfg.write_text("config_version: test\nuniverse:\n  version: u\n  name: n\n  eligibility:\n"
                   "    min_history_sessions: 60\nlabel:\n  version: l\n  horizon_sessions: 5\n")
    known = max(k for (k,) in env.query(CoverageInterval.known_at))
    out = build(env, knowledge_date=None, start=date(2024, 5, 13), end=date(2024, 5, 24), every=1,
                price_source=fx.SOURCE, config_path=str(cfg), universe_name="fixture", save=True,
                progress=lambda _m: None)
    assert out["knowledge_date"] == str(known) and known > fx.LAST_DAY
    assert out["rows"] > 0 and out["stored"] is True
    assert DatasetManifestStore(env).load(out["manifest_hash"]).manifest_hash == out["manifest_hash"]
    again = build(env, knowledge_date=None, start=date(2024, 5, 13), end=date(2024, 5, 24), every=1,
                  price_source=fx.SOURCE, config_path=str(cfg), universe_name="fixture", save=True,
                  progress=lambda _m: None)
    assert again["manifest_hash"] == out["manifest_hash"] and again["stored"] is False   # idempotent


def test_a_dry_run_stores_nothing_and_an_unknown_source_is_an_error(env):
    out = build(env, knowledge_date=fx.KNOWLEDGE, start=date(2024, 5, 13), end=date(2024, 5, 24), every=2,
                price_source=fx.SOURCE, config_path=None, universe_name="fixture", save=False,
                progress=lambda _m: None)
    assert out["signal_dates"] == len(TradingCalendar().sessions(date(2024, 5, 13), date(2024, 5, 24))[::2])
    assert out["stored"] is False and DatasetManifestStore(env).for_snapshot(out["snapshot_id"]) == []
    with pytest.raises(ValueError, match="no security has raw bars"):
        build(env, knowledge_date=None, start=None, end=None, every=1, price_source="nobody:raw",
              config_path=None, universe_name="x", save=False, progress=lambda _m: None)


def test_the_calendar_answers_ranges_from_its_precomputed_sessions_exactly_as_day_by_day():
    cal = TradingCalendar()

    class DayByDay(TradingCalendar):
        def is_session(self, d):
            return super().is_session(d)

    slow = DayByDay()
    start = date(2015, 12, 20)
    for span in (0, 1, 6, 40, 400, 1500):
        for shift in (0, 3, 200, 3000):
            a = start + timedelta(days=shift)
            assert cal.sessions(a, a + timedelta(days=span)) == slow.sessions(a, a + timedelta(days=span))
    assert cal.sessions(date(2024, 5, 24), date(2024, 5, 20)) == []


def test_the_pinned_caches_answer_exactly_what_the_database_answers(env):
    """Pinned rows are read once per security and filtered in memory; every answer must equal
    the query an unpinned store sends."""
    from data.security_master.quality import CoverageKind, QualityStore
    from data.security_master.snapshot import PinnedData, SnapshotStore, UniverseDefinition

    world_ids = sorted({sid for (sid,) in env.query(CoverageInterval.security_id)})
    manifest = SnapshotStore(env).create(knowledge_date=fx.KNOWLEDGE, price_source=fx.SOURCE,
                                         universe=UniverseDefinition("all", tuple(world_ids)))
    pinned = PinnedData(env, manifest)
    live = QualityStore(env)
    days = [None, fx.FIRST_DAY, date(2024, 5, 20), fx.KNOWN_ON, fx.KNOWLEDGE]
    for sid in world_ids:
        for as_of in days:
            for open_only in (False, True):
                assert pinned.quality.events(sid, source=fx.SOURCE, as_of=as_of, open_only=open_only) == \
                    live.events(sid, source=fx.SOURCE, as_of=as_of, open_only=open_only)
                assert pinned.quality.events(sid, start=date(2024, 5, 1), end=date(2024, 5, 31), as_of=as_of,
                                             open_only=open_only) == \
                    live.events(sid, start=date(2024, 5, 1), end=date(2024, 5, 31), as_of=as_of, open_only=open_only)
            for kind in CoverageKind:
                assert pinned.quality.coverage_intervals(sid, fx.SOURCE, kind, as_of=as_of) == \
                    live.coverage_intervals(sid, fx.SOURCE, kind, as_of=as_of)
        full = pinned.raw_bars(sid)
        assert full
        assert pinned.raw_bars(sid, start=date(2024, 5, 13), end=date(2024, 5, 24)) == \
            [b for b in full if date(2024, 5, 13) <= b.bar_date <= date(2024, 5, 24)]
        assert pinned.raw_bars(sid, end=date(2030, 1, 1)) == full


def test_snapshot_marks_read_in_pages_hash_exactly_like_one_ordered_scan(env, monkeypatch):
    """The marks are read in keyset pages (no server-side cursor, so no open transaction is
    needed); any page size gives the same counts and hashes."""
    from data.security_master import snapshot as snap

    world_ids = tuple(sorted({sid for (sid,) in env.query(CoverageInterval.security_id)}))
    universe = snap.UniverseDefinition("all", world_ids)
    whole = snap.SnapshotStore(env).create(knowledge_date=fx.KNOWLEDGE, price_source=fx.SOURCE, universe=universe)
    assert max(m.rows for m in whole.stores) > 7            # several pages below
    monkeypatch.setattr(snap, "MARK_PAGE_ROWS", 7)
    paged = snap.SnapshotStore(env).create(knowledge_date=fx.KNOWLEDGE, price_source=fx.SOURCE, universe=universe)
    assert paged.stores == whole.stores and paged.snapshot_id == whole.snapshot_id
    env.rollback()


def test_reads_outside_transactions_refuses_pending_writes_and_ends_its_transaction(env):
    from app.models.security_master import Security
    from data.research_db.session import reads_outside_transactions

    env.add(Security(security_id="QS999999999", origin_source="test"))
    with pytest.raises(RuntimeError, match="pending writes"):
        with reads_outside_transactions(env):
            pass
    env.rollback()
    with reads_outside_transactions(env) as s:
        assert s.query(CoverageInterval).count() > 0
    assert not env.in_transaction()
