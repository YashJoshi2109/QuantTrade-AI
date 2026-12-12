"""A snapshot pins what a computation read: later appends, restatements, revisions,
cancellations, new evidence and resolved events do not change what it returns."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime

import pytest
from sqlalchemy import text

import pit_service_fixture as fx
from app.models.pit_data import SnapshotRecord
from app.models.security_master import ImmutableRecordError
from data.security_master.action_reconcile import ActionReconciler
from data.security_master.corporate_actions import ActionType, CorporateActionRecord, CorporateActionStore
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.quality import CoverageKind, QualityEventType, QualityStore
from data.security_master.raw_prices import RawBar, RawPriceStore
from data.security_master.registry import SecurityRegistry
from data.security_master.snapshot import (PINNED_MODELS, PinnedData, SnapshotIntegrityError, SnapshotManifest,
                                           SnapshotStore, UniverseDefinition)
from data.security_master.status import HistoryStatus, StatusEvidence, StatusStore, TerminalReturnBasis
from data.security_master.trading_calendar import TradingCalendar

KNOWLEDGE = date(2024, 7, 2)
BOTH = (CoverageKind.RAW_BARS, CoverageKind.ACTION_RECONCILIATION)


@pytest.fixture
def world(pit_session):
    w = fx.build_world(pit_session)
    SecurityRegistry(pit_session).add_mapping(w.security_id, IdentifierMapping(
        subject_key="fixture", id_type=IdentifierType.TICKER, value=fx.SYMBOL, known_at=date(2024, 1, 2),
        source="fixture", validation_status=ValidationStatus.VALIDATED, valid_from=fx.FIRST_DAY))
    StatusStore(pit_session).record(w.security_id, StatusEvidence(HistoryStatus.ACTIVE, "fixture", fx.LAST_DAY))
    pit_session.commit()
    return w


def universe(world) -> UniverseDefinition:
    return UniverseDefinition("fixture-universe", (world.security_id,), "the one fixture security")


def view_of(pinned: PinnedData, sid: str) -> dict:
    """Everything a computation could read through the snapshot, as plain values."""
    q = pinned.quality.query(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, as_of=pinned.knowledge_date, kinds=BOTH)
    return {
        "bars": [(b.bar_date, b.open, b.high, b.low, b.close, b.volume) for b in pinned.raw_bars(sid)],
        "known": [(a.action_key, a.version, a.action_type, a.effective_date, a.known_at, a.ratio, a.cash_amount)
                  for a in pinned.actions_known_as_of(sid, pinned.knowledge_date)],
        "known_early": [a.action_key for a in pinned.actions_known_as_of(sid, date(2024, 5, 17))],
        "effective": [(a.action_key, a.version, verified)
                      for a, verified in pinned.effective_actions(sid, fx.FIRST_DAY, fx.LAST_DAY)],
        "status": pinned.status_as_of(sid).status,
        "mappings": pinned.mappings(sid),
        "coverage": (q.status, q.reasons, q.uncovered_sessions, tuple(e.id for e in q.blocking_events)),
        "events": [(e.id, e.is_open) for e in pinned.quality.events(sid, as_of=pinned.knowledge_date)],
    }


def test_a_manifest_is_compact_deterministic_and_identified_by_its_content(pit_session, world):
    store = SnapshotStore(pit_session)
    manifest = store.create(knowledge_date=KNOWLEDGE, price_source=fx.SOURCE, universe=universe(world))
    body = manifest.to_dict()
    assert set(body) == {"schema", "knowledge_date", "price_source", "universe", "calendar", "stores"}
    assert set(body["stores"]) == {m.__tablename__ for m in PINNED_MODELS} and len(body["stores"]) == 9
    assert all(set(v) == {"max_id", "rows", "sha256"} for v in body["stores"].values())
    assert body["stores"]["security_raw_price_bars"]["rows"] == 124
    assert body["calendar"]["version"] == TradingCalendar().version(date(2016, 1, 4), KNOWLEDGE)
    assert len(manifest.to_json()) < 2500                           # a description, not a copy of 124 bars
    assert len(manifest.snapshot_id) == 64

    # Same state, same parameters: the same snapshot, stored once.
    again = store.create(knowledge_date=KNOWLEDGE, price_source=fx.SOURCE, universe=universe(world))
    assert again == manifest and pit_session.query(SnapshotRecord).count() == 1
    assert store.load(manifest.snapshot_id) == manifest
    assert SnapshotManifest.from_json(manifest.to_json()).snapshot_id == manifest.snapshot_id
    # Any pinned parameter is part of the identity.
    other = store.create(knowledge_date=date(2024, 7, 3), price_source=fx.SOURCE, universe=universe(world))
    assert other.snapshot_id != manifest.snapshot_id
    with pytest.raises(KeyError):
        store.load("0" * 64)
    with pytest.raises(KeyError):
        store.create(knowledge_date=KNOWLEDGE, price_source=fx.SOURCE,
                     universe=UniverseDefinition("bad", ("QS999999999",)))
    # The stored manifest is itself append-only.
    row = pit_session.get(SnapshotRecord, manifest.snapshot_id)
    row.manifest = "{}"
    with pytest.raises(ImmutableRecordError):
        pit_session.flush()
    pit_session.rollback()


def test_later_appends_revisions_and_cancellations_do_not_change_a_pinned_snapshot(pit_session, world):
    sid = world.security_id
    manifest = SnapshotStore(pit_session).create(knowledge_date=KNOWLEDGE, price_source=fx.SOURCE,
                                                 universe=universe(world))
    before = view_of(PinnedData(pit_session, manifest), sid)
    assert len(before["bars"]) == 124 and before["known_early"] == ["alpaca:fixture-split"]
    assert before["effective"] == [("alpaca:fixture-split", 1, True), ("alpaca:fixture-dividend", 1, True)]
    assert before["coverage"][0].value == "covered" and before["status"] is HistoryStatus.ACTIVE

    # -- everything that can happen to the stores afterwards -------------------------------
    bars, actions, quality = RawPriceStore(pit_session), CorporateActionStore(pit_session), QualityStore(pit_session)
    old = bars.get_bars(sid, fx.SOURCE, start=date(2024, 5, 15), end=date(2024, 5, 15))[0]
    # a vendor restatement of an old bar, stamped with an EARLIER recorded_at than the snapshot's rows
    restated = bars.append_bars(sid, fx.SOURCE, [replace(old, close=old.close + 1.0, high=old.high + 1.0)],
                                price_basis="raw", recorded_at=datetime(2026, 12, 3, 15, 0))
    assert restated.restated == 1
    # a brand-new bar dated inside the snapshot's range, and newer bars after it
    bars.append_bars(sid, fx.SOURCE, [RawBar(date(2024, 6, 29), 1.0, 1.0, 1.0, 1.0, 1.0),
                                      RawBar(date(2024, 7, 1), 2.0, 2.0, 2.0, 2.0, 2.0)],
                     price_basis="raw", recorded_at=datetime(2020, 1, 1))
    # a revision of the dividend amount, a cancellation of the split, a new back-dated action
    div = actions.versions(sid, "alpaca:fixture-dividend")[-1]
    actions.record(sid, replace(div, cash_amount=0.75, version=0))
    actions.cancel(sid, "alpaca:fixture-split", known_at=fx.SPLIT_EX, source="vendor withdrew it")
    actions.record(sid, CorporateActionRecord("late-special", ActionType.CASH_DIVIDEND, date(2024, 6, 3),
                                              date(2024, 1, 5), "back-dated", cash_amount=3.0))
    # a new reconciliation run that revokes and opens exclusions; a hand-opened event; a retraction
    rec = ActionReconciler(pit_session)
    holed = replace(world.adjusted, closes={d: c for d, c in world.adjusted.closes.items() if d != fx.SPLIT_EX})
    rec.persist(rec.reconcile(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, reported=world.reported, adjusted=holed),
                known_on=date(2024, 1, 5))
    quality.open_event(sid, fx.SOURCE, QualityEventType.FINGERPRINT_MISMATCH, fx.FIRST_DAY, fx.LAST_DAY,
                       known_at=date(2024, 1, 5), reason="back-dated problem")
    cov = quality.coverage_intervals(sid, fx.SOURCE, CoverageKind.RAW_BARS)[0]
    quality.retract_coverage(cov.id, retracted_on=fx.KNOWN_ON, reason="withdrawn later")
    # new status evidence and a closed mapping, both dated before the knowledge date
    StatusStore(pit_session).record(sid, StatusEvidence(
        HistoryStatus.BANKRUPT, "back-dated filing", date(2024, 7, 1), effective_date=date(2024, 7, 1),
        terminal_basis=TerminalReturnBasis.VERIFIED_DELISTING_RETURN, terminal_return=-1.0))
    SecurityRegistry(pit_session).add_mapping(sid, IdentifierMapping(
        subject_key="fixture", id_type=IdentifierType.TICKER, value=fx.SYMBOL, known_at=date(2024, 2, 1),
        source="fixture", validation_status=ValidationStatus.REJECTED, valid_from=fx.FIRST_DAY))
    pit_session.commit()

    # -- the live stores did change ---------------------------------------------------------
    assert bars.get_bars(sid, fx.SOURCE, start=date(2024, 5, 15), end=date(2024, 5, 15))[0].close == old.close + 1.0
    assert [a.action_key for a in actions.known_as_of(sid, KNOWLEDGE)] == ["alpaca:fixture-dividend", "late-special"]
    assert StatusStore(pit_session).status_as_of(sid, KNOWLEDGE).status is HistoryStatus.BANKRUPT
    assert not quality.query(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, as_of=KNOWLEDGE, kinds=BOTH).covered

    # -- the pinned snapshot did not: it verifies, and every read is identical ---------------
    reopened = PinnedData(pit_session, SnapshotStore(pit_session).load(manifest.snapshot_id))
    assert view_of(reopened, sid) == before

    # A snapshot taken now sees the new state and has another identity.
    now = SnapshotStore(pit_session).create(knowledge_date=KNOWLEDGE, price_source=fx.SOURCE,
                                            universe=universe(world))
    assert now.snapshot_id != manifest.snapshot_id
    assert len(PinnedData(pit_session, now).raw_bars(sid)) == 126


def test_the_knowledge_date_bounds_every_read(pit_session, world):
    sid = world.security_id
    manifest = SnapshotStore(pit_session).create(knowledge_date=date(2024, 5, 17), price_source=fx.SOURCE,
                                                 universe=universe(world))
    pinned = PinnedData(pit_session, manifest)
    assert max(b.bar_date for b in pinned.raw_bars(sid)) == date(2024, 5, 17)
    assert max(b.bar_date for b in pinned.raw_bars(sid, end=date(2024, 6, 28))) == date(2024, 5, 17)
    # The dividend (ex 05-15) became known 05-20: this snapshot does not have it at all.
    assert [a.action_key for a in pinned.actions_known_as_of(sid, date(2024, 5, 17))] == ["alpaca:fixture-split"]
    assert [a.action_key for a, _ in pinned.effective_actions(sid, fx.FIRST_DAY, date(2024, 5, 17))] == [
        "alpaca:fixture-split"]
    # The verification was made on 07-01, after this knowledge date.
    assert pinned.effective_actions(sid, fx.FIRST_DAY, date(2024, 5, 17))[0][1] is False
    with pytest.raises(ValueError, match="after the snapshot's knowledge date"):
        pinned.actions_known_as_of(sid, date(2024, 5, 20))
    with pytest.raises(KeyError, match="not in the snapshot's universe"):
        pinned.raw_bars("QS000000099")
    assert pinned.status_as_of(sid).status is HistoryStatus.UNRESOLVED       # the 'active' evidence is dated 06-28
    assert [m["value"] for m in pinned.mappings(sid, as_of=date(2024, 3, 1))] == [fx.SYMBOL]


def test_tampering_outside_the_orm_is_detected(pit_session, world):
    store = SnapshotStore(pit_session)
    manifest = store.create(knowledge_date=KNOWLEDGE, price_source=fx.SOURCE, universe=universe(world))
    pit_session.commit()
    store.verify(manifest)
    pit_session.execute(text("UPDATE security_raw_price_bars SET close = close + 0.01 WHERE bar_date = '2024-03-01'"))
    with pytest.raises(SnapshotIntegrityError, match="security_raw_price_bars"):
        PinnedData(pit_session, manifest)
    with pytest.raises(SnapshotIntegrityError):
        store.verify(manifest)
    pit_session.rollback()
    store.verify(manifest)
    pit_session.execute(text("DELETE FROM security_corporate_actions WHERE action_type = 'cash_dividend'"))
    with pytest.raises(SnapshotIntegrityError, match="security_corporate_actions: 1 pinned rows \\(manifest 2\\)"):
        store.verify(manifest)
    pit_session.rollback()

    # A calendar that changed inside the snapshot's range is a different world.
    class NewClosure(TradingCalendar):
        def is_session(self, d):
            return d != date(2024, 6, 12) and super().is_session(d)

    with pytest.raises(SnapshotIntegrityError, match="trading calendar"):
        PinnedData(pit_session, manifest, calendar=NewClosure())
    # A manifest whose stored text does not hash to its id is refused on load.
    forged = json.loads(manifest.to_json())
    forged["knowledge_date"] = "2030-01-01"
    pit_session.execute(text("UPDATE pit_snapshots SET manifest = :m"), {"m": json.dumps(forged)})
    pit_session.expire_all()
    with pytest.raises(SnapshotIntegrityError, match="hashes to"):
        store.load(manifest.snapshot_id)
