"""The six backfill stages end to end on fakes: SEC 13(f) lists -> OpenFIGI -> registry ->
Alpaca raw bars -> corporate actions -> action reconciliation, in a SQLite research DB.

No network: SEC answers from ``identifier_fakes``, OpenFIGI from a fake session,
Alpaca from ``alpaca_fake``. Proven here:

* stages run in dependency order and each refuses to start without its prerequisite
* security IDs come only from the registry ingest of validated FIGI / CUSIP evidence
* bars are stored raw, under a security ID, through the bulk path, and every
  outcome is recorded in the coverage / quality tables (#240)
* a security without a defensible request symbol is parked with the reason
* a rename that is not verified blocks the unit (recorded, re-checked) and the run continues
* the reconciler (#240) runs over the stored bars; adjusted closes are evidence only
* re-running the finished plan sends no request to any vendor and writes nothing
"""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from sqlalchemy import create_engine, func

import identifier_fakes as fk
from alpaca_fake import Company, FakeAlpaca, make_http, now_fn
from app.models.pit_data import CoverageInterval, DataQualityEvent
from app.models.security_master import RawPriceBar, Security, SecurityIdentifierMapping
from data.backfill.config import BackfillConfig
from data.backfill.job import BackfillJob
from data.backfill.models import BLOCKED, DONE, PARKED, BackfillAttempt, BackfillUnit
from data.backfill.stages import (ACTIONS, OPENFIGI, RAW_BARS, RECONCILE, REGISTRY, SEC_LISTS, BackfillContext,
                                  build_stages)
from data.config import FreeDataConfig
from data.ingestion import security_lists as sl
from data.providers.identifiers import openfigi as of
from data.providers.identifiers import sec_13f_list as L
from data.providers.identifiers.sec_download import SECDownloader
from data.providers.ohlcv.alpaca import AlpacaRawProvider
from data.research_db.schema import create_research_schema
from data.research_db.session import ResearchSessionFactory
from test_openfigi_provider import FakeSession, row

pytest.importorskip("pdfplumber")

FETCHED = datetime(2020, 5, 1, 12, 0, tzinfo=timezone.utc)      # OpenFIGI asked soon after the 2020q1 list
TODAY = date(2026, 12, 3)


class World:
    def __init__(self, tmp_path, **cfg_kw):
        free = FreeDataConfig(raw_sec_13f_lists=str(tmp_path / "raw/13f"), raw_openfigi=str(tmp_path / "raw/figi"),
                              security_lists_dir=str(tmp_path / "out"))
        self.sec = fk.FakeSEC(fk.sec_routes())
        lists_provider = L.SEC13FListProvider(downloader=SECDownloader("Backfill Tests tests@quanttrade.test", free.raw_sec_13f_lists,
                                                                           fetch=self.sec))
        self.figi_session = FakeSession({fk.ALPHA: {"data": [row("BBG000000001", "ALPH")]},
                                         fk.BETA: {"data": [row("BBG000000002", "BETA", name="BETA HOLDINGS CORP")]}})
        figi = of.OpenFIGIProvider(cache_dir=free.raw_openfigi, api_key="", session=self.figi_session,
                                   now=lambda: FETCHED, sleep=lambda s: None)
        self.lists = sl.SecurityListIngestion(free, lists_provider, figi)
        self.alpaca = FakeAlpaca([Company([("ALPH", None, None)], date(2023, 6, 1), date(2026, 12, 2)),
                                  Company([("BETA", None, None)], date(2023, 6, 1), date(2026, 12, 2))])
        self.http = make_http(self.alpaca)
        cfg = dict(sec_first_quarter="2019q4", sec_last_quarter="2020q1", start_date=date(2024, 1, 2),
                   end_date=date(2024, 3, 28), write_pause_ms=0)
        cfg.update(cfg_kw)
        self.cfg = BackfillConfig(**cfg)
        self.ctx = BackfillContext(cfg=self.cfg, lists=self.lists, alpaca_http=self.http,
                                   alpaca_provider=AlpacaRawProvider(self.http, feed="sip", now=now_fn),
                                   today=lambda: TODAY)
        self.engine = create_engine(f"sqlite:///{tmp_path}/research.db")
        create_research_schema(self.engine, production="", out=lambda _l: None)
        self.factory = ResearchSessionFactory(self.engine)

    def job(self):
        return BackfillJob(self.factory, self.cfg, build_stages(self.ctx), now=lambda: datetime(2026, 12, 3, 16),
                           sleep=lambda s: None, owner="test")

    def calls(self):
        return len(self.sec.calls) + len(self.figi_session.requests) + len(self.alpaca.calls)

    def rows(self):
        s = self.factory()
        out = {m.__tablename__: s.query(func.count()).select_from(m).scalar()
               for m in (Security, SecurityIdentifierMapping, RawPriceBar, CoverageInterval, DataQualityEvent,
                         BackfillAttempt)}
        s.close()
        return out

    def units(self, stage):
        s = self.factory()
        out = s.query(BackfillUnit).filter(BackfillUnit.stage == stage).order_by(BackfillUnit.id).all()
        s.close()
        return out


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.engine.dispose()


def test_the_whole_chain_runs_in_order_and_a_finished_plan_costs_nothing_on_rerun(world):
    report = world.job().run()
    assert report.refused == {} and report.stopped == "complete"
    assert [u.unit_key for u in world.units(SEC_LISTS)] == ["13f:2019q4", "13f:2020q1"]
    assert all(u.state == DONE for u in world.units(SEC_LISTS) + world.units(OPENFIGI) + world.units(REGISTRY))

    s = world.factory()
    ids = [sid for (sid,) in s.query(Security.security_id)]
    # Every ID stands on a validated CUSIP or a FIGI mapping, never on a ticker alone.
    for sid in ids:
        kinds = {(m.id_type, m.validation_status) for m in
                 s.query(SecurityIdentifierMapping).filter(SecurityIdentifierMapping.security_id == sid)}
        assert any(t in ("cusip", "figi", "composite_figi", "share_class_figi") for t, _ in kinds), kinds
    s.close()
    assert ids

    stored = [u for u in world.units(RAW_BARS) if u.last_outcome == "stored"]
    assert len(stored) == 1                                       # ALPHA: listed, unique OpenFIGI ticker
    alpha = stored[0]
    assert alpha.state == DONE and alpha.rows_written == 61 and '"symbol": "ALPH"' in alpha.payload
    assert '"asof": "2020-05-01"' in alpha.payload            # the symbol as of the day OpenFIGI reported it
    # BETA left the 13(f) list in 2020: OpenFIGI's current ticker may belong to someone else now.
    parked = [u for u in world.units(RAW_BARS) if u.state == PARKED]
    assert parked and all(u.last_outcome == "no_defensible_symbol" for u in parked)
    assert any("left the 13(f) list on 2020-03-15" in u.last_detail for u in parked)
    assert all(c["params"]["symbols"] != "BETA" for c in world.alpaca.calls if c["path"] == "/v2/stocks/bars")

    s = world.factory()
    assert s.query(RawPriceBar).filter(RawPriceBar.security_id == alpha.security_id).count() == 61
    assert {r.source for r in s.query(RawPriceBar)} == {"alpaca:sip:raw"}
    cov = s.query(CoverageInterval).filter(CoverageInterval.security_id == alpha.security_id).all()
    assert cov, "the stored range is recorded as coverage"
    s.close()
    bars_calls = [c for c in world.alpaca.calls if c["path"] == "/v2/stocks/bars"]
    assert {c["params"]["adjustment"] for c in bars_calls} == {"raw", "all"}   # "all": reconcile evidence only

    assert [u.state for u in world.units(ACTIONS)] == [DONE]
    rec = world.units(RECONCILE)
    assert [(u.state, u.last_outcome, u.security_id) for u in rec] == [(DONE, "reconciled", alpha.security_id)]

    calls, rows = world.calls(), world.rows()
    again = world.job().run()
    assert world.calls() == calls and world.rows() == rows       # no request, no write, not even an attempt row
    assert again.units_attempted == 0 and again.calls == 0 and again.refused == {}


def test_a_stale_13f_list_cannot_vouch_for_an_openfigi_ticker(tmp_path, monkeypatch):
    import test_backfill_end_to_end as me

    monkeypatch.setattr(me, "FETCHED", datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc))
    w = World(tmp_path)
    w.job().run(stages=[SEC_LISTS, OPENFIGI, REGISTRY, RAW_BARS])
    assert all(u.state == PARKED for u in w.units(RAW_BARS))
    assert any("newest stored 13(f) list is from" in u.last_detail for u in w.units(RAW_BARS))
    assert not [c for c in w.alpaca.calls if c["path"] == "/v2/stocks/bars"]
    w.engine.dispose()


def test_stages_refuse_to_start_without_their_prerequisites(world):
    report = world.job().run(stages=[RAW_BARS, ACTIONS, RECONCILE])
    assert set(report.refused) == {RAW_BARS, ACTIONS, RECONCILE}
    assert "security master is empty" in report.refused[RAW_BARS]
    assert world.alpaca.calls == []
    report = world.job().run(stages=[OPENFIGI])
    assert "no 13(f) list is stored" in report.refused[OPENFIGI] and world.figi_session.requests == []
    report = world.job().run(stages=[REGISTRY])
    assert REGISTRY in report.refused


def test_an_unverified_rename_blocks_the_unit_records_why_and_the_run_continues(world, monkeypatch):
    import data.security_master.alias_reconcile as ar

    world.job().run(stages=[SEC_LISTS, OPENFIGI, REGISTRY])
    monkeypatch.setattr(ar, "ingest_block_reason",
                        lambda session, sid, start, end: "ticker change ALPH -> ALPX on 2024-02-01 is not verified")
    world.job().run(stages=[RAW_BARS])
    units = world.units(RAW_BARS)
    blocked = [u for u in units if u.state == BLOCKED]
    assert len(blocked) == 1 and "not verified" in blocked[0].last_detail and blocked[0].attempts == 0
    assert not [c for c in world.alpaca.calls if c["path"] == "/v2/stocks/bars"]
    s = world.factory()
    ev = s.query(DataQualityEvent).filter(DataQualityEvent.security_id == blocked[0].security_id).all()
    assert [e.event_type for e in ev] == ["quarantined_rename"] and ev[0].blocking
    s.close()


def test_an_empty_answer_is_retried_then_parked_with_evidence_and_shown_in_status(tmp_path):
    from data.backfill.plan import PlanStore
    from data.backfill.status import build_status, format_status

    w = World(tmp_path, max_empty_attempts=1)
    w.alpaca.empty_symbols.add("ALPH")
    w.job().run(stages=[SEC_LISTS, OPENFIGI, REGISTRY, RAW_BARS])
    alpha = [u for u in w.units(RAW_BARS) if '"symbol": "ALPH"' in u.payload][0]
    assert alpha.state == PARKED and alpha.last_outcome == "empty_200"
    assert '"http_status": 200' in alpha.evidence
    s = w.factory()
    assert s.query(RawPriceBar).count() == 0
    events = s.query(DataQualityEvent).filter(DataQualityEvent.security_id == alpha.security_id).all()
    assert [e.event_type for e in events] == ["fetch_unresolved"]
    st = build_status(PlanStore(s, "default"), w.cfg, build_stages(w.ctx))
    s.close()
    assert any(p["outcome"] == "empty_200" for p in st["parked"])
    assert "empty_200" in format_status(st)
    w.engine.dispose()
