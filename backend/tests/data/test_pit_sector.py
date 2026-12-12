"""Point-in-time sector: SIC as filed in EDGAR headers -> per-security history -> sector on a date.

Everything is invented and hand-written (CIKs 99900000xx, private-use CUSIPs 990xxx,
issuer names and filings made up). No network: the SEC is a dict of URL -> bytes.
"""
from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from app.models.pit_sector import IssuerSicObservation, SecuritySicHistory
from app.models.security_master import ImmutableRecordError
from data.providers.identifiers.sec_filing_header import (FilingIndexRow, header_url, parse_filing_header,
                                                          parse_submissions_index, select_filings,
                                                          submissions_url)
from data.security_master.cik_link import CikLink, CikLinkStore, LinkConfidence
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.registry import SecurityRegistry
from data.security_master.sector import (SECTOR_MAP_VERSION, UNKNOWN_SECTOR, SectorReader, SicObservation,
                                         SicObservationStore, date_known_at, derive_security_sic,
                                         observation_from_header, sector_of_sic)
from evidence_fakes import make_security

CIK_A, CIK_B = "9990000071", "9990000072"


@pytest.fixture
def session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base
    from app.models.pit_evidence import PIT_EVIDENCE_TABLES
    from app.models.pit_sector import PIT_SECTOR_TABLES
    from app.models.security_master import SECURITY_MASTER_TABLES

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in SECURITY_MASTER_TABLES + PIT_EVIDENCE_TABLES
                                             + PIT_SECTOR_TABLES])
    s = sessionmaker(bind=engine)()
    yield s
    s.close()
    engine.dispose()


def tagged_header(accession, cik, sic, *, accepted="20220301160500", filed="20220301", form="10-K",
                  extra=""):
    sic_line = f"<ASSIGNED-SIC>{sic}\n" if sic is not None else ""
    return (f"<SEC-HEADER>\n<ACCEPTANCE-DATETIME>{accepted}\n<ACCESSION-NUMBER>{accession}\n<TYPE>{form}\n"
            f"<PUBLIC-DOCUMENT-COUNT>5\n<FILING-DATE>{filed}\n<FILER>\n<COMPANY-DATA>\n"
            f"<CONFORMED-NAME>FIXTURE GADGETS INC\n<CIK>{cik}\n{sic_line}<IRS-NUMBER>000000000\n"
            f"<STATE-OF-INCORPORATION>DE\n</COMPANY-DATA>\n<FILING-VALUES>\n<FORM-TYPE>{form}\n"
            f"</FILING-VALUES>\n</FILER>\n{extra}</SEC-HEADER>\n").encode("latin-1")


def readable_header(accession, cik, sic_text, *, accepted="20230301170000", filed="20230301", form="10-K"):
    sic_line = f"\t\tSTANDARD INDUSTRIAL CLASSIFICATION:\t{sic_text}\n" if sic_text else ""
    return (f"<SEC-DOCUMENT>{accession}.txt : {filed}\n<SEC-HEADER>{accession}.hdr.sgml : {filed}\n"
            f"<ACCEPTANCE-DATETIME>{accepted}\nACCESSION NUMBER:\t\t{accession}\n"
            f"CONFORMED SUBMISSION TYPE:\t{form}\nPUBLIC DOCUMENT COUNT:\t\t9\nFILED AS OF DATE:\t\t{filed}\n\n"
            f"FILER:\t\n\n\tCOMPANY DATA:\t\n\t\tCOMPANY CONFORMED NAME:\t\t\tFIXTURE GADGETS INC\n"
            f"\t\tCENTRAL INDEX KEY:\t\t\t{cik}\n{sic_line}\t\tIRS NUMBER:\t\t\t\t000000000\n\n"
            f"\tFILING VALUES:\n\t\tFORM TYPE:\t\t{form}\n</SEC-HEADER>\n").encode("latin-1")


def et(*a):
    return datetime(*a)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def test_both_header_layouts_give_the_sic_and_the_acceptance_time():
    t = parse_filing_header(tagged_header("9990000071-22-000001", CIK_A, "3571"), accession="9990000071-22-000001")
    assert (t.form, t.filed, t.accepted_et, t.problems) == ("10-K", date(2022, 3, 1), et(2022, 3, 1, 16, 5), ())
    assert [(c.role, c.cik, c.sic) for c in t.companies] == [("filer", CIK_A, "3571")]
    r = parse_filing_header(readable_header("9990000071-23-000001", CIK_A, "RETAIL-CATALOG & MAIL-ORDER HOUSES [5961]"))
    c = r.company(CIK_A)
    assert (r.form, r.filed, r.accepted_et) == ("10-K", date(2023, 3, 1), et(2023, 3, 1, 17, 0))
    assert (c.sic, c.sic_label) == ("5961", "RETAIL-CATALOG & MAIL-ORDER HOUSES")


def test_a_header_names_each_company_and_a_missing_field_is_a_problem_not_a_guess():
    other = (f"<FILER>\n<COMPANY-DATA>\n<CONFORMED-NAME>CO-REGISTRANT LLC\n<CIK>{CIK_B}\n<ASSIGNED-SIC>6798\n"
             "</COMPANY-DATA>\n</FILER>\n")
    h = parse_filing_header(tagged_header("acc-1", CIK_A, None, accepted="not-a-time", extra=other))
    assert h.company(CIK_A).sic == "" and h.company(CIK_B).sic == "6798"
    assert "acceptance_datetime_unreadable:not-a-time" in h.problems and h.accepted_et is None
    assert h.company("9990000099") is None


def test_the_submissions_index_lists_filings_and_never_reads_the_current_sic():
    raw = json.dumps({"cik": CIK_A, "sic": "7372", "filings": {
        "recent": {"accessionNumber": ["a3", "a2", "a1", "a0"], "form": ["8-K", "10-Q/A", "10-K", "10-K"],
                   "filingDate": ["2023-05-01", "2022-08-01", "2022-03-01", "2019-03-01"],
                   "acceptanceDateTime": ["2023-05-01T16:00:00.000Z", "2022-08-01T09:00:00.000Z",
                                          "2022-03-01T16:05:00.000Z", ""]},
        "files": [{"name": f"CIK{CIK_A}-submissions-001.json", "filingFrom": "2001-01-01", "filingTo": "2010-12-31"}]}})
    idx = parse_submissions_index(raw, CIK_A)
    picked = select_filings(idx.rows, ("10-K", "10-Q"), date(2021, 1, 1), date(2023, 12, 31))
    assert [(f.accession, f.form) for f in picked] == [("a1", "10-K"), ("a2", "10-Q/A")]
    assert picked[0].accepted_et == et(2022, 3, 1, 11, 5)          # the JSON's "Z" is UTC (EST is UTC-5)
    assert idx.extra_files[0]["name"].endswith("-001.json")
    assert not hasattr(idx, "sic")


def test_the_submissions_index_acceptance_time_is_utc_and_becomes_eastern():
    # Shaped like a real filing: the header says 20191030181236 (EDT), the JSON says 22:12:36Z.
    raw = json.dumps({"cik": CIK_A, "filings": {"recent": {
        "accessionNumber": ["b2", "b1"], "form": ["10-K", "10-Q"], "filingDate": ["2019-10-31", "2019-01-30"],
        "acceptanceDateTime": ["2019-10-30T22:12:36.000Z", "2019-01-30T21:31:37.000Z"]}}})
    rows = {r.accession: r for r in parse_submissions_index(raw, CIK_A).rows}
    assert rows["b2"].accepted_et == et(2019, 10, 30, 18, 12, 36)     # EDT, UTC-4
    assert rows["b1"].accepted_et == et(2019, 1, 30, 16, 31, 37)      # EST, UTC-5
    header = parse_filing_header(tagged_header("b2", CIK_A, "3571", accepted="", filed="20191031"))
    obs, _ = observation_from_header(header, CIK_A, index_row=rows["b2"])
    assert obs.known_at == datetime(2019, 10, 30, 22, 12, 36)           # naive UTC, as the header would give


@pytest.mark.parametrize("sic, sector", [
    ("7372", "information_technology"), ("3571", "information_technology"), ("3674", "information_technology"),
    ("2834", "health_care"), ("3841", "health_care"), ("6022", "financials"), ("6770", "financials"),
    ("6798", "real_estate"), ("1311", "energy"), ("2911", "energy"), ("4911", "utilities"),
    ("3711", "consumer_discretionary"), ("5961", "consumer_discretionary"), ("5411", "consumer_staples"),
    ("2080", "consumer_staples"), ("4813", "communication_services"), ("3724", "industrials"),
    ("1040", "materials"), ("9995", None), ("", None), ("12345", None)])
def test_the_sector_table_maps_sic_codes(sic, sector):
    got, reason = sector_of_sic(sic)
    assert got == sector
    assert (reason == "") == (sector is not None)


# ---------------------------------------------------------------------------
# Store, derivation and the known-at rule
# ---------------------------------------------------------------------------

def obs(accession, sic, filed, accepted, cik=CIK_A, form="10-K"):
    return SicObservation(cik=cik, accession=accession, form=form, sic=sic, filed=filed, accepted_et=accepted)


def with_cik(session, base8, cik, known=date(2021, 6, 1)):
    sid = make_security(session, base8, known=date(2021, 1, 4))
    SecurityRegistry(session).add_mapping(sid, IdentifierMapping(
        f"fixture:{base8}", IdentifierType.CIK, cik, known, "fixture:cik", ValidationStatus.VALIDATED))
    return sid


@pytest.fixture
def gadget(session):
    """CIK_A files a 10-K under 3571 (computers) in 2022 and under 5961 (catalog retail) in 2023."""
    sid = with_cik(session, "99007110", CIK_A)
    store = SicObservationStore(session)
    assert store.record(obs("9990000071-22-000001", "3571", date(2022, 3, 1), et(2022, 3, 1, 16, 5)))
    assert store.record(obs("9990000071-23-000001", "5961", date(2023, 3, 1), et(2023, 3, 1, 17, 0)))
    assert not store.record(obs("9990000071-23-000001", "5961", date(2023, 3, 1), et(2023, 3, 1, 17, 0)))
    rep = derive_security_sic(session)
    assert (rep.recorded, rep.unlinked) == (2, [])
    assert derive_security_sic(session).recorded == 0               # idempotent
    return sid


def utc(*a):
    from data.security_master.sector import to_utc_naive
    from zoneinfo import ZoneInfo

    return to_utc_naive(datetime(*a, tzinfo=ZoneInfo("America/New_York")))


def test_the_sector_changes_at_the_acceptance_time_never_before(session, gadget):
    r = SectorReader(session)
    day = date(2023, 3, 1)
    before = r.sector_as_of(gadget, day, utc(2023, 3, 1, 16, 59))
    after = r.sector_as_of(gadget, day, utc(2023, 3, 1, 17, 0))
    assert (before.sector, before.sic) == ("information_technology", "3571")
    assert (after.sector, after.sic, after.accession) == ("consumer_discretionary", "5961", "9990000071-23-000001")
    row = session.query(IssuerSicObservation).filter_by(accession="9990000071-23-000001").one()
    assert row.known_at == datetime(2023, 3, 1, 22, 0) and row.known_at_basis == "acceptance_datetime"


def test_no_history_and_a_stale_code_are_unknown_with_the_reason(session, gadget):
    r = SectorReader(session)
    early = r.sector_as_of(gadget, date(2021, 6, 1), utc(2021, 6, 1, 16))
    assert (early.sector, early.reason) == (UNKNOWN_SECTOR, "no_sic_history")
    late = r.sector_as_of(gadget, date(2024, 6, 3), utc(2024, 6, 3, 16))    # 460 days after the last 10-K
    assert (late.sector, late.reason, late.sic) == (UNKNOWN_SECTOR, "stale", "5961")
    assert r.sector_as_of(gadget, date(2024, 3, 1), utc(2024, 3, 1, 16)).sector == "consumer_discretionary"


def test_a_reader_pinned_to_a_snapshot_never_sees_a_later_filing(session, gadget):
    r = SectorReader(session, knowledge_date=date(2023, 2, 1))
    got = r.sector_as_of(gadget, date(2023, 3, 15), utc(2023, 3, 15, 16))
    assert (got.sector, got.sic) == ("information_technology", "3571")
    lin = r.lineage()
    assert lin["sector_map_version"] == SECTOR_MAP_VERSION and lin["rows_used"] == 1


def test_a_header_without_sic_makes_the_sector_unknown_not_the_older_code(session, gadget):
    SicObservationStore(session).record(obs("9990000071-23-000009", "", date(2023, 8, 1), et(2023, 8, 1, 9, 0),
                                            form="10-Q"))
    derive_security_sic(session, [CIK_A])
    got = SectorReader(session).sector_as_of(gadget, date(2023, 9, 1), utc(2023, 9, 1, 16))
    assert (got.sector, got.reason) == (UNKNOWN_SECTOR, "no_sic_in_filing")


def test_a_link_learned_late_makes_the_sector_known_late(session):
    sid = make_security(session, "99007210", "FGB", date(2022, 1, 3))
    CikLinkStore(session).record(CikLink(cik=CIK_B, security_id=sid, source="edgar_cover_page",
                                         confidence=LinkConfidence.STRONG, basis="ticker_observed_on_date",
                                         observed_on=date(2023, 3, 1), known_at=date(2023, 3, 10),
                                         class_text="Common Stock", ticker="FGB", reference="acc-cover"))
    SicObservationStore(session).record(obs("9990000072-23-000001", "2834", date(2023, 3, 1),
                                            et(2023, 3, 1, 8, 0), cik=CIK_B))
    derive_security_sic(session)
    row = session.query(SecuritySicHistory).filter_by(security_id=sid).one()
    assert row.known_at == date_known_at(date(2023, 3, 10)) and row.link_source == "cik_link:edgar_cover_page"
    r = SectorReader(session)
    assert r.sector_as_of(sid, date(2023, 3, 9), utc(2023, 3, 9, 16)).reason == "no_sic_history"
    assert r.sector_as_of(sid, date(2023, 3, 10), utc(2023, 3, 10, 16)).sector == "health_care"


def test_weak_and_rejected_links_carry_no_sector(session):
    weak = make_security(session, "99007310")
    rejected = make_security(session, "99007410")
    links = CikLinkStore(session)
    links.record(CikLink(cik=CIK_B, security_id=weak, source="issuer_name", confidence=LinkConfidence.WEAK,
                         basis="issuer_name_equal", observed_on=date(2023, 1, 2), known_at=date(2023, 1, 2)))
    links.record(CikLink(cik=CIK_B, security_id=rejected, source="manual", confidence=LinkConfidence.STRONG,
                         basis="reviewer_attested", observed_on=date(2023, 1, 2), known_at=date(2023, 1, 5)))
    links.reject(CIK_B, rejected, date(2023, 1, 3), "reviewer", "another issuer's stock")
    SicObservationStore(session).record(obs("9990000072-23-000002", "2834", date(2023, 3, 1),
                                            et(2023, 3, 1, 8, 0), cik=CIK_B))
    rep = derive_security_sic(session)
    assert rep.recorded == 0 and len(rep.unlinked) == 1
    assert session.query(SecuritySicHistory).count() == 0


def test_rows_are_append_only(session, gadget):
    row = session.query(SecuritySicHistory).first()
    row.sic = "7372"
    with pytest.raises(ImmutableRecordError):
        session.flush()
    session.rollback()


def test_an_observation_needs_a_well_formed_cik_and_sic():
    with pytest.raises(ValueError):
        obs("x", "73720", date(2023, 1, 1), None)
    with pytest.raises(ValueError):
        SicObservation(cik="CIK1", accession="x", form="10-K", sic="7372", filed=date(2023, 1, 1), accepted_et=None)
    o = obs("x", "", date(2023, 1, 1), None)
    assert o.known_at == datetime(2023, 1, 2, 5, 0) and o.known_at_basis == "filing_date_plus_one_day"


# ---------------------------------------------------------------------------
# The backfill stage, offline
# ---------------------------------------------------------------------------

class FakeEdgar:
    def __init__(self, routes, fail=None):
        self.routes, self.calls, self.fail = routes, [], dict(fail or {})

    def __call__(self, url):
        from data.providers.identifiers.sec_download import SECFetchError

        self.calls.append(url)
        if url in self.fail:
            raise SECFetchError(self.fail[url])
        if url not in self.routes:
            raise SECFetchError(f"HTTP 404 for {url}")
        return self.routes[url]


def edgar_routes():
    filings = [("9990000071-22-000001", "10-K", "2022-03-01", "3571", "20220301160500"),
               ("9990000071-22-000002", "10-Q", "2022-05-02", "3571", "20220502090000"),
               ("9990000071-23-000001", "10-K", "2023-03-01", "5961", "20230301170000"),
               ("9990000071-23-000002", "8-K", "2023-04-03", "5961", "20230403090000")]
    sub = {"cik": CIK_A, "sic": "9999", "filings": {"recent": {
        "accessionNumber": [f[0] for f in filings] + ["9990000071-23-000003"],
        "form": [f[1] for f in filings] + ["10-Q"],
        "filingDate": [f[2] for f in filings] + ["2023-05-01"],
        "acceptanceDateTime": [f"{f[2]}T00:00:00.000Z" for f in filings] + ["2023-05-01T00:00:00.000Z"]},
        "files": []}}
    routes = {submissions_url(CIK_A): json.dumps(sub).encode()}
    for acc, form, filed, sic, accepted in filings:
        routes[header_url(CIK_A, acc)] = tagged_header(acc, CIK_A, sic, accepted=accepted,
                                                      filed=filed.replace("-", ""), form=form)
    return routes     # 9990000071-23-000003 has no header: HTTP 404


@pytest.fixture
def research(tmp_path):
    from sqlalchemy import create_engine

    from data.research_db.schema import create_research_schema
    from data.research_db.session import ResearchSessionFactory

    engine = create_engine(f"sqlite:///{tmp_path}/research.db")
    create_research_schema(engine, production="", out=lambda _l: None)
    factory = ResearchSessionFactory(engine)
    s = factory()
    sid = with_cik(s, "99007110", CIK_A)
    s.commit()
    s.close()
    yield factory, sid
    engine.dispose()


def run_sector(factory, edgar, now, tmp_path):
    from data.backfill.config import BackfillConfig
    from data.backfill.job import BackfillJob
    from data.backfill.stages import SECTOR, BackfillContext, build_stages
    from data.providers.identifiers.sec_download import SECDownloader

    cfg = BackfillConfig(start_date=date(2023, 1, 3), end_date=date(2023, 6, 30), write_pause_ms=0)
    ctx = BackfillContext(cfg=cfg, sec_downloader=SECDownloader("fixture agent research@quanttrade.test", str(tmp_path / "raw"), fetch=edgar),
                          today=lambda: date(2026, 12, 11))
    job = BackfillJob(factory, cfg, build_stages(ctx), now=lambda: now, sleep=lambda s: None, owner="test")
    return job.run(stages=[SECTOR])


def test_the_stage_reads_each_header_once_and_builds_the_security_history(research, tmp_path):
    from data.backfill.models import DONE, BackfillUnit

    factory, sid = research
    edgar = FakeEdgar(edgar_routes())
    report = run_sector(factory, edgar, datetime(2026, 12, 11, 15), tmp_path)
    assert report.refused == {} and report.outcomes == {"sector_sic": {"stored": 1}}
    s = factory()
    unit = s.query(BackfillUnit).one()
    assert (unit.state, unit.unit_key) == (DONE, f"sector:{CIK_A}:2021-11-29:2023-06-30")
    ev = json.loads(unit.evidence)
    # 10-K/10-Q only (no 8-K), from 400 days before the start date; the missing header is listed
    assert (ev["filings_in_window"], ev["recorded"], ev["security_rows_recorded"]) == (4, 3, 3)
    assert ev["problems"] == [{"accession": "9990000071-23-000003", "reason": "header_not_found"}]
    assert len(edgar.calls) == 1 + 4 == unit.calls
    assert {r.sic for r in s.query(IssuerSicObservation)} == {"3571", "5961"}
    got = SectorReader(s).sector_as_of(sid, date(2023, 6, 1), utc(2023, 6, 1, 16))
    assert got.sector == "consumer_discretionary"
    s.close()

    again = run_sector(factory, edgar, datetime(2026, 12, 12, 15), tmp_path)
    assert again.units_attempted == 0 and len(edgar.calls) == 5      # a finished unit costs nothing


def test_a_blocked_request_keeps_what_was_read_and_the_retry_resumes(research, tmp_path):
    from data.backfill.models import DONE, RETRY, BackfillUnit

    factory, _ = research
    blocked = header_url(CIK_A, "9990000071-23-000001")
    edgar = FakeEdgar(edgar_routes(), fail={blocked: "SEC blocked this client, retry after 600 s: x"})
    run_sector(factory, edgar, datetime(2026, 12, 11, 15), tmp_path)
    s = factory()
    unit = s.query(BackfillUnit).one()
    assert (unit.state, unit.last_outcome) == (RETRY, "rate_limited")
    assert s.query(IssuerSicObservation).count() == 2                # committed with the retry outcome
    s.close()

    edgar.fail.clear()
    edgar.calls.clear()
    run_sector(factory, edgar, datetime(2026, 12, 11, 18), tmp_path)
    s = factory()
    assert s.query(BackfillUnit).one().state == DONE
    assert s.query(IssuerSicObservation).count() == 3
    s.close()
    # the index comes from the raw cache (24 h), then only the headers not stored yet are requested
    assert edgar.calls == [blocked, header_url(CIK_A, "9990000071-23-000003")]


def test_the_stage_waits_for_the_registry_and_its_tables(tmp_path):
    from sqlalchemy import create_engine

    from data.backfill.config import BackfillConfig
    from data.backfill.plan import PlanStore, UnitSpec
    from data.backfill.stages import REGISTRY, SECTOR, BackfillContext, build_stages
    from data.research_db.schema import create_research_schema
    from data.research_db.session import ResearchSessionFactory

    engine = create_engine(f"sqlite:///{tmp_path}/r.db")
    create_research_schema(engine, production="", out=lambda _l: None)
    s = ResearchSessionFactory(engine)()
    plan = PlanStore(s, "default")
    plan.add_units([UnitSpec(REGISTRY, "registry:x", "registry")])
    s.commit()
    stage = build_stages(BackfillContext(cfg=BackfillConfig()))[SECTOR]
    assert "stage registry still has 1 unit" in stage.prerequisite(s, plan)
    s.close()
    engine.dispose()


def test_the_stage_waits_for_delisting_evidence_whose_cover_page_links_it_uses(tmp_path):
    from sqlalchemy import create_engine

    from data.backfill.config import BackfillConfig
    from data.backfill.plan import PlanStore, UnitSpec
    from data.backfill.stages import DELISTING, SECTOR, STAGE_ORDER, BackfillContext, build_stages
    from data.research_db.schema import create_research_schema
    from data.research_db.session import ResearchSessionFactory

    assert STAGE_ORDER.index(SECTOR) > STAGE_ORDER.index(DELISTING)
    engine = create_engine(f"sqlite:///{tmp_path}/r.db")
    create_research_schema(engine, production="", out=lambda _l: None)
    s = ResearchSessionFactory(engine)()
    plan = PlanStore(s, "default")
    plan.add_units([UnitSpec(DELISTING, "form25:x", "edgar_form25_body")])
    s.commit()
    stage = build_stages(BackfillContext(cfg=BackfillConfig()))[SECTOR]
    assert "stage delisting_evidence still has 1 unit" in stage.prerequisite(s, plan)
    s.close()
    engine.dispose()


def test_the_stage_refuses_a_user_agent_sec_would_403_before_any_request(research, tmp_path):
    from data.backfill.config import BackfillConfig
    from data.backfill.job import BackfillJob
    from data.backfill.stages import SECTOR, BackfillContext, build_stages
    from data.providers.identifiers.sec_download import SECDownloader

    factory, _ = research
    edgar = FakeEdgar(edgar_routes())
    cfg = BackfillConfig(start_date=date(2023, 1, 3), end_date=date(2023, 6, 30), write_pause_ms=0)
    for ua in ("fixture agent", "QuantTradeAI research@example.com"):
        ctx = BackfillContext(cfg=cfg, sec_downloader=SECDownloader(ua, str(tmp_path / "raw"), fetch=edgar),
                              today=lambda: date(2026, 12, 11))
        report = BackfillJob(factory, cfg, build_stages(ctx), now=lambda: datetime(2026, 12, 11, 15),
                             sleep=lambda s: None, owner="test").run(stages=[SECTOR])
        assert "nothing was requested" in report.refused[SECTOR]
    assert edgar.calls == []


def test_select_filings_takes_amendments_and_one_row_per_accession():
    rows = [FilingIndexRow(CIK_A, "a", "10-K/A", date(2022, 1, 5), None),
            FilingIndexRow(CIK_A, "a", "10-K/A", date(2022, 1, 5), None),
            FilingIndexRow(CIK_A, "b", "S-1", date(2022, 1, 6), None)]
    assert [r.accession for r in select_filings(rows, ("10-K",), date(2022, 1, 1), date(2022, 12, 31))] == ["a"]
