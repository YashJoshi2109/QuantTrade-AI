"""The statement refresh job driving the real sync_edgar_data through a fake HTTP layer
(SEC responses are the trimmed fixtures), plus the SEC access rules (shared limiter,
403/429 circuit, download cap), the shared per-ticker lock and the load guards. No network."""
import json
import pathlib
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.models.edgar import CompanyEDGAR, FinancialStatement, StatementRefreshState
from app.models.stock_brief import StockBriefRun
from app.models.symbol import Symbol
from app.services import edgar_sync_lock, sec_edgar_service as sec, sec_http, statement_refresh as sr

FX = pathlib.Path(__file__).parent / "fixtures" / "sec_statements"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
CIKS = {"ORCL": "0001341439", "NEE": "0000753308", "FPL": "0000037634", "PLD": "0001045609"}
REG = {"0000753308-26-000081": ["0000753308", "0000037634"], "0000753308-26-000060": ["0000753308", "0000037634"]}


def fx(name):
    return json.loads((FX / f"{name}.json").read_text())


SUBS = fx("submissions")


class Http:
    """Fake of sec_http.get_bytes keyed by URL; records every request."""

    def __init__(self):
        self.calls = []
        self.facts = {"0001341439": fx("facts_orcl"), "0000753308": fx("facts_nee"), "0000037634": fx("facts_nee_coreg_fpl")}
        self.subs = {"0001341439": SUBS["ORCL"], "0000753308": SUBS["NEE"]}
        self.tickers_fail = False
        self.header_fail = False
        self.block = False

    def __call__(self, url, headers, timeout=30, max_bytes=None):
        self.calls.append(url)
        if self.block:
            raise sec_http.SecBlocked("SEC answered HTTP 429", 600)
        if url.endswith("company_tickers.json"):
            if self.tickers_fail:
                raise ConnectionError("https://www.sec.gov down")
            return json.dumps({str(i): {"ticker": t, "cik_str": int(c)} for i, (t, c) in
                               enumerate(CIKS.items())}).encode()
        if "/submissions/CIK" in url:
            return json.dumps(self.subs[url.split("CIK")[1][:10]]).encode()
        if "/companyfacts/CIK" in url:
            return json.dumps(self.facts[url.split("CIK")[1][:10]]).encode()
        if url.endswith(".hdr.sgml"):
            if self.header_fail:
                raise ConnectionError("header")
            acc = url.rsplit("/", 1)[1][:-len(".hdr.sgml")]
            return "".join(f"<CIK>{c}\n" for c in REG[acc]).encode()
        raise AssertionError(url)


@pytest.fixture(autouse=True)
def _small_process(monkeypatch):
    monkeypatch.setattr(sec_http, "rss_mib", lambda: 100.0)      # the real test process can be above the RSS guard


@pytest.fixture
def env(monkeypatch):
    http = Http()
    monkeypatch.setattr(sec_http, "get_bytes", http)
    monkeypatch.setattr(sec, "_s3_get", lambda key: None)
    monkeypatch.setattr(sec, "_s3_put", lambda key, data: None)
    monkeypatch.setattr(sec, "_CIK_CACHE", {})
    monkeypatch.setattr(sec, "_CIK_CACHE_TS", 0.0)
    monkeypatch.setattr(sec, "_CIK_FAIL_TS", 0.0)
    monkeypatch.delenv("STATEMENT_COREGISTRANT_MERGE", raising=False)
    sec_http.reset()
    edgar_sync_lock.ok_at.clear()
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng, tables=[Symbol.__table__, FinancialStatement.__table__, CompanyEDGAR.__table__,
                                          StatementRefreshState.__table__, StockBriefRun.__table__])
    db = sessionmaker(bind=eng)()
    for t in ("ORCL", "NEE", "PLD"):
        db.add(Symbol(symbol=t, name=t))
    db.commit()
    yield http, db
    db.close()
    sec_http.reset()


def put_rows(db, sym, *periods):
    sid = db.query(Symbol.id).filter(Symbol.symbol == sym).scalar()
    for period, end, filed in periods:
        db.add(FinancialStatement(symbol_id=sid, cik="x", period=period, form="10-Q", period_end_date=end, filed_date=filed))
    db.commit()


def rows(db, sym):
    sid = db.query(Symbol.id).filter(Symbol.symbol == sym).scalar()
    return {r.period: r for r in db.query(FinancialStatement).filter(FinancialStatement.symbol_id == sid)}


def newer_filing(http):
    """SEC lists a 10-K filed after everything we have, whose facts SEC's file for NEE does not hold."""
    r = http.subs["0000753308"]["filings"]["recent"]
    http.subs["0000753308"] = {**http.subs["0000753308"], "filings": {"recent": {
        "form": ["10-K"] + r["form"], "filingDate": ["2027-02-13"] + r["filingDate"],
        "accessionNumber": ["0000753308-27-000015"] + r["accessionNumber"],
        "reportDate": ["2026-12-31"] + r["reportDate"], "primaryDocument": ["x"] + r["primaryDocument"]}}}
    REG["0000753308-27-000015"] = ["0000753308", "0000037634"]


def run(db, symbols):
    return sr.run_refresh(db, symbols=symbols, now=lambda: NOW)


def test_job_stores_the_new_period_and_replaces_the_rows_in_one_step(env):
    http, db = env
    put_rows(db, "ORCL", ("2026-FY", "2026-05-31", "2026-06-22"), ("OLD-LABEL", "2020-05-31", "2020-06-20"))
    out = run(db, ["ORCL"])
    assert out["synced"] == 1 and out["by_status"] == {"synced": 1}
    got = rows(db, "ORCL")
    assert got["2027-Q1"].filed_date == "2026-09-11" and got["2027-Q1"].period_end_date == "2026-08-31"
    assert "OLD-LABEL" not in got and all(r.cik != "x" for r in got.values())          # replaced, no leftovers
    assert db.query(StatementRefreshState).one().status == "synced"
    assert http.calls.count("https://www.sec.gov/files/company_tickers.json") == 1


def test_a_failed_replace_rolls_back_and_keeps_the_stored_rows(env, monkeypatch):
    http, db = env
    put_rows(db, "ORCL", ("2026-FY", "2026-05-31", "2026-06-22"))
    real = sec.parse_financials

    def dup(*a, **k):                                  # two rows with one period: the unique constraint fails on insert
        rs = real(*a, **k)
        return rs + [dict(rs[0])]
    monkeypatch.setattr(sec, "parse_financials", dup)
    out = run(db, ["ORCL"])
    assert out["by_status"] == {"error": 1}
    assert list(rows(db, "ORCL")) == ["2026-FY"]                                       # nothing half-deleted


def test_a_sync_that_ends_older_than_the_stored_rows_keeps_them(env):
    http, db = env
    newer_filing(http)
    put_rows(db, "NEE", ("2026-Q3", "2026-09-30", "2026-10-21"))                      # stored with a newer period
    out = run(db, ["NEE"])                                                            # SEC's NEE file stops at 2026-Q1
    st = db.query(StatementRefreshState).one()
    assert out["by_status"] == {"sec_lag": 1} and "kept stored rows" in st.reason
    assert list(rows(db, "NEE")) == ["2026-Q3"]


def test_merge_off_records_why_and_stores_only_the_issuers_own_facts(env):
    http, db = env
    out = run(db, ["NEE"])
    st = db.query(StatementRefreshState).one()
    assert st.status == "sec_lag"
    assert "co-registrant CIK(s) 0000037634" in st.reason and "STATEMENT_COREGISTRANT_MERGE is off" in st.reason
    assert max(r.period_end_date for r in rows(db, "NEE").values()) == "2026-03-31"
    assert not any("0000037634/" in u or "CIK0000037634" in u for u in http.calls if "companyfacts" in u)   # not even fetched


def test_merge_on_reads_the_co_registrant(env, monkeypatch):
    http, db = env
    monkeypatch.setenv("STATEMENT_COREGISTRANT_MERGE", "1")
    out = run(db, ["NEE"])
    assert out["by_status"] == {"synced": 1}
    r = rows(db, "NEE")
    assert r["2026-Q3"].filed_date == "2026-10-21" and json.loads(r["2026-Q3"].revenue)["value"] == 8100000000


def test_unreadable_header_is_an_error_to_retry_not_a_single_registrant(env):
    http, db = env
    newer_filing(http)
    http.header_fail = True
    put_rows(db, "NEE", ("2026-Q3", "2026-09-30", "2026-10-21"))
    run(db, ["NEE"])
    st = db.query(StatementRefreshState).one()
    assert st.status == "error" and "could not read its filing header" in st.reason
    assert (st.next_check_at.replace(tzinfo=timezone.utc) - NOW) <= timedelta(hours=2)
    assert list(rows(db, "NEE")) == ["2026-Q3"]


def test_ticker_map_failure_is_an_error_not_no_cik_and_is_fetched_once(env):
    http, db = env
    http.tickers_fail = True
    out = run(db, ["ORCL", "NEE", "PLD"])
    assert out["by_status"] == {"error": 1} and out["stopped"] == "ticker map unavailable"
    assert db.query(StatementRefreshState).one().status == "error"
    assert not db.query(StatementRefreshState).filter(StatementRefreshState.status == "no_cik").count()
    assert http.calls.count("https://www.sec.gov/files/company_tickers.json") == 1
    run(db, ["ORCL"])                                                                # the retry window: no second fetch
    assert http.calls.count("https://www.sec.gov/files/company_tickers.json") == 1


def test_a_block_stops_the_run_at_once_and_the_circuit_keeps_it_quiet(env):
    http, db = env
    http.block = True
    out = run(db, ["ORCL", "NEE", "PLD"])
    assert out["stopped"] == "sec_blocked" and out["checked"] == 0
    n = len(http.calls)
    sec_http.trip(0)                                                                  # what a real 429 does
    out = run(db, ["ORCL"])
    assert out["stopped"] == "sec_blocked" and len(http.calls) == n and out["retry_after_s"] >= 590


def test_big_process_defers_the_full_sync_and_records_it(env, monkeypatch):
    http, db = env
    monkeypatch.setattr(sec_http, "rss_mib", lambda: 1500.0)
    out = run(db, ["ORCL"])
    st = db.query(StatementRefreshState).one()
    assert st.status == "deferred" and "1500 MiB" in st.reason and "1000 MiB" in st.reason
    assert not any("companyfacts" in u for u in http.calls)


def test_cached_facts_are_used_unless_the_filing_is_newer_than_the_cache(monkeypatch):
    cached = {"entityName": "X", "facts": {"us-gaap": {}}, "_cached_at": "2026-11-20T10:00:00+00:00"}
    monkeypatch.setattr(sec, "_s3_get", lambda key: dict(cached))
    monkeypatch.setattr(sec, "_s3_put", lambda key, data: None)
    fetched = []
    monkeypatch.setattr(sec_http, "get_bytes", lambda url, h, timeout=30, max_bytes=None: fetched.append(url) or b'{"facts":{}}')
    monkeypatch.setattr(sec, "_is_stale", lambda d, max_age_hours: False)
    assert sec.get_company_facts("0000000001", newer_than="2026-11-05")["entityName"] == "X" and fetched == []
    sec.get_company_facts("0000000001", newer_than="2026-11-20")                      # filed the day it was cached: ask SEC
    assert len(fetched) == 1


# ── single flight with the research page ──

def test_job_and_page_cannot_sync_one_ticker_at_the_same_time(env, monkeypatch):
    http, db = env
    from app.api import research
    started, release = threading.Event(), threading.Event()
    seen = []

    def slow_sync(ticker, db_, force=False, **kw):
        seen.append(ticker)
        started.set()
        release.wait(5)
        return {"status": "ok"}
    monkeypatch.setattr(sec, "sync_edgar_data", slow_sync)
    monkeypatch.setattr(research, "sync_edgar_data", slow_sync)
    t = threading.Thread(target=lambda: sr._locked_sync("ORCL", db, False))
    t.start()
    assert started.wait(2)
    page = research._sync_once("ORCL", wait=0.05)                                     # the page while the job runs
    assert page["status"] == "pending" and seen == ["ORCL"]
    release.set()
    t.join(3)
    # and the other way round: the job while the page holds the lock
    lock = research._sync_lock("ORCL")
    lock.acquire()
    try:
        res = edgar_sync_lock.run_exclusive("ORCL", lambda: "ran", wait=0.05)
    finally:
        lock.release()
    assert res is None


# ── SEC access rules ──

def test_limiter_spaces_requests_for_the_whole_process(monkeypatch):
    sec_http.reset()
    sleeps = []
    monkeypatch.setattr(sec_http.time, "sleep", lambda s: sleeps.append(s))
    t = [100.0]
    monkeypatch.setattr(sec_http.time, "monotonic", lambda: t[0])
    for _ in range(8):
        sec_http.acquire()                                                            # 8 requests in the same instant
    assert sum(sleeps) == pytest.approx(sum(range(8)) / sec_http.MAX_RPS, rel=1e-6) and sec_http.MAX_RPS < 8


class Resp:
    def __init__(self, status=200, body=b"{}", headers=None):
        self.status_code, self.body, self.headers = status, body, headers or {}

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self.body), 4):
            yield self.body[i:i + 4]

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def close(self):
        pass


@pytest.mark.parametrize("status", [403, 429])
def test_403_and_429_open_the_circuit_for_at_least_ten_minutes_and_honour_retry_after(monkeypatch, status):
    sec_http.reset()
    monkeypatch.setattr(sec_http, "acquire", lambda: None)
    calls = []
    monkeypatch.setattr(sec_http.requests, "get", lambda *a, **k: calls.append(1) or Resp(status, headers={"Retry-After": "1800"}))
    with pytest.raises(sec_http.SecBlocked) as e:
        sec_http.get_bytes("https://data.sec.gov/x", {})
    assert e.value.retry_after_s == 1800 and sec_http.blocked_for() > 1700
    with pytest.raises(sec_http.SecBlocked):
        sec_http.get_bytes("https://data.sec.gov/x", {})
    assert len(calls) == 1                                                            # the second call never left the process
    sec_http.reset()
    monkeypatch.setattr(sec_http.requests, "get", lambda *a, **k: Resp(status))
    with pytest.raises(sec_http.SecBlocked) as e:
        sec_http.get_bytes("https://data.sec.gov/x", {})
    assert e.value.retry_after_s >= 600
    sec_http.reset()


def test_download_cap_uses_content_length_then_the_stream(monkeypatch):
    sec_http.reset()
    monkeypatch.setattr(sec_http, "acquire", lambda: None)
    monkeypatch.setattr(sec_http.requests, "get", lambda *a, **k: Resp(body=b"x" * 100, headers={"Content-Length": "100"}))
    with pytest.raises(sec_http.SecTooLarge):
        sec_http.get_bytes("u", {}, max_bytes=50)
    monkeypatch.setattr(sec_http.requests, "get", lambda *a, **k: Resp(body=b"x" * 100))      # no Content-Length
    with pytest.raises(sec_http.SecTooLarge):
        sec_http.get_bytes("u", {}, max_bytes=50)
    assert sec_http.get_bytes("u", {}, max_bytes=500) == b"x" * 100


# ── bounds and bookkeeping ──

def test_admin_run_is_shorter_than_the_job_lock():
    from app.services.scheduler_guard import DEFAULT_JOB_TTL_MS
    assert sr.ADMIN_TIME_BUDGET_S == 20 * 60 and sr.ADMIN_TIME_BUDGET_S <= DEFAULT_JOB_TTL_MS / 1000 - 5 * 60
    from app.services import admin_jobs
    assert "20 minutes" in admin_jobs.LABELS["statement_refresh"]


def test_stored_reason_has_no_urls():
    msg = sr.safe_message(ConnectionError("HTTPSConnectionPool(host='data.sec.gov') failed https://data.sec.gov/x?key=1"))
    assert "https://" not in msg and msg.startswith("ConnectionError") and len(msg) <= 120


def test_summary_still_shows_the_buckets_when_the_state_table_is_missing():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng, tables=[Symbol.__table__, FinancialStatement.__table__])
    db = sessionmaker(bind=eng)()
    db.add(Symbol(symbol="AAA", name="A"))
    db.commit()
    out = sr.freshness_summary(db, ["AAA"], NOW)
    assert out["buckets"]["none"] == 1 and out["refresh_states"] == {}
