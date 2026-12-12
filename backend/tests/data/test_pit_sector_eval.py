"""Zone 07 with point-in-time sectors: the concentration section gets the sector share and G09 is
evaluated. Unknown sectors count at their worst case. Invented world and numbers (test outcomes,
not findings)."""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pytest

import ml_dataset_fixture as fx
from data.security_master.sector import (UNKNOWN_SECTOR, SectorAssignment, SicObservation, SicObservationStore,
                                         derive_security_sic)
from ml.governance import gates
from ml.pit_dataset.adapter import build_dataset
from ml.pit_dataset.sectors import PointInTimeSectors
from ml.research_eval import portfolio as pf
from ml.research_eval.pipeline import evaluate_candidate
from test_ml_research_eval import CONFIG, END, NAMES, START

G09 = "G09_concentration_limits"
D1, D2 = date(2024, 5, 1), date(2024, 5, 8)


class FixedSectors:
    """``(security_id, date) -> sector`` (or ``(UNKNOWN_SECTOR, reason)``)."""

    def __init__(self, table):
        self.table = table

    def assign(self, ids, t):
        out = {}
        for sid in ids:
            v = self.table.get((sid, t), (UNKNOWN_SECTOR, "no_sic_history"))
            sector, reason = (v, "") if isinstance(v, str) else v
            out[sid] = SectorAssignment(sid, t, sector, reason)
        return out

    def lineage(self):
        return {"source": "fixture"}


def concentration_of(strategy, pnl, table):
    return pf.sector_concentration(strategy, pnl, sum(pnl.values()), True, FixedSectors(table))


def test_unknown_securities_count_at_their_worst_case():
    strategy = {D1: {s: 0.2 for s in "abcde"}}
    pnl = {"a": 0.02, "b": 0.02, "c": 0.03, "d": 0.02, "e": 0.01}
    table = {("a", D1): "information_technology", ("b", D1): "health_care", ("c", D1): "energy",
             ("e", D1): "financials"}
    out = concentration_of(strategy, pnl, table)
    sec = out["sector"]
    assert sec["status"] == "evaluated" and out["max_contribution_sector"] == "energy"
    assert sec["max_known_sector_return_contribution"] == pytest.approx(0.3)
    assert sec["unknown_sector_return_contribution"] == pytest.approx(0.2)
    assert out["max_sector_return_contribution"] == pytest.approx(0.3 + 0.2)     # d could be energy
    assert sec["unknown_securities"] == [{"security_id": "d", "reason": "no_sic_history", "share": pytest.approx(0.2)}]
    assert sec["policy"] == pf.UNKNOWN_SECTOR_POLICY


def test_a_losing_unknown_security_never_lowers_the_bound():
    strategy = {D1: {s: 0.25 for s in "abcd"}}
    pnl = {"a": 0.05, "b": 0.03, "c": 0.04, "d": -0.02}
    table = {("a", D1): "energy", ("b", D1): "utilities"}
    out = concentration_of(strategy, pnl, table)
    total = 0.10
    assert out["max_sector_return_contribution"] == pytest.approx(0.05 / total + 0.04 / total)
    assert out["sector"]["unknown_sector_return_contribution"] == pytest.approx(0.02 / total)


def test_a_sector_that_changes_between_rebalances_is_unknown_with_the_reason():
    strategy = {D1: {"a": 0.5, "b": 0.5}, D2: {"a": 0.5, "b": 0.5}}
    pnl = {"a": 0.04, "b": 0.06}
    table = {("a", D1): "energy", ("a", D2): "energy", ("b", D1): "information_technology",
             ("b", D2): "health_care"}
    sec = concentration_of(strategy, pnl, table)["sector"]
    assert sec["unknown_securities"][0]["reason"] == (
        "sector_changed_between_rebalances:information_technology->health_care")
    partly = concentration_of(strategy, pnl, {("a", D1): "energy", ("a", D2): "energy", ("b", D1): "energy"})
    assert partly["sector"]["unknown_securities"][0]["reason"] == "sector_unknown_on_some_rebalances"


def test_no_known_sector_or_no_attribution_is_not_evaluated():
    strategy = {D1: {"a": 1.0}}
    none_known = concentration_of(strategy, {"a": 0.1}, {})
    assert "max_sector_return_contribution" not in none_known
    assert none_known["sector"]["reason"] == pf.SECTOR_NO_KNOWN
    flat = pf.sector_concentration(strategy, {"a": 0.0}, 0.0, False, FixedSectors({("a", D1): "energy"}))
    assert "max_sector_return_contribution" not in flat and flat["sector"]["reason"] == pf.SECTOR_NOT_ATTRIBUTED


def test_g09_reads_the_worst_case_sector_share():
    base = {"max_symbol_frequency": 0.2, "max_symbol_return_contribution": 0.1}
    ok = gates.evaluate({"concentration": {**base, "max_sector_return_contribution": 0.30}}, now=datetime(2026, 12, 11))
    bad = gates.evaluate({"concentration": {**base, "max_sector_return_contribution": 0.36}}, now=datetime(2026, 12, 11))
    g = {r["id"]: r for r in ok["gates"]}[G09]
    assert g["status"] == "pass"
    b = {r["id"]: r for r in bad["gates"]}[G09]
    assert b["status"] == "fail" and b["reason"].startswith("max_sector_return_contribution 0.3600 > 0.35")


# ---------------------------------------------------------------------------
# The real pipeline: dataset over a pinned snapshot -> evaluation -> G09
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def evaluated():
    from app.models.pit_sector import PIT_SECTOR_TABLES

    session, engine = fx.make_session()
    for m in PIT_SECTOR_TABLES:
        m.__table__.create(bind=engine)
    world = fx.build_world(session)
    store = SicObservationStore(session)
    for i, (name, sic) in enumerate((("DIVI", "7372"), ("PLAIN", "2834"), ("FAIL", "6022"))):
        store.record(SicObservation(cik=fx.CIK[name], accession=f"{fx.CIK[name]}-24-00000{i}", form="10-K", sic=sic,
                                    filed=date(2024, 2, 15), accepted_et=datetime(2024, 2, 15, 16, 30)))
    # A filing accepted after the snapshot's knowledge date: never read.
    store.record(SicObservation(cik=fx.CIK["DIVI"], accession=f"{fx.CIK['DIVI']}-24-000009", form="10-Q",
                                sic="6798", filed=date(2024, 7, 3), accepted_et=datetime(2024, 7, 3, 9, 0)))
    assert derive_security_sic(session).recorded == 4
    md = fx.service(session, world, NAMES)
    ds = build_dataset(md, fx.CAL.sessions(START, END), config=fx.CONFIG, git_commit=fx.GIT_COMMIT, git_dirty=False)
    result = evaluate_candidate(ds, md, config=CONFIG)
    yield SimpleNamespace(session=session, world=world, md=md, ds=ds, result=result)
    session.close()
    engine.dispose()


def test_the_pipeline_evaluates_g09_with_point_in_time_sectors(evaluated):
    r = evaluated.result
    g = next(x for x in r.report["gates"] if x["id"] == G09)
    assert g["status"] in ("pass", "fail")                    # evaluated, whatever the invented outcome
    conc = r.bundle["concentration"]
    sec = conc["sector"]
    assert sec["status"] == "evaluated"
    assert g["evidence"]["max_sector_return_contribution"] == conc["max_sector_return_contribution"]
    positive = sum(u["share"] for u in sec["unknown_securities"] if u["share"] > 0)
    assert conc["max_sector_return_contribution"] == pytest.approx(
        max(0.0, sec["max_known_sector_return_contribution"]) + positive)
    names = {evaluated.world.name(u["security_id"]) for u in sec["unknown_securities"]}
    assert names <= {"HALT", "QEXC", "LATE"} and names                 # no CIK, so no SIC history
    assert all(u["reason"] == "no_sic_history" for u in sec["unknown_securities"])
    assert set(sec["contributions"]) <= {"information_technology", "health_care", "financials", "unknown"}
    assert "real_estate" not in sec["contributions"]             # the July filing is after the snapshot
    assert sec["lineage"]["knowledge_date"] == fx.KNOWLEDGE.isoformat()
    assert pf.SECTOR_NOT_EVALUATED not in r.bundle["data_flags"]["notes"]
    assert any("count at their worst case" in n for n in r.bundle["data_flags"]["notes"])
    assert r.record["portfolio"]["concentration"]["sector"]["lineage"]["rows_sha256"]


def test_sectors_are_read_as_known_on_each_rebalance_date(evaluated):
    sectors = PointInTimeSectors.for_market_data(evaluated.md)
    divi = evaluated.world.sid("DIVI")
    # accepted 16:30 ET on 02-15: after that day's close, so known from the next session's close
    assert sectors.assign([divi], date(2024, 2, 15))[divi].reason == "no_sic_history"
    assert sectors.assign([divi], date(2024, 2, 16))[divi].sector == "information_technology"
    assert sectors.assign([divi], date(2024, 7, 2))[divi].sector == "information_technology"
