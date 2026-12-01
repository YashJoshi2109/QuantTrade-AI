"""Scheduled statement refresh: picks never-loaded and stale tickers, syncs only when
SEC lists a newer 10-K/10-Q, records why it skipped, never blocks a ticker forever,
and the admin summary reads it all from the DB. No network."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.models.edgar import FinancialStatement, StatementRefreshState
from app.models.stock_brief import StockBriefRun
from app.models.symbol import Symbol
from app.services import statement_refresh as sr

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _small_process(monkeypatch):
    from app.services import sec_http as _h
    monkeypatch.setattr(_h, "rss_mib", lambda: 100.0)      # the real test process can be above the RSS guard


@pytest.fixture
def db():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng, tables=[Symbol.__table__, FinancialStatement.__table__,
                                          StatementRefreshState.__table__, StockBriefRun.__table__])
    s = sessionmaker(bind=eng)()
    yield s
    s.close()


def add(db, sym, filed=None):
    row = Symbol(symbol=sym, name=sym)
    db.add(row)
    db.flush()
    if filed:
        db.add(FinancialStatement(symbol_id=row.id, cik="1", period="2026-Q1", form="10-Q", filed_date=filed,
                                  period_end_date=filed))
    db.commit()
    return row


def subs(*filings):
    return {"filings": {"recent": {"form": [f for f, _, _ in filings], "filingDate": [d for _, d, _ in filings],
                                   "accessionNumber": [a for _, _, a in filings]}}}


class Fake:
    """Deps whose submissions and sync results are scripted per ticker."""

    def __init__(self, db, subs_by=None, cik=None, newest_after_sync=None, fail=()):
        self.db, self.subs_by, self.cik = db, subs_by or {}, cik or {}
        self.after, self.fail = newest_after_sync or {}, set(fail)
        self.synced, self.looked = [], []

    def deps(self):
        return sr.Deps(get_cik=lambda t: self.cik.get(t, "000" + t), get_submissions=self._subs, sync=self._sync)

    def _subs(self, cik, force_refresh=False):
        self.looked.append(cik)
        if cik[3:] in self.fail:
            return None
        return self.subs_by.get(cik[3:])

    def _sync(self, ticker, db, force, **kw):
        self.synced.append(ticker)
        sid = db.query(Symbol.id).filter(Symbol.symbol == ticker).scalar()
        if ticker in self.after:
            db.add(FinancialStatement(symbol_id=sid, cik="1", period="x" + str(len(self.synced)), form="10-Q",
                                      filed_date=self.after[ticker], period_end_date=self.after[ticker]))
            db.commit()
        return {"status": "ok", "periods": 8, "coregistrant_merged": []}


def test_plan_orders_never_loaded_then_oldest_and_skips_not_due(db):
    add(db, "NEW", "2026-11-20")
    add(db, "OLD", "2026-02-01")
    add(db, "MID", "2026-08-01")
    add(db, "NONE")
    add(db, "WAIT", "2026-01-01")
    db.add(StatementRefreshState(symbol="WAIT", status="sec_lag", next_check_at=NOW + timedelta(days=2)))
    db.commit()
    out = sr.plan(db, NOW, 10, ["NEW", "OLD", "MID", "NONE", "WAIT", "UNKNOWN"])
    assert [d["symbol"] for d in out] == ["NONE", "UNKNOWN", "OLD", "MID", "NEW"]
    assert out[0]["why"] == "never_loaded" and out[2]["why"] == "stale"
    assert len(sr.plan(db, NOW, 2, ["NEW", "OLD", "MID", "NONE"])) == 2


def test_syncs_when_sec_lists_a_newer_filing(db):
    add(db, "CITI", "2025-11-06")
    f = Fake(db, {"CITI": subs(("10-Q", "2026-11-05", "0000831001-26-000056"), ("10-K", "2026-02-20", "x"))},
             newest_after_sync={"CITI": "2026-11-05"})
    res = sr.check_symbol(db, "CITI", NOW, f.deps())
    assert res["status"] == "synced" and f.synced == ["CITI"]
    st = db.query(StatementRefreshState).one()
    assert st.sec_newest_filed == "2026-11-05" and st.stored_newest_filed == "2026-11-05" and st.attempts == 0


def test_no_sync_when_we_already_have_the_newest_filing(db):
    add(db, "AAA", "2026-11-05")
    f = Fake(db, {"AAA": subs(("10-Q", "2026-11-05", "a"), ("8-K", "2026-11-20", "b"))})   # an 8-K does not count
    res = sr.check_symbol(db, "AAA", NOW, f.deps())
    assert res["status"] == "up_to_date" and f.synced == []
    assert db.query(StatementRefreshState).one().next_check_at.replace(tzinfo=timezone.utc) == NOW + timedelta(days=7)


def test_never_loaded_us_filer_is_loaded(db):
    add(db, "MGM")
    f = Fake(db, {"MGM": subs(("10-Q", "2026-10-28", "m"))}, newest_after_sync={"MGM": "2026-10-28"})
    assert sr.check_symbol(db, "MGM", NOW, f.deps())["status"] == "synced"


def test_foreign_filer_is_recorded_not_retried_until_it_expires(db):
    add(db, "SPOT")
    f = Fake(db, {"SPOT": subs(("20-F", "2026-02-20", "a"), ("6-K", "2026-11-20", "b"))})
    res = sr.check_symbol(db, "SPOT", NOW, f.deps())
    assert res["status"] == "foreign_filer" and "20-F/6-K" in res["reason"] and f.synced == []
    assert sr.plan(db, NOW + timedelta(days=30), 5, ["SPOT"]) == []
    assert [d["symbol"] for d in sr.plan(db, NOW + timedelta(days=91), 5, ["SPOT"])] == ["SPOT"]


def test_no_cik_and_unknown_symbol_are_recorded(db):
    add(db, "ZZZ")
    f = Fake(db, cik={"ZZZ": None})
    assert sr.check_symbol(db, "ZZZ", NOW, f.deps())["status"] == "no_cik"
    assert sr.check_symbol(db, "NOPE", NOW, f.deps())["status"] == "no_symbol"


def test_sec_lag_backs_off_but_always_expires(db):
    add(db, "C", "2026-02-20")
    f = Fake(db, {"C": subs(("10-Q", "2026-11-05", "0000831001-26-000056"))})        # sync adds nothing newer
    delays = []
    t = NOW
    for _ in range(7):
        res = sr.check_symbol(db, "C", t, f.deps())
        assert res["status"] == "sec_lag" and "0000831001-26-000056" in res["reason"]
        st = db.query(StatementRefreshState).one()
        delays.append((st.next_check_at.replace(tzinfo=timezone.utc) - t).days)
        t = st.next_check_at.replace(tzinfo=timezone.utc)
    assert delays == [1, 2, 4, 8, 14, 14, 14]
    assert [d["symbol"] for d in sr.plan(db, t, 5, ["C"])] == ["C"]


def test_error_backs_off_and_recovers(db):
    add(db, "ERR", "2026-01-01")
    f = Fake(db, {"ERR": subs(("10-Q", "2026-11-05", "a"))}, fail={"ERR"})
    assert sr.check_symbol(db, "ERR", NOW, f.deps())["status"] == "error"
    st = db.query(StatementRefreshState).one()
    assert st.attempts == 1 and st.next_check_at.replace(tzinfo=timezone.utc) == NOW + timedelta(hours=1)
    f.fail.clear()
    f.after["ERR"] = "2026-11-05"
    f.subs_by["ERR"] = subs(("10-Q", "2026-11-05", "a"))
    assert sr.check_symbol(db, "ERR", NOW + timedelta(hours=3), f.deps())["status"] == "synced"
    assert db.query(StatementRefreshState).one().attempts == 0


def test_run_is_bounded_and_sequential(db):
    for i in range(6):
        add(db, f"S{i}", "2026-01-0%d" % (i + 1))
    f = Fake(db, {f"S{i}": subs(("10-Q", "2026-11-05", "a")) for i in range(6)},
             newest_after_sync={f"S{i}": "2026-11-05" for i in range(6)})
    out = sr.run_refresh(db, max_checks=5, max_syncs=2, deps=f.deps(), symbols=[f"S{i}" for i in range(6)],
                         now=lambda: NOW)
    assert out["checked"] == 5 and out["synced"] == 2 and out["deferred"] == 3
    assert f.synced == ["S0", "S1"]                          # oldest first, one at a time
    # deferred tickers were not marked checked: the next run takes them first
    nxt = sr.plan(db, NOW, 10, [f"S{i}" for i in range(6)])
    assert [d["symbol"] for d in nxt][:4] == ["S2", "S3", "S4", "S5"]


def test_run_stops_at_the_time_budget(db):
    for i in range(3):
        add(db, f"T{i}", "2026-01-01")
    f = Fake(db, {f"T{i}": subs(("10-Q", "2026-11-05", "a")) for i in range(3)})
    out = sr.run_refresh(db, max_checks=3, max_syncs=3, time_budget_s=-1, deps=f.deps(),
                         symbols=["T0", "T1", "T2"], now=lambda: NOW)
    assert out["checked"] == 0 and out["stopped"] == "time budget"


def test_freshness_summary_buckets_worst_and_brief_skips(db):
    ages = {"A": 10, "B": 60, "C": 120, "D": 300, "E": None, "F": 400}
    for sym, age in ages.items():
        add(db, sym, (NOW - timedelta(days=age)).strftime("%Y-%m-%d") if age is not None else None)
    db.add(StatementRefreshState(symbol="F", status="foreign_filer", reason="files 20-F only",
                                 next_check_at=NOW + timedelta(days=60)))
    db.add(StockBriefRun(status="skipped", model="m", budget_usd=0.5, symbols_considered=600,
                         note='nothing to submit\nskip_reasons={"no_quote":412,"unchanged":3}'))
    db.commit()
    out = sr.freshness_summary(db, list(ages) + ["MISSING"], NOW, cap=2)
    assert out["buckets"] == {"<=45d": 1, "46-100d": 1, "101-135d": 1, ">135d": 2, "none": 2}
    assert out["universe"] == 7 and out["worst_total"] == 5
    assert [w["symbol"] for w in out["worst"]] == ["E", "MISSING"]
    full = sr.freshness_summary(db, list(ages), NOW, cap=10)
    f = next(w for w in full["worst"] if w["symbol"] == "F")
    assert f["refresh_status"] == "foreign_filer" and f["reason"] == "files 20-F only" and f["age_days"] == 400
    assert full["briefs"]["status"] == "skipped" and full["briefs"]["skip_reasons"] == {"no_quote": 412, "unchanged": 3}
    assert full["briefs"]["note"] == "nothing to submit"
    import json
    json.dumps(full)


def test_admin_job_is_registered_and_shares_the_scheduler_lock():
    from app.services import admin_jobs
    assert "statement_refresh" in admin_jobs.RUNNERS and admin_jobs.LABELS["statement_refresh"]
    assert sr.JOB_ID == "statement_refresh"
    assert admin_jobs.validate("statement_refresh", None) is None        # not session dated


def test_scheduler_registers_the_job():
    pytest.importorskip("apscheduler")
    added = []

    class S:
        def add_job(self, fn, trigger, **kw):
            added.append((fn, kw))
    sr.schedule(S())
    assert added[0][1]["id"] == "statement_refresh" and added[0][1]["max_instances"] == 1
