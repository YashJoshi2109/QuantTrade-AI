"""Delisting evidence in the backfill: an ended security gets a status, a validated historical
ticker and bars from the pipeline itself, so survivorship gate G03 can pass with no status
inserted by hand.

Everything is invented and offline: CUSIPs use issuer numbers 990xxx / 00x00x, CIKs are above
any assigned one, prices are a straight line. SEC answers come from ``identifier_fakes.FakeSEC``
in the real file shapes (TXT 13(f) list, fails-to-deliver zip, EDGAR form index, Form 25-NSE
submission, submissions JSON, filing index, cover-page XBRL instance); Alpaca from ``alpaca_fake``.

The world (2019-2020):

    ALPHA  ALPHA WIDGETS INC, on every 13(f) list, trades throughout
    BETA   BETA HOLDINGS CORP, DELETED from the 2020q1 list. An exchange 25-NSE filed 2020-02-26
           (12d2-2(a)(3), cash 12.00 per share, removal "at the opening of business on March 9,
           2020"). Its last bar is 2020-03-06. From 2020-06-01 the symbol BETA belongs to another
           company (NEWBETA), so asking Alpaca for "BETA" today returns the wrong history.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pandas as pd
import pytest
from sqlalchemy import create_engine

import identifier_fakes as fk
from alpaca_fake import Company, FakeAlpaca, make_http, now_fn
from evidence_fakes import company_tickers_exchange, cover_instance, form25_nse, nyse_style_notice, submissions_json
from app.models.security_master import (RawPriceBar, SecurityIdentifierMapping, SecurityReviewFlag,
                                        SecurityStatusEvidence)
from data.backfill.config import BackfillConfig, load_config
from data.backfill.delisting import (DELISTING, FORM25_INDEX, FTD_TICKERS, TERMINAL, cover_filings,
                                     ftd_ticker_observations, half_month_keys, record_ticker_conflicts)
from data.backfill.job import BackfillJob
from data.backfill.models import DONE, PARKED, BackfillUnit
from data.backfill.stages import RAW_BARS, BackfillContext, build_stages, choose_request_symbols
from data.config import FreeDataConfig
from data.ingestion import security_lists as sl
from data.providers.identifiers import openfigi as of
from data.providers.identifiers import sec_13f_list as L
from data.providers.identifiers.sec_download import SECDownloader
from data.providers.identifiers.sec_form25 import form25_effective_date, form25_known_at, parse_form25_submission
from data.providers.identifiers.sec_ftd import FtdRef, parse_ftd_zip, symbol_observations
from data.providers.ohlcv.alpaca import AlpacaRawProvider
from data.research_db.schema import create_research_schema
from data.research_db.session import ResearchSessionFactory
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.registry import SecurityRegistry
from data.security_master.status import HistoryStatus, StatusEvidence, StatusStore, TerminalReturnBasis
from test_openfigi_provider import FakeSession, row

TODAY = date(2026, 12, 3)
FETCHED = datetime(2020, 5, 1, 12, 0, tzinfo=timezone.utc)
ALPHA, BETA = fk.ALPHA, fk.BETA
NEWBETA = fk.cusip("00900X10")
CIK_BETA, CIK_OTHER, EXCH_CIK = "9990000021", "9990000077", "9990000901"
F25_ACC = "9990000901-20-000001"
TENQ_ACC = "9990000021-19-000003"
UA = "Backfill Tests tests@quanttrade.test"
SEC = "https://www.sec.gov"


# ---------------------------------------------------------------------------
# SEC files of the world
# ---------------------------------------------------------------------------

def list_routes():
    q3 = [(ALPHA, "ALPHA WIDGETS INC", "COM"), (BETA, "BETA HOLDINGS CORP", "COM")]
    q1 = [(ALPHA, "ALPHA WIDGETS INC", "COM"), (BETA, "BETA HOLDINGS CORP", "COM", "DELETED")]
    links = [(f"/files/investment/13flist{q}.txt", "TXT") for q in ("2019q3", "2019q4", "2020q1")]
    return {L.INDEX_URL: fk.index_html(links),
            SEC + "/files/investment/13flist2019q3.txt": fk.txt_list(q3),
            # never byte-identical to another quarter (a shared TXT is refused): one listed-option row more
            SEC + "/files/investment/13flist2019q4.txt": fk.txt_list(q3 + [(ALPHA[:6] + "90" + ALPHA[8],
                                                                           "ALPHA WIDGETS INC", "CALL")]),
            SEC + "/files/investment/13flist2020q1.txt": fk.txt_list(q1)}


def ftd_line(day: str, cusip: str, symbol: str, name: str, price: str = "10.00") -> str:
    return f"{day}|{cusip}|{symbol}|1500|{name}|{price}"


def ftd_routes(beta_symbol_nov: str = "BETA"):
    from data.providers.identifiers.sec_ftd import PAGE_URL

    files = {
        "201911a": ((2019, 11, 29), [ftd_line("20191101", BETA, beta_symbol_nov, "BETA HOLDINGS CORP"),
                                     ftd_line("20191114", BETA, beta_symbol_nov, "BETA HOLDINGS CORP"),
                                     ftd_line("20191104", ALPHA, "ALPH", "ALPHA WIDGETS INC")]),
        "202002b": ((2020, 3, 13), [ftd_line("20200218", BETA, "BETA", "BETA HOLDINGS CORP"),
                                    ftd_line("20200228", BETA, "BETA", "BETA HOLDINGS CORP")]),
        "202006a": ((2020, 6, 30), [ftd_line("20200605", NEWBETA, "BETA", "NEWBETA INC")]),   # the reused symbol
        "202101a": ((2021, 1, 29), []),
    }
    page = "".join(f'<a href="/files/data/fails-deliver-data/cnsfails{k}.zip">{k}</a>' for k in files).encode()
    routes = {PAGE_URL: b"<html><body>" + page + b"</body></html>"}
    for k, (stamp, lines) in files.items():
        url = f"{SEC}/files/data/fails-deliver-data/cnsfails{k}.zip"
        routes[url] = fk.ftd_zip({f"cnsfails{k}.txt": (stamp, lines)})
    return routes


def form_index(rows):
    head = f"{'Form Type':<12}  {'Company Name':<60}  {'CIK':<10}  Date Filed  File Name\n"
    head += "-" * 140 + "\n"
    return (head + "".join(f"{f:<12}  {n:<60}  {c:<10}  {d}  {fn}\n" for f, n, c, d, fn in rows)).encode("latin-1")


def form25_routes(cover_filed: str = "2019-11-05", cash: bool = True):
    from data.providers.identifiers.sec_delisting import form_index_url
    from data.providers.identifiers.sec_issuer_facts import filing_index_url, instance_url

    routes = {}
    for y, q in [(2019, 1), (2019, 2), (2019, 3), (2019, 4), (2020, 2), (2020, 3), (2020, 4)]:
        routes[form_index_url(y, q)] = form_index([])
    routes[form_index_url(2020, 1)] = form_index([
        ("25-NSE", "BETA HOLDINGS CORP", CIK_BETA, "2020-02-26", f"edgar/data/{CIK_BETA}/{F25_ACC}.txt"),
        ("25-NSE", "FIXTURE STOCK EXCHANGE LLC", EXCH_CIK, "2020-02-26", f"edgar/data/{EXCH_CIK}/{F25_ACC}.txt"),
        ("25-NSE", "UNRELATED THINGS INC", CIK_OTHER, "2020-03-02", f"edgar/data/{CIK_OTHER}/9990000901-20-000002.txt"),
    ])
    terms = "Each share of Beta Holdings Corp Common Stock was converted into USD 12.00 in cash." if cash else ""
    routes[f"{SEC}/Archives/edgar/data/{CIK_BETA}/{F25_ACC}.txt"] = form25_nse(
        accession=F25_ACC, filed="2020-02-26", cik=CIK_BETA, name="BETA HOLDINGS CORP", class_text="Common Stock",
        provision="(a)(3)", notice=nyse_style_notice(
            removal="March 9, 2020", provision="(a)(3)", terms=terms,
            sentence="the instruments representing the securities comprising the entire class of this security "
                     "came to evidence, by operation of law or otherwise, other securities in substitution therefor"))
    routes[f"https://data.sec.gov/submissions/CIK{CIK_BETA}.json"] = submissions_json(
        CIK_BETA, [("10-Q", cover_filed, TENQ_ACC, ""), ("10-K", "2019-03-01", "9990000021-19-000001", "")])
    routes[filing_index_url(CIK_BETA, TENQ_ACC)] = json.dumps(
        {"directory": {"item": [{"name": "beta-20190930.htm"}, {"name": "beta-20190930_htm.xml"}]}}).encode()
    routes[instance_url(CIK_BETA, TENQ_ACC, "beta-20190930_htm.xml")] = cover_instance(
        CIK_BETA, "BETA HOLDINGS CORP", [("Common Stock, $0.01 par value", "BETA", "NYSE")], doc_type="10-Q")
    # SEC's current ticker file (cik_candidates): today the symbol BETA belongs to the other company.
    routes["https://www.sec.gov/files/company_tickers_exchange.json"] = company_tickers_exchange(
        [(int(CIK_OTHER), "NEWBETA INC", "BETA", "NYSE")])
    # that candidate's filings all come after the plan: nothing to read, nothing linked
    routes[f"https://data.sec.gov/submissions/CIK{CIK_OTHER}.json"] = submissions_json(
        CIK_OTHER, [("10-K", "2021-03-01", "9990000077-21-000001", "")])
    return routes


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------

class World:
    def __init__(self, tmp_path, *, cover_filed="2019-11-05", beta_symbol_nov="BETA", cash=True, **cfg_kw):
        data = tmp_path / "vendor"                       # RESEARCH_BACKFILL_DATA_DIR stand-in, outside the repo
        free = FreeDataConfig(raw_sec_13f_lists=str(data / "raw/sec/13f_lists"), raw_openfigi=str(data / "raw/figi"),
                              security_lists_dir=str(data / "processed"))
        self.sec = fk.FakeSEC({**list_routes(), **ftd_routes(beta_symbol_nov), **form25_routes(cover_filed, cash)})
        lists_provider = L.SEC13FListProvider(downloader=SECDownloader(UA, free.raw_sec_13f_lists, fetch=self.sec))
        self.figi_session = FakeSession({ALPHA: {"data": [row("BBG000000001", "ALPH")]},
                                         BETA: {"data": [row("BBG000000002", "BETA", name="BETA HOLDINGS CORP")]}})
        figi = of.OpenFIGIProvider(cache_dir=free.raw_openfigi, api_key="", session=self.figi_session,
                                   now=lambda: FETCHED, sleep=lambda s: None)
        self.lists = sl.SecurityListIngestion(free, lists_provider, figi)
        self.alpaca = FakeAlpaca([
            Company([("ALPH", None, None)], date(2019, 1, 2), date(2026, 12, 2)),
            Company([("BETA", None, date(2020, 3, 6))], date(2019, 1, 2), date(2020, 3, 6), base=11.0),
            Company([("BETA", date(2020, 6, 1), None)], date(2020, 6, 1), date(2026, 12, 2), base=50.0),
        ])
        self.http = make_http(self.alpaca)
        cfg = dict(sec_first_quarter="2019q3", sec_last_quarter="2020q1", start_date=date(2019, 10, 1),
                   end_date=date(2020, 4, 30), write_pause_ms=0)
        cfg.update(cfg_kw)
        self.cfg = BackfillConfig(**cfg)
        self.ctx = BackfillContext(cfg=self.cfg, lists=self.lists, alpaca_http=self.http,
                                   alpaca_provider=AlpacaRawProvider(self.http, feed="sip", now=now_fn),
                                   sec=SECDownloader(UA, str(data / "raw/sec/evidence"), fetch=self.sec),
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


def zone06(session, *, start=date(2019, 12, 2), end=date(2020, 4, 1)):
    """Pin a snapshot of every security with bars and build the zone 06 dataset over it."""
    from ml.governance import gates
    from ml.pit_dataset.adapter import build_dataset
    from ml.pit_dataset.config import DatasetConfig, LabelConfig, UniverseConfig
    from ml.pit_dataset.integrity import evaluate_dataset_integrity, gate_evidence
    from data.security_master.market_data import PointInTimeMarketData
    from data.security_master.snapshot import SnapshotStore, UniverseDefinition

    source = "alpaca:sip:raw"
    ids = tuple(sid for (sid,) in session.query(RawPriceBar.security_id).filter(RawPriceBar.source == source)
                .distinct().order_by(RawPriceBar.security_id))
    from app.models.pit_data import CoverageInterval
    from sqlalchemy import func

    knowledge = session.query(func.max(CoverageInterval.known_at)).scalar()
    snap = SnapshotStore(session).create(knowledge_date=knowledge, price_source=source,
                                         universe=UniverseDefinition("backfilled", ids))
    md = PointInTimeMarketData(session, snap)
    cfg = DatasetConfig(universe=UniverseConfig(min_history_sessions=20), label=LabelConfig(horizon_sessions=5))
    ds = build_dataset(md, md.calendar.sessions(start, end)[::3], config=cfg)
    integrity = evaluate_dataset_integrity(ds, ds.manifest, md)
    report = gates.evaluate(gate_evidence(ds, md))
    g03 = next(g for g in report["gates"] if g["id"] == "G03_survivorship_bias_control")
    return ds, integrity, g03


# ---------------------------------------------------------------------------
# End to end: evidence -> registry -> bars -> zone 06 -> G03
# ---------------------------------------------------------------------------

def test_an_ended_security_flows_from_evidence_to_bars_to_zone06_and_g03_passes(world):
    report = world.job().run()
    assert report.refused == {} and report.stopped == "complete", report.refused

    # Validated, effective-dated tickers from the fails-to-deliver files; the reused symbol is not BETA's.
    s = world.factory()
    beta, alpha = world.sid(s, BETA), world.sid(s, ALPHA)
    windows = sorted((m.valid_from, m.valid_to, m.known_at) for m in s.query(SecurityIdentifierMapping)
                     .filter_by(security_id=beta, id_type="ticker", source="sec_ftd", validation_status="validated"))
    assert windows == [(date(2019, 11, 1), date(2019, 11, 14), date(2019, 12, 5)),
                       (date(2020, 2, 18), date(2020, 2, 28), date(2020, 3, 20))]
    # ALPHA is still listed: its fails-to-deliver row validates its ticker too (every security of the plan)
    assert [(m.value, m.valid_from, m.valid_to) for m in s.query(SecurityIdentifierMapping)
            .filter_by(security_id=alpha, source="sec_ftd")] == [("ALPH", date(2019, 11, 4), date(2019, 11, 4))]
    ftd = {u.unit_key: u for u in world.units(FTD_TICKERS)}
    assert ftd["ftd:all:201911a"].last_outcome == "ingested" and ftd["ftd:all:201912a"].last_outcome == "no_file"
    assert json.loads(ftd["ftd:all:201911a"].evidence)["securities_in_plan"] == 2
    assert all(u.state == DONE for u in ftd.values())

    # Only the Form 25 of a company named like an ended security was fetched; the link is a cover page.
    idx = [u for u in world.units(FORM25_INDEX) if u.unit_key == "form25idx:2020q1"][0]
    cands = json.loads(idx.evidence)["candidates"]
    assert [(c["accession"], c["candidates"]) for c in cands] == [(F25_ACC, [beta])]
    assert not [c for c in world.sec.calls if "9990000901-20-000002" in c]
    (unit,) = world.units(DELISTING)
    ev = json.loads(unit.evidence)
    assert (unit.state, unit.last_outcome) == (DONE, "applied") and ev["applied"] == [beta]
    assert ev["effective_date"] == "2020-03-09" and ev["effective_basis"] == "stated_removal_date"
    assert ev["known_at"] == "2020-02-26"                     # accepted 09:15 ET, before the open
    assert ev["cover_filings"][0].startswith(f"10-Q {TENQ_ACC} 2019-11-05: 1 link(s)")

    # The lifecycle: delisted from the notice, then acquired with the cash terms; append-only, sourced.
    rows = s.query(SecurityStatusEvidence).filter_by(security_id=beta).order_by(SecurityStatusEvidence.id).all()
    assert [(r.status, r.evidence_date, r.effective_date) for r in rows] == [
        ("delisted", date(2020, 2, 26), date(2020, 3, 9)), ("acquired_merged", date(2020, 2, 26), date(2020, 3, 9))]
    assert rows[0].evidence_source == f"edgar_form25_body:25-NSE:{F25_ACC}" and not rows[0].failure_confirmed
    assert "12d2-2(a)(3)" in rows[0].note and "stated removal date" in rows[0].note
    assert all(r.evidence_source.split(":")[0] in ("edgar_form25_body", "terminal") for r in rows)
    st = StatusStore(s).status_as_of(beta, TODAY, price_source="alpaca:sip:raw")
    assert st.status is HistoryStatus.ACQUIRED_MERGED
    assert st.terminal.basis is TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE
    last_close = 11.0 + (date(2020, 3, 6) - date(2019, 1, 2)).days * 0.01
    assert st.terminal.value == pytest.approx(12.0 / round(last_close, 4) - 1)
    assert StatusStore(s).status_as_of(beta, date(2020, 2, 25)).status is HistoryStatus.UNRESOLVED

    # Bars under the historical ticker, as of its last validated day, only for the active period.
    bars_units = {u.security_id: u for u in world.units(RAW_BARS)}
    p = json.loads(bars_units[beta].payload)
    assert (p["symbol"], p["asof"], p["basis"], p["request_end"]) == (
        "BETA", "2020-02-28", "validated_ticker_active_period", "2020-03-08")
    assert bars_units[beta].state == DONE and bars_units[beta].last_outcome == "stored"
    beta_calls = [c for c in world.alpaca.calls if c["path"] == "/v2/stocks/bars" and "BETA" in c["params"]["symbols"]]
    assert beta_calls and {c["params"].get("asof") for c in beta_calls} == {"2020-02-28"}
    dates = [d for (d,) in s.query(RawPriceBar.bar_date).filter_by(security_id=beta)]
    assert min(dates) == date(2019, 10, 1) and max(dates) == date(2020, 3, 6)     # never NEWBETA's prices
    (term,) = world.units(TERMINAL)
    assert term.security_id == beta and term.last_outcome == "applied"

    # Zone 06 over a snapshot of what the backfill stored; G03 passes without any hand-made status.
    ds, integrity, g03 = zone06(s)
    assert set(ds.table["security_id"]) == {alpha, beta}
    assert g03["status"] == "pass" and g03["evidence"]["n_delisted"] == 1, g03
    assert integrity.check("survivorship").status == "pass"
    assert integrity.check("terminal_outcomes_resolved").status == "pass"
    assert ds.table.loc[ds.table["security_id"] == beta, "label_includes_terminal"].any()
    s.close()

    # A finished plan costs nothing on a re-run.
    calls = world.calls()
    again = world.job().run()
    assert world.calls() == calls and again.units_attempted == 0 and again.refused == {}


def test_a_notice_whose_issuer_cannot_be_linked_is_parked_and_nothing_is_guessed(tmp_path):
    """The 10-Q is filed on a day no fails-to-deliver row shows BETA: the cover page's ticker
    resolves to no validated mapping, the link is weak, the notice is parked, no status is
    written, and G03 fails honestly."""
    w = World(tmp_path, cover_filed="2019-12-20")
    report = w.job().run()
    assert report.refused == {}
    (unit,) = w.units(DELISTING)
    assert (unit.state, unit.last_outcome) == (PARKED, "unresolved_link")
    assert "no_linked_security_of_named_class" in unit.last_detail or "no_link" in unit.last_detail
    s = w.factory()
    beta = w.sid(s, BETA)
    assert s.query(SecurityStatusEvidence).filter_by(security_id=beta).count() == 0
    # The validated ticker still gets BETA's bars (no delisting cap), as of its last validated day.
    p = json.loads({u.security_id: u for u in w.units(RAW_BARS)}[beta].payload)
    assert (p["symbol"], p["asof"], p["basis"]) == ("BETA", "2020-02-28", "validated_ticker")
    assert "request_end" not in p
    _, integrity, g03 = zone06(s)
    assert g03["status"] == "fail" and "survivor-biased" in g03["reason"]
    s.close()
    w.engine.dispose()


def test_the_stages_refuse_before_any_request_when_the_sec_user_agent_has_no_contact(tmp_path):
    w = World(tmp_path)
    w.job().run(stages=["sec_13f_lists", "openfigi", "registry"])
    before = len(w.sec.calls)
    w.ctx.sec = SECDownloader("QuantTradeAI research@example.com", None, fetch=w.sec)
    report = w.job().run(stages=[FTD_TICKERS])
    assert FTD_TICKERS in report.refused and "placeholder" in report.refused[FTD_TICKERS]
    assert len(w.sec.calls) == before
    w.engine.dispose()


def test_only_cusips_restricts_the_ended_securities(tmp_path):
    w = World(tmp_path, only_cusips=(ALPHA,))
    w.job().run()
    # no ended security in the plan: no Form 25 work at all
    assert w.units(FORM25_INDEX) == [] and w.units(DELISTING) == []
    assert not [c for c in w.sec.calls if "full-index" in c]
    # the fails-to-deliver files are still read, for the live security only (the plan's bar range)
    ftd = [u for u in w.units(FTD_TICKERS) if u.last_outcome == "ingested"]
    assert ftd and {json.loads(u.evidence)["securities_in_plan"] for u in ftd} == {1}
    s = w.factory()
    assert {sid for (sid,) in s.query(SecurityIdentifierMapping.security_id).filter_by(source="sec_ftd")} == {
        w.sid(s, ALPHA)}
    s.close()
    w.engine.dispose()


# ---------------------------------------------------------------------------
# Rules, one at a time
# ---------------------------------------------------------------------------

def test_form25_known_at_is_the_acceptance_time_and_the_removal_is_effective_ten_days_after_filing():
    filed = pd.Timestamp("2020-02-26")
    assert form25_known_at(pd.Timestamp("2020-02-26 09:30:00"), filed) == pd.Timestamp("2020-02-26")
    assert form25_known_at(pd.Timestamp("2020-02-26 09:30:01"), filed) == pd.Timestamp("2020-02-27")
    assert form25_known_at(pd.Timestamp("2020-02-26 17:45:00"), filed) == pd.Timestamp("2020-02-27")
    assert form25_known_at(None, filed) == pd.Timestamp("2020-02-27")          # no acceptance time: filed + 1
    stated = parse_form25_submission(form25_routes()[f"{SEC}/Archives/edgar/data/{CIK_BETA}/{F25_ACC}.txt"])
    assert form25_effective_date(stated) == (pd.Timestamp("2020-03-09"), "stated_removal_date")
    silent = parse_form25_submission(form25_nse(
        accession="a-2", filed="2020-02-26", cik=CIK_BETA, name="BETA HOLDINGS CORP", class_text="Common Stock",
        provision="(b)", notice=""))
    assert silent.removal_date is None
    assert form25_effective_date(silent) == (pd.Timestamp("2020-03-07"), "filing_date_plus_10_days")


def test_fails_to_deliver_rows_are_kept_only_when_the_file_does_not_contradict_them():
    other, two = fk.cusip("00800H10"), fk.cusip("00810J10")
    lines = [ftd_line("20191101", BETA, "BETA", "B"), ftd_line("20191114", BETA, "BETA", "B"),
             ftd_line("20191105", other, "BETA", "O"),                               # same symbol, other CUSIP
             ftd_line("20191104", two, "TWO", "T"), ftd_line("20191108", two, "TWO", "T"),   # one CUSIP, two
             ftd_line("20191106", two, "TWOX", "T"),                                         # symbols at once
             ftd_line("20191104", fk.BAD, "BAD", "X"),                                       # bad check digit
             ftd_line("20191104", fk.ALPHA, "ALPH", "A")]                                    # not an ended security
    rows, newest = parse_ftd_zip(fk.ftd_zip({"f.txt": ((2019, 11, 29), lines)}))
    obs = symbol_observations(rows, FtdRef("201911a", "u", pd.Timestamp("2019-11-30")), newest)
    kept, skipped = ftd_ticker_observations(obs, {BETA: "S1", two: "S2", fk.BAD: "S3"})
    assert kept == []
    assert dict(skipped) == {"ticker_shared_in_file": 1, "cusip_two_symbols_in_file": 2,
                             f"cusip_{obs.loc[obs['cusip'] == fk.BAD, 'cusip_check'].iloc[0]}": 1}
    clean = obs[obs["cusip"] == BETA]
    kept, skipped = ftd_ticker_observations(clean, {BETA: "S1"})
    assert [(r["symbol"], r["first_settlement_date"].date(), r["last_settlement_date"].date()) for r in kept] == [
        ("BETA", date(2019, 11, 1), date(2019, 11, 14))] and not skipped


def test_fails_to_deliver_placeholder_symbols_are_never_validated_tickers():
    # The real layout around a CUSIP change: the old CUSIP's symbol gets an XXXX suffix and the
    # new CUSIP trades as ZZZZ until it takes the symbol over.
    new = fk.cusip("00820K10")
    lines = [ftd_line("20191101", BETA, "BETA", "B"), ftd_line("20191108", BETA, "BETA", "B"),
             ftd_line("20191105", BETA, "BETAXXXX", "B"),            # inside BETA's window on the same CUSIP
             ftd_line("20191101", new, "BETAZZZZ", "N"), ftd_line("20191112", new, "BETA", "N")]
    rows, newest = parse_ftd_zip(fk.ftd_zip({"f.txt": ((2019, 11, 29), lines)}))
    obs = symbol_observations(rows, FtdRef("201911a", "u", pd.Timestamp("2019-11-30")), newest)
    kept, skipped = ftd_ticker_observations(obs, {BETA: "S1", new: "S2"})
    assert sorted((r["cusip"], r["symbol"]) for r in kept) == sorted([(BETA, "BETA"), (new, "BETA")])
    assert dict(skipped) == {"placeholder_symbol": 2}


@pytest.fixture
def reg(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/r.db")
    create_research_schema(engine, production="", out=lambda _l: None)
    s = ResearchSessionFactory(engine)()
    yield s
    s.close()
    engine.dispose()


def _security(s, base8, tickers=(), source="sec_ftd"):
    c = fk.cusip(base8)
    rows = [IdentifierMapping(f"cusip:{c}", IdentifierType.CUSIP, c, date(2019, 1, 1), "sec_13f_list",
                              ValidationStatus.VALIDATED, date(2019, 1, 1))]
    rows += [IdentifierMapping(f"cusip:{c}", IdentifierType.TICKER, t, known, source, ValidationStatus.VALIDATED, a, b)
             for t, a, b, known in tickers]
    rep = SecurityRegistry(s).ingest(rows)
    return dict(rep.created + rep.attached)[f"cusip:{c}"]


def _delisted(s, sid, effective, known=date(2020, 2, 27)):
    StatusStore(s).record(sid, StatusEvidence(HistoryStatus.DELISTED, "edgar_form25_body:25-NSE:x", known,
                                              effective_date=effective))


def test_the_symbol_rule_uses_a_validated_ticker_only_for_the_active_period(reg):
    s = reg
    ended = _security(s, "99050010", [("ENDD", date(2019, 11, 1), date(2019, 11, 14), date(2019, 12, 5)),
                                      ("ENDD", date(2020, 3, 2), date(2020, 3, 20), date(2020, 4, 5))])
    _delisted(s, ended, date(2020, 3, 9))
    late = _security(s, "99050020", [("LATE", date(2020, 4, 1), date(2020, 4, 14), date(2020, 5, 5))])
    _delisted(s, late, date(2020, 3, 9))
    a = _security(s, "99050030", [("SAME", date(2020, 1, 1), date(2020, 1, 31), date(2020, 2, 5))])
    b = _security(s, "99050040", [("SAME", date(2020, 1, 10), date(2020, 2, 10), date(2020, 2, 15))])
    listed = _security(s, "99050050", [("LIVE", date(2020, 1, 1), date(2020, 1, 14), date(2020, 2, 5))])
    choices = choose_request_symbols(s, as_of=TODAY)
    # a window that runs past the delisting is cut at the day before the effective date
    assert (choices[ended].symbol, choices[ended].asof, choices[ended].basis, choices[ended].ended_on) == (
        "ENDD", "2020-03-08", "validated_ticker_active_period", date(2020, 3, 9))
    assert choices[late].symbol is None and "starts after it ended" in choices[late].reason
    assert choices[a].symbol is None and choices[b].symbol is None and "ambiguous" in choices[a].reason
    assert (choices[listed].symbol, choices[listed].asof, choices[listed].ended_on) == ("LIVE", "2020-01-14", None)
    # a later 'active' correction reopens the history (the status store's own rule)
    StatusStore(s).record(ended, StatusEvidence(HistoryStatus.ACTIVE, "manual:review", date(2020, 4, 1)))
    assert choose_request_symbols(s, as_of=TODAY)[ended].ended_on is None


def test_validated_ticker_conflicts_raise_one_review_flag(reg):
    s = reg
    _security(s, "99060010", [("DUP", date(2020, 1, 1), date(2020, 1, 31), date(2020, 2, 5))])
    _security(s, "99060020", [("DUP", date(2020, 1, 20), date(2020, 2, 10), date(2020, 2, 15))])
    assert record_ticker_conflicts(s, ["DUP"]) == 1
    assert record_ticker_conflicts(s, ["DUP"]) == 0
    assert s.query(SecurityReviewFlag).filter_by(kind="ticker_observation_conflict").count() == 1


def test_calendar_helpers_and_cover_filing_choice():
    keys = half_month_keys(date(2019, 11, 10), date(2019, 12, 3))
    assert [(k, a, b, sched) for k, a, b, sched in keys] == [
        ("201911a", date(2019, 11, 1), date(2019, 11, 15), date(2019, 11, 30)),
        ("201911b", date(2019, 11, 16), date(2019, 11, 30), date(2019, 12, 15)),
        ("201912a", date(2019, 12, 1), date(2019, 12, 15), date(2019, 12, 31))]
    subs = submissions_json(CIK_BETA, [("10-Q", "2019-11-05", "q3", ""), ("8-K", "2020-01-10", "k1", "5.01"),
                                       ("4", "2020-01-11", "f4", ""), ("10-K", "2019-03-01", "old", ""),
                                       ("10-Q", "2020-05-01", "after", "")])
    assert cover_filings(subs, date(2020, 2, 26), 3) == [("8-K", date(2020, 1, 10), "k1"),
                                                         ("10-Q", date(2019, 11, 5), "q3")]
    assert cover_filings(subs, date(2020, 2, 26), 1) == [("8-K", date(2020, 1, 10), "k1")]


def test_the_switch_and_the_cover_filing_bound_are_read_from_the_environment():
    cfg = load_config({"RESEARCH_BACKFILL_DELISTING_EVIDENCE": "0", "RESEARCH_BACKFILL_COVER_FILINGS_PER_NOTICE": "1"})
    assert cfg.delisting_evidence is False and cfg.cover_filings_per_notice == 1
    stages = build_stages(BackfillContext(cfg=cfg, sec=object()))
    assert not {FTD_TICKERS, FORM25_INDEX, DELISTING, TERMINAL} & set(stages)
    on = build_stages(BackfillContext(cfg=load_config({}), sec=object()))
    # sector_sic (#248) runs after terminal_values: it needs delisting_evidence's strong CIK links.
    assert list(on)[3:6] == [FTD_TICKERS, FORM25_INDEX, DELISTING]
    assert list(on)[-4:] == [TERMINAL, "cik_candidates", "cik_cover_links", "sector_sic"]
    assert TERMINAL in build_stages(BackfillContext(cfg=load_config({})))           # no SEC client: no SEC stages
    assert FTD_TICKERS not in build_stages(BackfillContext(cfg=load_config({})))
