"""The three coverage gaps the pilot backfill (plan ``pilot2``) found, closed point in time.

1. A LIVE security whose OpenFIGI answer is ambiguous has no ticker the symbol rule may use (JNJ
   was parked ``no_defensible_symbol``). ``ftd_tickers`` now validates tickers for every security
   of the plan; each fails-to-deliver file is downloaded once and applied to all of them.
2. A security renamed to a name with no word in common (FB -> META) was flagged
   ``possible_cusip_reuse`` by the 13(f) history, and the registry dropped its 13(f) record, so
   its CUSIP was "on no 13(f) list". A rename while listed on every list is now information only.
3. Sector coverage was ~0: only ``delisting_evidence`` made strong CIK links. ``cik_candidates``
   + ``cik_cover_links`` link live issuers from their cover pages, joined through the validated
   ticker on the filing date, and ``sector_sic`` then gives them a sector.

Everything is invented and offline: CUSIPs use the private-use issuer numbers 990xxx, CIKs are
above any assigned one, names and prices are made up. SEC answers come from
``identifier_fakes.FakeSEC`` in the real file shapes (80-column TXT and PDF 13(f) lists,
fails-to-deliver zip, ``company_tickers_exchange.json``, submissions JSON, filing index, cover-page
XBRL instance, filing header); Alpaca from ``alpaca_fake``.

The world (2021-10 to 2022-03):

    LIVE  LIVE PHARMA INC, on every 13(f) list. OpenFIGI answers two composite FIGIs (ambiguous).
          Fails-to-deliver rows show it as LIVE in early November 2021 and mid February 2022;
          its 10-Q (2021-11-05) and 10-K (2022-02-11) cover pages say LIVE on NYSE. SIC 2834.
    MVRS  "FACEBOOK FIXTURE INC" on the 2021q3 list, "METAVERSE PLATFORMS INC" from 2021q4 (no
          word in common, listed throughout). OpenFIGI: ticker MVRS. SIC 7370.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pandas as pd
import pytest
from sqlalchemy import create_engine

import identifier_fakes as fk
from alpaca_fake import Company, FakeAlpaca, make_http, now_fn
from evidence_fakes import company_tickers_exchange, cover_instance, submissions_json
from test_openfigi_provider import FakeSession, row
from test_pit_sector import tagged_header
from app.models.pit_evidence import CikSecurityLink
from app.models.pit_sector import SecuritySicHistory
from app.models.security_master import RawPriceBar, SecurityIdentifierMapping
from data.backfill.cik_links import (CIK_CANDIDATES, COVER_LINKS, CoverFiling, candidate_ciks, cover_filings_in,
                                     next_pick)
from data.backfill.config import BackfillConfig, BackfillConfigError, load_config
from data.backfill.delisting import FTD_TICKERS, FtdTickersStage, ftd_scope
from data.backfill.job import BackfillJob
from data.backfill.models import DONE, BackfillUnit
from data.backfill.plan import PlanStore
from data.backfill.stages import (RAW_BARS, REGISTRY, SECTOR, STAGE_ORDER, BackfillContext, RawBarsStage,
                                  build_stages, choose_request_symbols)
from data.backfill.status import build_status
from data.config import FreeDataConfig
from data.ingestion import security_lists as sl
from data.providers.identifiers import openfigi as of
from data.providers.identifiers import records as rec
from data.providers.identifiers import sec_13f_list as L
from data.providers.identifiers.sec_download import SECDownloader
from data.providers.identifiers.sec_filing_header import header_url
from data.providers.identifiers.sec_ftd import PAGE_URL as FTD_PAGE
from data.providers.identifiers.sec_issuer_facts import CurrentTickerRow, filing_index_url, instance_url
from data.providers.identifiers.validation import cusip_history
from data.providers.ohlcv.alpaca import AlpacaRawProvider
from data.research_db.schema import create_research_schema
from data.research_db.session import ResearchSessionFactory
from data.security_master.adapters import mappings_from_discovery_records
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.registry import SecurityRegistry
from data.security_master.sector import SectorReader

TODAY = date(2026, 12, 3)
FETCHED = datetime(2022, 5, 2, 12, 0, tzinfo=timezone.utc)
LIVE = fk.cusip("99070010")
MVRS = fk.cusip("99070020")
CIK_LIVE, CIK_MVRS = "9990000081", "9990000082"
LIVE_Q, LIVE_K, LIVE_8K = "9990000081-21-000003", "9990000081-22-000001", "9990000081-21-000004"
MVRS_Q = "9990000082-21-000002"
UA = "Backfill Tests tests@quanttrade.test"
SEC = "https://www.sec.gov"
TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"


def ftd_line(day: str, cusip: str, symbol: str, name: str) -> str:
    return f"{day}|{cusip}|{symbol}|2500|{name}|50.00"


def list_routes():
    q3 = [(LIVE, "LIVE PHARMA INC", "COM", "", True), (MVRS, "FACEBOOK FIXTURE INC", "CL A", "", True)]
    q4 = [(LIVE, "LIVE PHARMA INC", "COM", "", True), (MVRS, "METAVERSE PLATFORMS INC", "CL A", "", True)]
    links = [(f"/files/investment/13flist{q}.txt", "TXT") for q in ("2021q3", "2021q4", "2022q1")]
    return {L.INDEX_URL: fk.index_html(links),
            SEC + "/files/investment/13flist2021q3.txt": fk.txt_list(q3),
            SEC + "/files/investment/13flist2021q4.txt": fk.txt_list(q4),
            SEC + "/files/investment/13flist2022q1.txt": fk.txt_list(q4)}


FTD_FILES = {
    "202111a": ((2021, 11, 30), [ftd_line("20211101", LIVE, "LIVE", "LIVE PHARMA INC"),
                                 ftd_line("20211110", LIVE, "LIVE", "LIVE PHARMA INC"),
                                 ftd_line("20211102", MVRS, "MVRS", "METAVERSE PLATFORMS INC"),
                                 ftd_line("20211112", MVRS, "MVRS", "METAVERSE PLATFORMS INC")]),
    "202202a": ((2022, 2, 28), [ftd_line("20220208", LIVE, "LIVE", "LIVE PHARMA INC"),
                                ftd_line("20220214", LIVE, "LIVE", "LIVE PHARMA INC")]),
    "202206a": ((2022, 6, 30), []),
}


def ftd_routes():
    page = "".join(f'<a href="/files/data/fails-deliver-data/cnsfails{k}.zip">{k}</a>' for k in FTD_FILES).encode()
    routes = {FTD_PAGE: b"<html><body>" + page + b"</body></html>"}
    for k, (stamp, lines) in FTD_FILES.items():
        routes[f"{SEC}/files/data/fails-deliver-data/cnsfails{k}.zip"] = fk.ftd_zip({f"cnsfails{k}.txt": (stamp, lines)})
    return routes


def live_submissions() -> bytes:
    """The real columns, including primaryDocument and isInlineXBRL (the 10-Q's instance name is
    derived from its primary document; the 10-K's is found through the filing index)."""
    f = [("10-K", "2022-02-11", LIVE_K, "", 0), ("8-K", "2021-12-20", LIVE_8K, "live-8k.htm", 1),
         ("10-Q", "2021-11-05", LIVE_Q, "live-20210930.htm", 1), ("10-K", "2018-02-20", "9990000081-18-000001", "", 0)]
    return json.dumps({"cik": CIK_LIVE, "name": "LIVE PHARMA INC", "tickers": ["LIVE"], "sic": "9999",
                       "filings": {"recent": {
                           "form": [x[0] for x in f], "filingDate": [x[1] for x in f],
                           "accessionNumber": [x[2] for x in f], "primaryDocument": [x[3] for x in f],
                           "isInlineXBRL": [x[4] for x in f], "isXBRL": [1 for _ in f],
                           "acceptanceDateTime": [x[1] + "T21:05:00.000Z" for x in f]}, "files": []}}).encode()


def edgar_routes():
    live_class = [("Common Stock, $1.00 par value", "LIVE", "NYSE")]
    routes = {
        TICKERS_URL: company_tickers_exchange([(int(CIK_LIVE), "LIVE PHARMA INC", "LIVE", "NYSE"),
                                               (int(CIK_MVRS), "METAVERSE PLATFORMS INC", "MVRS", "Nasdaq")]),
        f"https://data.sec.gov/submissions/CIK{CIK_LIVE}.json": live_submissions(),
        instance_url(CIK_LIVE, LIVE_Q, "live-20210930_htm.xml"): cover_instance(
            CIK_LIVE, "LIVE PHARMA INC", live_class, doc_type="10-Q"),
        filing_index_url(CIK_LIVE, LIVE_K): json.dumps(
            {"directory": {"item": [{"name": "live-20211231.htm"}, {"name": "live-20211231_htm.xml"}]}}).encode(),
        instance_url(CIK_LIVE, LIVE_K, "live-20211231_htm.xml"): cover_instance(
            CIK_LIVE, "LIVE PHARMA INC", live_class, doc_type="10-K"),
        f"https://data.sec.gov/submissions/CIK{CIK_MVRS}.json": submissions_json(
            CIK_MVRS, [("10-Q", "2021-11-08", MVRS_Q, "")]),
        filing_index_url(CIK_MVRS, MVRS_Q): json.dumps(
            {"directory": {"item": [{"name": "mvrs-20210930_htm.xml"}]}}).encode(),
        instance_url(CIK_MVRS, MVRS_Q, "mvrs-20210930_htm.xml"): cover_instance(
            CIK_MVRS, "METAVERSE PLATFORMS INC", [("Class A Common Stock", "MVRS", "NASDAQ")], doc_type="10-Q"),
        # filing headers for sector_sic
        header_url(CIK_LIVE, LIVE_Q): tagged_header(LIVE_Q, CIK_LIVE, "2834", accepted="20211105160500",
                                                    filed="20211105", form="10-Q"),
        header_url(CIK_LIVE, LIVE_K): tagged_header(LIVE_K, CIK_LIVE, "2834", accepted="20220211160500",
                                                    filed="20220211", form="10-K"),
        header_url(CIK_MVRS, MVRS_Q): tagged_header(MVRS_Q, CIK_MVRS, "7370", accepted="20211108160500",
                                                    filed="20211108", form="10-Q"),
    }
    return routes


class World:
    def __init__(self, tmp_path, *, routes=None, **cfg_kw):
        data = tmp_path / "vendor"                      # RESEARCH_BACKFILL_DATA_DIR stand-in, outside the repo
        free = FreeDataConfig(raw_sec_13f_lists=str(data / "raw/sec/13f_lists"), raw_openfigi=str(data / "raw/figi"),
                              security_lists_dir=str(data / "processed"))
        self.sec = fk.FakeSEC(routes or {**list_routes(), **ftd_routes(), **edgar_routes()})
        lists_provider = L.SEC13FListProvider(downloader=SECDownloader(UA, free.raw_sec_13f_lists, fetch=self.sec))
        self.figi_session = FakeSession({
            # two composite FIGIs: OpenFIGI cannot tell, so no ticker comes from it
            LIVE: {"data": [row("BBG0000000L1", "LIVE", share_class="BBG001S000L1", name="LIVE PHARMA INC"),
                            row("BBG0000000L2", "LIVEW", share_class="BBG001S000L2", name="LIVE PHARMA INC")]},
            MVRS: {"data": [row("BBG0000000M1", "MVRS", name="METAVERSE PLATFORMS INC")]}})
        figi = of.OpenFIGIProvider(cache_dir=free.raw_openfigi, api_key="", session=self.figi_session,
                                   now=lambda: FETCHED, sleep=lambda s: None)
        self.lists = sl.SecurityListIngestion(free, lists_provider, figi)
        self.alpaca = FakeAlpaca([Company([("LIVE", None, None)], date(2021, 1, 4), date(2026, 12, 2), base=40.0),
                                  Company([("MVRS", None, None)], date(2021, 1, 4), date(2026, 12, 2), base=300.0)])
        self.http = make_http(self.alpaca)
        cfg = dict(sec_first_quarter="2021q3", sec_last_quarter="2022q1", start_date=date(2021, 10, 1),
                   end_date=date(2022, 3, 31), write_pause_ms=0)
        cfg.update(cfg_kw)
        self.cfg = BackfillConfig(**cfg)
        self.ctx = BackfillContext(cfg=self.cfg, lists=self.lists, alpaca_http=self.http,
                                   alpaca_provider=AlpacaRawProvider(self.http, feed="sip", now=now_fn),
                                   sec=SECDownloader(UA, str(data / "raw/sec/evidence"), fetch=self.sec),
                                   sec_downloader=SECDownloader(UA, str(data / "raw/sec/filings"), fetch=self.sec),
                                   today=lambda: TODAY)
        self.engine = create_engine(f"sqlite:///{tmp_path}/research.db")
        create_research_schema(self.engine, production="", out=lambda _l: None)
        self.factory = ResearchSessionFactory(self.engine)

    def job(self):
        return BackfillJob(self.factory, self.cfg, build_stages(self.ctx), now=lambda: datetime(2026, 12, 3, 16),
                           sleep=lambda s: None, owner="test")

    def units(self, stage):
        s = self.factory()
        out = s.query(BackfillUnit).filter(BackfillUnit.stage == stage).order_by(BackfillUnit.id).all()
        s.close()
        return out

    def sid(self, session, cusip):
        return session.query(SecurityIdentifierMapping.security_id).filter_by(id_type="cusip", value=cusip).first()[0]

    def calls(self):
        return len(self.sec.calls) + len(self.figi_session.requests) + len(self.alpaca.calls)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.engine.dispose()


# ---------------------------------------------------------------------------
# End to end: ambiguous OpenFIGI -> FTD-validated ticker -> bars -> cover-page link -> sector
# ---------------------------------------------------------------------------

def test_a_live_security_with_an_ambiguous_openfigi_answer_gets_a_ticker_bars_a_cik_link_and_a_sector(world):
    report = world.job().run()
    assert report.refused == {} and report.stopped == "complete", report.refused
    s = world.factory()
    live, mvrs = world.sid(s, LIVE), world.sid(s, MVRS)

    # OpenFIGI was ambiguous: the registry holds no OpenFIGI ticker for LIVE.
    assert not s.query(SecurityIdentifierMapping).filter_by(security_id=live, id_type="ticker", source="openfigi").count()

    # Gap 1: validated, effective-dated tickers from the fails-to-deliver files, known on publication.
    windows = sorted((m.value, m.valid_from, m.valid_to, m.known_at) for m in s.query(SecurityIdentifierMapping)
                     .filter_by(security_id=live, id_type="ticker", source="sec_ftd", validation_status="validated"))
    assert windows == [("LIVE", date(2021, 11, 1), date(2021, 11, 10), date(2021, 12, 5)),
                       ("LIVE", date(2022, 2, 8), date(2022, 2, 14), date(2022, 3, 5))]
    ftd = world.units(FTD_TICKERS)
    assert all(u.unit_key.startswith("ftd:all:") and u.state == DONE for u in ftd)
    assert {u.unit_key for u in ftd if u.last_outcome == "ingested"} == {"ftd:all:202111a", "ftd:all:202202a"}
    for k in ("202111a", "202202a"):        # each file downloaded once, for every security of the plan
        assert sum(1 for c in world.sec.calls if c.endswith(f"cnsfails{k}.zip")) == 1

    # ... so the symbol rule has a validated symbol, and the bars are stored.
    (bars,) = [u for u in world.units(RAW_BARS) if u.security_id == live]
    p = json.loads(bars.payload)
    assert (p["symbol"], p["asof"], p["basis"]) == ("LIVE", "2022-02-14", "validated_ticker")
    assert (bars.state, bars.last_outcome) == (DONE, "stored")
    dates = [d for (d,) in s.query(RawPriceBar.bar_date).filter_by(security_id=live)]
    assert min(dates) == date(2021, 10, 1) and max(dates) == date(2022, 3, 31)
    assert not [u for u in world.units(RAW_BARS) if u.last_outcome == "no_defensible_symbol"]

    # Gap 2: the renamed security kept its 13(f) CUSIP mapping (it was dropped as a "reuse").
    assert s.query(SecurityIdentifierMapping).filter_by(security_id=mvrs, id_type="cusip",
                                                        source="sec_13f_list").count() == 1

    # Gap 3: candidates from the current ticker file (a prefilter), links from the cover pages.
    (cand,) = world.units(CIK_CANDIDATES)
    assert json.loads(cand.evidence)["candidates"] == {CIK_LIVE: [live], CIK_MVRS: [mvrs]}
    links = sorted((r.cik, r.security_id, r.confidence, r.observed_on, r.known_at, r.reference)
                   for r in s.query(CikSecurityLink))
    assert links == [
        # observed on the filing date, known when the fails-to-deliver file that validates the ticker was public
        (CIK_LIVE, live, "strong", date(2021, 11, 5), date(2021, 12, 5), LIVE_Q),
        (CIK_LIVE, live, "strong", date(2022, 2, 11), date(2022, 3, 5), LIVE_K),
        (CIK_MVRS, mvrs, "strong", date(2021, 11, 8), date(2021, 12, 5), MVRS_Q)]
    # the 8-K (2021-12-20) falls in no validated ticker window and the 2018 10-K predates tagged cover
    # pages: neither is downloaded. The 10-Q's instance name came from its primary document.
    assert not [c for c in world.sec.calls if LIVE_8K.replace("-", "") in c or "9990000081180000" in c]
    assert not [c for c in world.sec.calls if filing_index_url(CIK_LIVE, LIVE_Q) == c]
    cover = {u.unit_key.split(":")[1]: u for u in world.units(COVER_LINKS)}
    assert {k: u.last_outcome for k, u in cover.items()} == {CIK_LIVE: "linked", CIK_MVRS: "linked"}

    # ... and sector_sic gives both a point-in-time SIC history.
    hist = sorted((h.security_id, h.accession, h.sic, h.effective_from, h.known_at)
                  for h in s.query(SecuritySicHistory))
    assert hist == [
        (live, LIVE_Q, "2834", date(2021, 11, 5), datetime(2021, 12, 5, 21, 0)),     # link known 16:00 ET
        # the 10-K is covered by the November link already (400-day window): known at its acceptance
        (live, LIVE_K, "2834", date(2022, 2, 11), datetime(2022, 2, 11, 21, 5)),
        (mvrs, MVRS_Q, "7370", date(2021, 11, 8), datetime(2021, 12, 5, 21, 0))]
    reader = SectorReader(s)
    assert reader.sector_as_of(live, date(2021, 12, 10), datetime(2021, 12, 6)).sector == "health_care"
    early = reader.sector_as_of(live, date(2021, 11, 20), datetime(2021, 11, 20))
    assert early.sector == "unknown" and early.reason == "no_sic_history"     # the link was not known yet
    s.close()

    # A finished plan costs nothing on a re-run.
    calls = world.calls()
    again = world.job().run()
    assert world.calls() == calls and again.units_attempted == 0 and again.refused == {}


def test_a_wrong_candidate_from_the_current_ticker_file_links_nothing(tmp_path):
    """Today the symbol LIVE is listed under another CIK as well: its cover page states LIVE on a
    date no validated row of ours covers, so it is not even read; the true issuer still links."""
    routes = {**list_routes(), **ftd_routes(), **edgar_routes()}
    other = "9990000099"
    routes[TICKERS_URL] = company_tickers_exchange([(int(CIK_LIVE), "LIVE PHARMA INC", "LIVE", "NYSE"),
                                                    (int(other), "LIVE NEW CO", "LIVE", "NYSE")])
    routes[f"https://data.sec.gov/submissions/CIK{other}.json"] = submissions_json(
        other, [("10-K", "2022-01-20", "9990000099-22-000001", "")])
    w = World(tmp_path, routes=routes)
    assert w.job().run().refused == {}
    s = w.factory()
    assert {r.cik for r in s.query(CikSecurityLink)} == {CIK_LIVE}
    cover = {u.unit_key.split(":")[1]: u.last_outcome for u in w.units(COVER_LINKS)}
    assert cover[other] == "no_eligible_filing"
    assert not [c for c in w.sec.calls if "9990000099220000" in c]
    s.close()
    w.engine.dispose()


def test_the_new_stages_refuse_before_any_request_when_the_user_agent_has_no_contact(tmp_path):
    w = World(tmp_path)
    w.job().run(stages=STAGE_ORDER[:STAGE_ORDER.index(CIK_CANDIDATES)])
    before = len(w.sec.calls)
    w.ctx.sec = SECDownloader("QuantTradeAI research@example.com", None, fetch=w.sec)
    report = w.job().run(stages=[CIK_CANDIDATES])
    assert CIK_CANDIDATES in report.refused and "placeholder" in report.refused[CIK_CANDIDATES]
    assert len(w.sec.calls) == before
    w.engine.dispose()


def test_sector_sic_waits_for_the_cover_links(tmp_path):
    w = World(tmp_path)
    w.job().run(stages=STAGE_ORDER[:STAGE_ORDER.index(CIK_CANDIDATES)])
    s = w.factory()
    plan = PlanStore(s, w.cfg.plan_id)
    stages = build_stages(w.ctx)
    plan.add_units(stages[CIK_CANDIDATES].plan(s, plan))
    s.commit()
    msg = stages[SECTOR].prerequisite(s, plan)
    assert msg and CIK_CANDIDATES in msg
    s.close()
    w.engine.dispose()


def test_status_estimates_the_new_stages_at_the_sec_rate(world):
    world.job().run(stages=STAGE_ORDER[:STAGE_ORDER.index(FTD_TICKERS)])
    s = world.factory()
    plan = PlanStore(s, world.cfg.plan_id)
    stages = build_stages(world.ctx)
    plan.add_units(stages[FTD_TICKERS].plan(s, plan))
    s.commit()
    st = {x["stage"]: x for x in build_status(plan, world.cfg, stages)["stages"]}
    n = st[FTD_TICKERS]["outstanding"]
    assert n == 12            # 2021-10a .. 2022-03b: one file per half month, whatever the number of securities
    assert st[FTD_TICKERS]["estimated_remaining_calls"] == n
    assert st[COVER_LINKS]["configured_calls_per_minute"] == st[CIK_CANDIDATES]["configured_calls_per_minute"] == 420
    s.close()


# ---------------------------------------------------------------------------
# Gap 2: the 13(f) rename (regression)
# ---------------------------------------------------------------------------

def test_a_rename_with_no_common_word_keeps_its_13f_cusip_mapping_across_the_pdf_and_txt_eras(tmp_path):
    """The real layout of the FB -> META case: listed (with a listed option, so option rows follow)
    in the PDF era as one name, then in the TXT era under a name sharing no word. The CUSIP is on
    every list in between. Before the fix the 13(f) history flagged ``possible_cusip_reuse`` and the
    registry dropped the record; a CUSIP that left the lists and came back under a new name stays held."""
    pytest.importorskip("pdfplumber")
    fbk, gone = MVRS, fk.cusip("99070030")
    pdf_rows = [(fbk, "FACEBOOK FIXTURE INC", "CL A", "", True),
                (fbk[:6] + "90" + fbk[8], "FACEBOOK FIXTURE INC", "CALL"),
                (fbk[:6] + "95" + fbk[8], "FACEBOOK FIXTURE INC", "PUT"),
                (gone, "OLD WIDGET MINES CORP", "COM", "DELETED")]
    txt_q4 = [(fbk, "METAVERSE PLATFORMS INC", "CL A", "", True),
              (fbk[:6] + "90" + fbk[8], "METAVERSE PLATFORMS INC", "CALL"),
              (fbk[:6] + "95" + fbk[8], "METAVERSE PLATFORMS INC", "PUT")]
    txt_q1 = txt_q4 + [(gone, "BRIGHT NEW SOFTWARE INC", "COM", "ADDED")]
    links = [("/files/investment/13flist2019q4.pdf", "PDF"), ("/files/investment/13flist2020q1.txt", "TXT"),
             ("/files/investment/13flist2020q2.txt", "TXT")]
    sec = fk.FakeSEC({L.INDEX_URL: fk.index_html(links),
                      SEC + "/files/investment/13flist2019q4.pdf": fk.pdf_list(pdf_rows, 2019, 4, "1/3/2020"),
                      SEC + "/files/investment/13flist2020q1.txt": fk.txt_list(txt_q4),
                      SEC + "/files/investment/13flist2020q2.txt": fk.txt_list(txt_q1)})
    provider = L.SEC13FListProvider(downloader=SECDownloader(UA, str(tmp_path / "raw"), fetch=sec),
                                    run_date_from_pdf=False)
    frames = [provider.fetch_list(q) for q in ("2019q4", "2020q1", "2020q2")]
    assert [set(f.loc[f["cusip"] == fbk, "issuer_name"]) for f in frames] == [
        {"FACEBOOK FIXTURE INC"}, {"METAVERSE PLATFORMS INC"}, {"METAVERSE PLATFORMS INC"}]
    hist = cusip_history(pd.concat(frames, ignore_index=True)).set_index("cusip")
    assert hist.loc[fbk, "history_flags"] == "issuer_name_changed;issuer_renamed_unrelated_words"
    assert "possible_cusip_reuse" in hist.loc[gone, "history_flags"]          # deleted, then a new name: held

    records = rec.mapping_records_from_13f_list(hist.reset_index())
    rows, skipped = mappings_from_discovery_records(records, security_classes=("equity", "adr", "fund", "other"))
    assert {why for r, why in skipped if r.id_value == gone} == {"flagged possible_cusip_reuse: needs review"}
    assert [(m.id_type, m.value, m.valid_from) for m in rows if m.value == fbk] == [
        (IdentifierType.CUSIP, fbk, date(2019, 12, 15))]

    engine = create_engine(f"sqlite:///{tmp_path}/r.db")
    create_research_schema(engine, production="", out=lambda _l: None)
    s = ResearchSessionFactory(engine)()
    SecurityRegistry(s).ingest(rows)
    res = SecurityRegistry(s).resolve(IdentifierType.CUSIP, fbk, date(2020, 6, 1))
    assert res.resolved and s.query(SecurityIdentifierMapping).filter_by(
        value=fbk, source="sec_13f_list").count() == 1
    s.close()
    engine.dispose()


# ---------------------------------------------------------------------------
# Rules, one at a time
# ---------------------------------------------------------------------------

@pytest.fixture
def reg(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/r.db")
    create_research_schema(engine, production="", out=lambda _l: None)
    s = ResearchSessionFactory(engine)()
    yield s
    s.close()
    engine.dispose()


def _security(s, base8, cusip_source="sec_13f_list", tickers=()):
    c = fk.cusip(base8)
    rows = [IdentifierMapping(f"cusip:{c}", IdentifierType.CUSIP, c, date(2019, 1, 1), cusip_source,
                              ValidationStatus.VALIDATED, date(2019, 1, 1))]
    rows += [IdentifierMapping(f"cusip:{c}", IdentifierType.TICKER, t, known, src, status, a, b)
             for t, a, b, known, src, status in tickers]
    rep = SecurityRegistry(s).ingest(rows)
    return dict(rep.created + rep.attached)[f"cusip:{c}"], c


def test_the_fails_to_deliver_scope_is_every_security_of_the_plan(reg):
    a, ca = _security(reg, "99071010")
    b, cb = _security(reg, "99071020", cusip_source="openfigi")
    assert ftd_scope(reg) == {ca: a, cb: b}
    assert ftd_scope(reg, only=(cb,)) == {cb: b}


def test_a_live_security_with_only_ftd_tickers_gets_a_validated_symbol_for_every_segment(reg, tmp_path):
    V = ValidationStatus.VALIDATED
    sid, _ = _security(reg, "99072010", tickers=[("JJJ", date(2021, 3, 1), date(2021, 3, 12), date(2021, 4, 5),
                                                  "sec_ftd", V),
                                                 ("JJJ", date(2022, 6, 1), date(2022, 6, 14), date(2022, 7, 5),
                                                  "sec_ftd", V)])
    choice = choose_request_symbols(reg, as_of=TODAY)[sid]
    assert (choice.symbol, choice.asof, choice.basis) == ("JJJ", "2022-06-14", "validated_ticker")
    ctx = BackfillContext(cfg=BackfillConfig(start_date=date(2021, 1, 4), end_date=date(2022, 12, 30)),
                          today=lambda: TODAY)
    plan = PlanStore(reg, "p")
    plan.set_control("raw_bars_segments:p", json.dumps([["2021-01-04", "2021-12-31"], ["2022-01-03", "2022-12-30"]]))
    units = [u for u in RawBarsStage(ctx).plan(reg, plan) if u.security_id == sid]
    assert [(u.start_date, u.payload["symbol"], u.payload["basis"]) for u in units] == [
        (date(2021, 1, 4), "JJJ", "validated_ticker"), (date(2022, 1, 3), "JJJ", "validated_ticker")]


def test_ftd_units_are_one_per_file_and_estimate_one_request_each(reg):
    _security(reg, "99073010")
    ctx = BackfillContext(cfg=BackfillConfig(start_date=date(2016, 1, 4), end_date=date(2026, 11, 30)),
                          lists=None, sec=object(), today=lambda: TODAY)
    stage = FtdTickersStage(ctx)
    stage._candidates = {}                      # no ended security: the plan's bar range alone
    specs = stage.plan(reg, PlanStore(reg, "p"))
    # 2016-01a .. 2026-10b (2026-11a is not due on 2026-12-03): 260 files for any number of securities
    assert len(specs) == 260 and specs[0].unit_key == "ftd:all:201601a" and specs[-1].unit_key == "ftd:all:202610b"
    assert stage.estimate_calls(len(specs)) == 260.0


def test_candidates_come_from_current_tickers_and_existing_links_but_are_only_candidates(reg):
    V, U = ValidationStatus.VALIDATED, ValidationStatus.UNVALIDATED
    a, _ = _security(reg, "99074010", tickers=[("BRK.B", date(2021, 1, 4), date(2021, 1, 8), date(2021, 2, 5),
                                                "sec_ftd", V)])
    b, _ = _security(reg, "99074020", tickers=[("NEWT", date(2022, 5, 2), date(2022, 5, 2), date(2022, 5, 2),
                                                "openfigi", U)])
    c, _ = _security(reg, "99074030")
    rows = [CurrentTickerRow("0000000111", "X", "BRK-B", "NYSE", pd.Timestamp(TODAY), pd.Timestamp(TODAY)),
            CurrentTickerRow("0000000222", "Y", "NEWT", "Nasdaq", pd.Timestamp(TODAY), pd.Timestamp(TODAY))]
    assert candidate_ciks(reg, [a, b, c], rows) == {"0000000111": [a], "0000000222": [b]}
    assert not reg.query(CikSecurityLink).count()                     # nothing is linked by a candidate


def test_cover_filings_skip_non_xbrl_rows_and_the_pick_keeps_links_within_the_spacing():
    block = {"form": ["10-K", "4", "10-Q", "8-K"], "filingDate": ["2022-02-11", "2022-02-12", "2021-11-05", "2021-01-02"],
             "accessionNumber": ["k", "f4", "q", "e"], "primaryDocument": ["k.htm", "", "q.htm", ""],
             "isInlineXBRL": [1, 0, 1, 0], "isXBRL": [1, 0, 1, 0]}
    rows = cover_filings_in(block)
    assert [(r.form, r.accession, r.inline_xbrl, r.xbrl) for r in rows] == [
        ("10-K", "k", True, True), ("10-Q", "q", True, True), ("8-K", "e", False, False)]

    def f(acc, d):
        return CoverFiling("10-Q", d, acc)
    elig = [f("a", date(2020, 1, 10)), f("b", date(2020, 5, 1)), f("c", date(2020, 11, 1)),
            f("d", date(2021, 3, 1)), f("e", date(2022, 9, 1))]
    assert next_pick(elig, set(), None, 365).accession == "a"                    # the earliest first
    assert next_pick(elig, {"a"}, date(2020, 1, 10), 365).accession == "c"       # latest within a year
    assert next_pick(elig, {"a", "c"}, date(2020, 1, 10), 365).accession == "b"  # c gave no link: fall back
    assert next_pick(elig, {"a", "b", "c", "d"}, date(2021, 3, 1), 365).accession == "e"   # after a gap
    assert next_pick(elig, set("abcde"), date(2022, 9, 1), 365) is None


def test_the_cover_link_settings_are_read_and_bounded():
    cfg = load_config({"RESEARCH_BACKFILL_COVER_LINKS": "0", "RESEARCH_BACKFILL_COVER_LINK_SPACING_DAYS": "180",
                       "RESEARCH_BACKFILL_COVER_LINK_MAX_READS": "5"})
    assert (cfg.cover_links, cfg.cover_link_spacing_days, cfg.cover_link_max_reads) == (False, 180, 5)
    assert not {CIK_CANDIDATES, COVER_LINKS} & set(build_stages(BackfillContext(cfg=cfg, sec=object())))
    assert {CIK_CANDIDATES, COVER_LINKS} <= set(build_stages(BackfillContext(cfg=load_config({}), sec=object())))
    with pytest.raises(BackfillConfigError):
        load_config({"RESEARCH_BACKFILL_COVER_LINK_SPACING_DAYS": "500"})
    assert STAGE_ORDER.index(REGISTRY) < STAGE_ORDER.index(FTD_TICKERS) < STAGE_ORDER.index(CIK_CANDIDATES) \
        < STAGE_ORDER.index(COVER_LINKS) < STAGE_ORDER.index(SECTOR) == len(STAGE_ORDER) - 1
