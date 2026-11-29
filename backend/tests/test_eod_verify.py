"""Nightly end-of-day verification (app.services.eod_verify): calendar gating,
bar checks, ledger/snapshot checks, persistence, the data_integrity probe and
the snapshot job's holiday skip + position mark-to-market. SQLite, no network:
the bar fetcher and the second price source are fakes."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.models.eod_verification import EodVerificationIssue, EodVerificationRun
from app.models.portfolio import Portfolio, PortfolioSnapshot, Position, Transaction, TransactionType
from app.models.price import PriceBar
from app.models.symbol import Symbol
from app.models.user import User
from app.services import eod_verify
from app.services import portfolio_history as ph
from app.services.eod_verify import common, runner
from app.services.eod_verify.common import recent_sessions
from app.services.system_status import DEGRADED, DOWN, OK

S = date(2026, 11, 24)                 # a Tuesday, regular session
SESSIONS = recent_sessions(S)          # 10 trading days ending at S
AAPL, MSFT, FB = 1, 2, 3


def _bar_ts(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 5, tzinfo=timezone.utc)   # yfinance daily bar, UTC


def _txn_ts(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 15, tzinfo=timezone.utc)


def aapl_close(i: int) -> float:
    return 100.0 + i


@pytest.fixture
def SL():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=eng, tables=[
        User.__table__, Symbol.__table__, Portfolio.__table__, Position.__table__, Transaction.__table__,
        PortfolioSnapshot.__table__, PriceBar.__table__, EodVerificationRun.__table__,
        EodVerificationIssue.__table__,
    ])
    factory = sessionmaker(bind=eng)
    s = factory()
    s.add_all([
        User(id=1, email="a@example.com", username="a", is_verified=True),
        Symbol(id=AAPL, symbol="AAPL", name="Apple"),
        Symbol(id=MSFT, symbol="MSFT", name="Microsoft"),
        Symbol(id=FB, symbol="FB", name="Meta (old ticker)"),
    ])
    for i, d in enumerate(SESSIONS):
        s.add(PriceBar(symbol_id=AAPL, timestamp=_bar_ts(d), open=1, high=1, low=1, close=aapl_close(i), volume=1))
        s.add(PriceBar(symbol_id=MSFT, timestamp=_bar_ts(d), open=1, high=1, low=1, close=400.0 + i, volume=1))
    # Tracked portfolio: buy 10 AAPL @100, sell 4 @110 (realized +40). Holds 6 @100.
    s.add(Portfolio(id=1, user_id=1, name="tracked", is_paper_trading=0, cash_balance=0.0, initial_cash=0.0))
    s.add(Transaction(id=1, portfolio_id=1, symbol_id=AAPL, transaction_type=TransactionType.BUY, quantity=10,
                      price=100, total_amount=1000, fees=0, transaction_date=_txn_ts(SESSIONS[0])))
    s.add(Transaction(id=2, portfolio_id=1, symbol_id=AAPL, transaction_type=TransactionType.SELL, quantity=4,
                      price=110, total_amount=440, fees=0, transaction_date=_txn_ts(SESSIONS[5]), realized_pnl=40.0))
    s.add(Position(portfolio_id=1, symbol_id=AAPL, quantity=6, avg_cost_basis=100.0))
    # Snapshots: previous session and the session, as the daily job writes them.
    prev_v, cur_v = 6 * aapl_close(8), 6 * aapl_close(9)
    s.add(PortfolioSnapshot(portfolio_id=1, snapshot_date=datetime(2026, 11, 23, tzinfo=timezone.utc),
                            total_value=prev_v, cash_balance=0, invested_value=prev_v, cost_basis=600,
                            total_pnl=prev_v - 600, net_flow=0, source="job"))
    s.add(PortfolioSnapshot(portfolio_id=1, snapshot_date=datetime(2026, 11, 24, tzinfo=timezone.utc),
                            total_value=cur_v, cash_balance=0, invested_value=cur_v, cost_basis=600,
                            total_pnl=cur_v - 600, net_flow=0, daily_return=cur_v - prev_v,
                            daily_return_percent=(cur_v - prev_v) / prev_v * 100, source="job"))
    s.commit()
    s.close()
    return factory


def agree(syms, session):
    """Second source within tolerance (+0.1%) of what is stored."""
    return {"AAPL": aapl_close(9) * 1.001, "MSFT": 409.0 * 0.999}


class Fetcher:
    def __init__(self, insert=None):
        self.calls = []
        self.insert = insert or {}

    def __call__(self, db, symbol, start, end):
        self.calls.append(symbol)
        if symbol in self.insert:
            sid = db.query(Symbol.id).filter(Symbol.symbol == symbol).scalar()
            db.add(PriceBar(symbol_id=sid, timestamp=_bar_ts(S), open=1, high=1, low=1,
                            close=self.insert[symbol], volume=1))
            db.commit()
        return 1 if symbol in self.insert else 0


def run(SL, *, fetcher=None, second_source=agree, universe=("MSFT",)):
    with SL() as db:
        res = eod_verify.run_verification(db, S, fetcher=fetcher or Fetcher(), second_source=second_source,
                                          universe=list(universe), fetch_delay_s=0)
        issues = db.query(EodVerificationIssue).filter_by(run_id=res["run_id"]).all() if "run_id" in res else []
        return res, [(i.severity, i.kind, i.ticker, i.portfolio_id, i.expected, i.actual, i.detail) for i in issues]


def kinds(issues, severity=None):
    return {i[1] for i in issues if severity is None or i[0] == severity}


# ── calendar gating ──────────────────────────────────────────────────────────

def test_session_to_verify_skips_holidays_weekends_and_open_sessions():
    thanksgiving = datetime(2026, 11, 26, 22, 15, tzinfo=timezone.utc)
    assert common.session_to_verify(thanksgiving) is None
    assert "Thanksgiving" in common.skip_reason(thanksgiving)
    assert common.session_to_verify(datetime(2026, 11, 28, 22, 15, tzinfo=timezone.utc)) is None   # Saturday
    assert common.session_to_verify(datetime(2026, 11, 24, 22, 15, tzinfo=timezone.utc)) == S


def test_early_close_session_is_complete_after_1pm_et():
    # 2026-11-27 (day after Thanksgiving) closes 13:00 ET; 19:00 UTC = 14:00 ET.
    assert common.session_to_verify(datetime(2026, 11, 27, 19, 0, tzinfo=timezone.utc)) == date(2026, 11, 27)
    # Same wall time on a regular day: still trading, nothing to verify.
    assert common.session_to_verify(datetime(2026, 11, 24, 19, 0, tzinfo=timezone.utc)) is None
    # The lookback skips the holiday.
    assert date(2026, 11, 26) not in recent_sessions(date(2026, 11, 27))


def test_holiday_run_is_a_noop(SL):
    with SL() as db:
        res = eod_verify.run_verification_sync(db, now=datetime(2026, 11, 26, 22, 15, tzinfo=timezone.utc))
        assert "skipped" in res and "Thanksgiving" in res["skipped"]
        assert db.query(EodVerificationRun).count() == 0
        assert "skipped" in eod_verify.run_verification(db, date(2026, 11, 26))


def test_snapshot_job_skips_nyse_holidays(SL, monkeypatch):
    import app.services.portfolio_pricing as pp

    async def boom(db, syms):  # pragma: no cover - must not be reached
        raise AssertionError("quotes fetched on a holiday")

    monkeypatch.setattr(pp, "fetch_quotes", boom)
    with SL() as db:
        res = ph.run_daily_snapshots_sync(db, now=datetime(2026, 11, 26, 21, 30, tzinfo=timezone.utc))
        assert "skipped" in res and "Thanksgiving" in res["skipped"]


# ── clean run ────────────────────────────────────────────────────────────────

def test_clean_run_is_ok(SL):
    res, issues = run(SL)
    assert res["status"] == "ok", issues
    assert not kinds(issues, "critical") and not kinds(issues, "warning")
    c = res["counts"]
    assert c["held_tickers"] == 1 and c["universe_tickers"] == 1 and c["closes_agreed"] == 2
    assert c["snapshots_checked"] == 1 and c["critical"] == 0
    with SL() as db:
        run_row = db.query(EodVerificationRun).one()
        assert run_row.status == "ok" and run_row.finished_at is not None and run_row.session_date == S


# ── bars ─────────────────────────────────────────────────────────────────────

def _drop_bar(SL, sid, d):
    with SL() as db:
        db.query(PriceBar).filter(PriceBar.symbol_id == sid, PriceBar.timestamp == _bar_ts(d)).delete()
        db.commit()


def test_missing_bar_is_fetched_then_flagged(SL):
    _drop_bar(SL, AAPL, S)
    f = Fetcher()
    res, issues = run(SL, fetcher=f)
    assert f.calls == ["AAPL"]
    miss = [i for i in issues if i[1] == "missing_bar"]
    assert miss and miss[0][0] == "critical" and miss[0][2] == "AAPL"
    assert res["status"] == "issues"


def test_missing_bar_fetched_successfully_is_not_flagged(SL):
    _drop_bar(SL, AAPL, S)
    f = Fetcher(insert={"AAPL": aapl_close(9)})
    res, issues = run(SL, fetcher=f)
    assert f.calls == ["AAPL"] and res["counts"]["bars_fetched"] == 1
    assert "missing_bar" not in kinds(issues) and res["status"] == "ok"


def test_fetch_budget_is_bounded(SL):
    _drop_bar(SL, AAPL, S)
    _drop_bar(SL, MSFT, S)
    f = Fetcher()
    with SL() as db:
        res = eod_verify.run_verification(db, S, fetcher=f, second_source=agree, universe=["MSFT"],
                                          fetch_budget=1, fetch_delay_s=0)
        ks = {i.kind for i in db.query(EodVerificationIssue).filter_by(run_id=res["run_id"])}
    assert f.calls == ["AAPL"]          # held ticker first
    assert "fetch_budget_exhausted" in ks


def test_missing_sessions_in_lookback_flagged(SL):
    _drop_bar(SL, MSFT, SESSIONS[4])
    _, issues = run(SL)
    gap = [i for i in issues if i[1] == "missing_sessions"]
    assert gap and gap[0][2] == "MSFT" and SESSIONS[4].isoformat() in gap[0][6]


def test_close_mismatch_flagged(SL):
    def off(syms, session):
        return {"AAPL": aapl_close(9) * 1.01, "MSFT": 409.0}

    res, issues = run(SL, second_source=off)
    mm = [i for i in issues if i[1] == "close_mismatch"]
    assert len(mm) == 1 and mm[0][0] == "critical" and mm[0][2] == "AAPL"
    assert mm[0][4] == pytest.approx(aapl_close(9) * 1.01) and mm[0][5] == aapl_close(9)
    # an unverified close is not used to verify the snapshot
    assert "unpriced_holding" in kinds(issues)


def test_within_tolerance_is_not_a_mismatch(SL):
    def close_enough(syms, session):
        return {"AAPL": aapl_close(9) * 1.0049, "MSFT": 409.0 * 0.9951}

    _, issues = run(SL, second_source=close_enough)
    assert "close_mismatch" not in kinds(issues)


def test_second_source_unavailable_is_info_only(SL):
    res, issues = run(SL, second_source=lambda syms, s: None)
    assert ("info", "second_source_unavailable") in {(i[0], i[1]) for i in issues}
    assert res["status"] == "ok"


def test_split_break_flagged(SL):
    with SL() as db:
        bar = db.query(PriceBar).filter(PriceBar.symbol_id == MSFT, PriceBar.timestamp == _bar_ts(SESSIONS[6])).one()
        bar.close = 80.0   # 405 -> 80: an unadjusted 1:5 split
        db.commit()
    _, issues = run(SL)
    sb = [i for i in issues if i[1] == "split_break"]
    assert sb and all(i[2] == "MSFT" and i[0] == "warning" for i in sb)
    assert SESSIONS[6].isoformat() in sb[0][6]


def test_retired_held_ticker_flagged(SL):
    with SL() as db:
        db.add(Portfolio(id=2, user_id=1, name="old", is_paper_trading=0, cash_balance=0.0, initial_cash=0.0))
        db.add(Transaction(id=10, portfolio_id=2, symbol_id=FB, transaction_type=TransactionType.BUY, quantity=1,
                           price=200, total_amount=200, fees=0, transaction_date=_txn_ts(SESSIONS[0])))
        db.add(Position(portfolio_id=2, symbol_id=FB, quantity=1, avg_cost_basis=200.0))
        db.add(PortfolioSnapshot(portfolio_id=2, snapshot_date=datetime(2026, 11, 24, tzinfo=timezone.utc),
                                 total_value=200, cash_balance=0, invested_value=200, cost_basis=200,
                                 total_pnl=0, missing_symbols="FB", source="job"))
        db.commit()
    f = Fetcher()
    _, issues = run(SL, fetcher=f)
    assert "FB" not in f.calls                       # no fetch budget spent on a dead ticker
    ret = [i for i in issues if i[1] == "retired_held_ticker"]
    assert ret and ret[0][2] == "FB" and ret[0][0] == "warning"
    assert not [i for i in issues if i[1] == "missing_bar" and i[2] == "FB"]
    unp = [i for i in issues if i[1] == "unpriced_holding" and i[2] == "FB"]
    assert unp and unp[0][0] == "warning" and unp[0][3] == 2
    assert ("warning", "snapshot_valued_at_cost") in {(i[0], i[1]) for i in issues if i[3] == 2}


# ── portfolios ───────────────────────────────────────────────────────────────

def test_realized_pnl_mismatch_flagged(SL):
    with SL() as db:
        db.get(Transaction, 2).realized_pnl = 35.0
        db.commit()
    _, issues = run(SL)
    r = [i for i in issues if i[1] == "realized_pnl_mismatch"]
    assert len(r) == 1 and r[0][0] == "critical" and r[0][4] == pytest.approx(40.0) and r[0][5] == 35.0


def test_position_and_cash_mismatch_flagged(SL):
    with SL() as db:
        pos = db.query(Position).filter_by(portfolio_id=1).one()
        pos.quantity = 7
        db.get(Portfolio, 1).cash_balance = 12.5
        db.commit()
    _, issues = run(SL)
    assert {"position_mismatch", "cash_mismatch"} <= kinds(issues, "critical")


def test_snapshot_mismatch_flagged(SL):
    with SL() as db:
        snap = db.query(PortfolioSnapshot).filter(PortfolioSnapshot.portfolio_id == 1,
                                                  PortfolioSnapshot.snapshot_date >= datetime(2026, 11, 24)).one()
        snap.total_value += 5.0
        db.commit()
    res, issues = run(SL)
    mm = [i for i in issues if i[1] == "snapshot_mismatch"]
    assert mm and mm[0][4] == pytest.approx(6 * aapl_close(9)) and mm[0][5] == pytest.approx(6 * aapl_close(9) + 5)
    assert res["status"] == "issues"


def test_snapshot_within_a_cent_is_fine(SL):
    with SL() as db:
        snap = db.query(PortfolioSnapshot).filter(PortfolioSnapshot.portfolio_id == 1,
                                                  PortfolioSnapshot.snapshot_date >= datetime(2026, 11, 24)).one()
        snap.total_value += 0.004
        snap.total_pnl += 0.004
        snap.daily_return += 0.004
        db.commit()
    _, issues = run(SL)
    assert "snapshot_mismatch" not in kinds(issues)


def test_unpriced_holding_flagged_not_valued_at_cost(SL):
    # No AAPL close for the session and the fetch fails: the recomputation
    # must not fall back to cost (600) and then "confirm" or "refute" the snapshot.
    _drop_bar(SL, AAPL, S)
    _, issues = run(SL)
    unp = [i for i in issues if i[1] == "unpriced_holding"]
    assert unp and unp[0][0] == "critical" and unp[0][2] == "AAPL" and unp[0][3] == 1
    assert "not valued at cost" in unp[0][6]
    assert "snapshot_mismatch" not in kinds(issues)


def test_expected_snapshot_never_uses_cost():
    from app.services.eod_verify.portfolios import LoadedPortfolio, expected_snapshot
    from app.services.portfolio_ledger import LedgerTxn

    t = LedgerTxn(id=1, symbol="XYZ", type="BUY", quantity=2, price=50, fees=0, date=_txn_ts(SESSIONS[0]))
    lp = LoadedPortfolio(SimpleNamespace(id=9, initial_cash=0), "tracked", [t])
    vals, unpriced = expected_snapshot(lp, S, {}, prev_value=100.0)
    assert vals is None and unpriced == ["XYZ"]
    vals, unpriced = expected_snapshot(lp, S, {"XYZ": 55.0}, prev_value=100.0)
    assert unpriced == [] and vals["total_value"] == 110 and vals["total_pnl"] == 10 and vals["daily_return"] == 10


def test_snapshot_on_non_trading_day_flagged(SL):
    with SL() as db:
        db.add(PortfolioSnapshot(portfolio_id=1, snapshot_date=datetime(2026, 11, 21, tzinfo=timezone.utc),
                                 total_value=1, cash_balance=0, invested_value=1, source="backfill"))
        db.commit()
    _, issues = run(SL)
    nt = [i for i in issues if i[1] == "snapshot_non_trading_day"]
    assert nt and "2026-11-21" in nt[0][6]


def test_unsupported_split_row_is_ledger_invalid(SL):
    with SL() as db:
        db.add(Transaction(id=3, portfolio_id=1, symbol_id=AAPL, transaction_type=TransactionType.SPLIT, quantity=2,
                           price=0, total_amount=0, fees=0, transaction_date=_txn_ts(SESSIONS[7])))
        db.commit()
    _, issues = run(SL)
    li = [i for i in issues if i[1] == "ledger_invalid"]
    assert li and li[0][0] == "critical" and li[0][3] == 1


def test_crash_marks_run_failed(SL, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db went away")

    monkeypatch.setattr(runner, "check_bars", boom)
    with SL() as db:
        res = eod_verify.run_verification(db, S, fetcher=Fetcher(), second_source=agree, universe=[])
        row = db.get(EodVerificationRun, res["run_id"])
        assert row.status == "failed" and "db went away" in row.counts["error"]


def test_issue_rows_are_capped_per_kind():
    from app.services.eod_verify.common import MAX_ISSUES_PER_KIND, Issue

    many = [Issue("warning", "missing_bar", f"x{i}", ticker=f"T{i}") for i in range(MAX_ISSUES_PER_KIND + 7)]
    out = runner.cap_issues(many)
    assert len(out) == MAX_ISSUES_PER_KIND + 1 and "7 more" in out[-1].detail


def test_admin_view_paginates_latest_run(SL):
    _drop_bar(SL, AAPL, S)
    run(SL)
    with SL() as db:
        v = eod_verify.admin_view(db, page=1, page_size=1)
        assert v["run"]["status"] == "issues" and len(v["runs"]) == 1
        assert v["total"] >= 2 and len(v["issues"]) == 1
        assert v["issues"][0]["severity"] == "critical"            # critical first
        crit = eod_verify.admin_view(db, severity="critical", page_size=200)
        assert crit["issues"] and all(i["severity"] == "critical" for i in crit["issues"])


# ── data_integrity probe ─────────────────────────────────────────────────────

def _run(status="ok", session=S, finished=None, counts=None):
    finished = finished or datetime(2026, 11, 24, 22, 20, tzinfo=timezone.utc)
    return SimpleNamespace(id=1, session_date=session, status=status, started_at=finished, finished_at=finished,
                           counts=counts or {})


def _at(*a):
    return datetime(*a, tzinfo=timezone.utc).timestamp()


def test_probe_states():
    from app.services.system_probes import data_integrity_status as st

    now = _at(2026, 11, 25, 9, 0)
    assert st(_run(), 0, 0, now).status == OK
    assert st(_run("issues"), 0, 3, now).status == DEGRADED
    assert st(_run("issues"), 2, 3, now).status == DOWN
    assert st(_run("failed", counts={"error": "x"}), 0, 0, now).status == DEGRADED
    assert st(None, 0, 0, now).status == DEGRADED
    # Run for Tue 11-24: fine until Wed 11-25 16:00 ET + 3h (= 2026-11-26 00:00 UTC), stale after.
    assert st(_run(), 0, 0, _at(2026, 11, 25, 23, 59)).status == OK
    assert st(_run(), 0, 0, _at(2026, 11, 26, 0, 1)).status == DEGRADED
    # Wed 11-25 run stays fresh over Thanksgiving: next session is Fri 11-27.
    wed = _run(session=date(2026, 11, 25), finished=datetime(2026, 11, 25, 22, 20, tzinfo=timezone.utc))
    assert st(wed, 0, 0, _at(2026, 11, 26, 23, 0)).status == OK


def test_probe_reads_latest_run_from_db(SL, monkeypatch):
    from app.db import database
    from app.services import system_probes
    from app.services.system_status import ProbeContext

    _drop_bar(SL, AAPL, S)
    run(SL)
    monkeypatch.setattr(database, "SessionLocal", SL)
    ctx = ProbeContext(now=lambda: _at(2026, 11, 25, 9, 0))
    res = asyncio.run(system_probes.probe_data_integrity(ctx))
    assert res.status == DOWN and res.meta["critical"] >= 1
    ids = [p.id for p in system_probes.default_probes()]
    assert "data_integrity" in ids


# ── snapshot job: positions marked at the verified close ─────────────────────

def test_snapshot_marks_positions_at_session_close(SL):
    with SL() as db:
        p = db.get(Portfolio, 1)
        # live quote is an after-hours print; the stored session bar wins
        ph.snapshot_today(db, p, {"AAPL": {"price": 999.0}}, today=S)
        db.commit()
        pos = db.query(Position).filter_by(portfolio_id=1).one()
        assert pos.current_price == aapl_close(9)
        assert pos.market_value == pytest.approx(6 * aapl_close(9))
        assert pos.unrealized_pnl == pytest.approx(6 * aapl_close(9) - 600)
        snap = db.query(PortfolioSnapshot).filter(PortfolioSnapshot.portfolio_id == 1,
                                                  PortfolioSnapshot.snapshot_date >= datetime(2026, 11, 24)).one()
        assert snap.total_value == pytest.approx(6 * aapl_close(9))
    # and the verification agrees with what the job wrote
    res, issues = run(SL)
    assert res["status"] == "ok", issues


def test_unpriced_position_gets_nulls_not_cost(SL):
    with SL() as db:
        pos = db.query(Position).filter_by(portfolio_id=1).one()
        pos.current_price, pos.market_value = 1.0, 1.0
        db.commit()
        ph.mark_positions(db, 1, lambda sym: None)
        db.commit()
        pos = db.query(Position).filter_by(portfolio_id=1).one()
        assert pos.current_price is None and pos.market_value is None and pos.unrealized_pnl is None


# ── session-bar finality (data_fetcher.last_completed_session_date) ──────────

def _utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


@pytest.mark.parametrize("at,expected", [
    # normal winter day (EST): close 16:00 ET = 21:00 UTC, final at 21:10 UTC
    (_utc(2026, 11, 24, 21, 9), date(2026, 11, 23)),
    (_utc(2026, 11, 24, 21, 10), date(2026, 11, 24)),
    # summer (EDT): close 20:00 UTC, final at 20:10 UTC
    (_utc(2026, 7, 15, 20, 9), date(2026, 7, 14)),
    (_utc(2026, 7, 15, 20, 10), date(2026, 7, 15)),
    # early close 13:00 ET on the day after Thanksgiving: final at 13:10 ET = 18:10 UTC
    (_utc(2026, 11, 27, 18, 9), date(2026, 11, 25)),
    (_utc(2026, 11, 27, 18, 10), date(2026, 11, 27)),
    # holiday (Thanksgiving) evening -> the day before
    (_utc(2026, 11, 26, 23, 0), date(2026, 11, 25)),
    # weekend -> Friday
    (_utc(2026, 11, 22, 18, 0), date(2026, 11, 20)),
    # still trading
    (_utc(2026, 11, 24, 15, 0), date(2026, 11, 23)),
])
def test_last_completed_session_date_uses_market_calendar(at, expected):
    from app.services.data_fetcher import last_completed_session_date

    assert last_completed_session_date(at) == expected


def test_settle_buffer_is_configurable(monkeypatch):
    from app.services.data_fetcher import last_completed_session_date

    monkeypatch.setenv("EOD_BAR_SETTLE_MIN", "30")
    assert last_completed_session_date(_utc(2026, 11, 24, 21, 20)) == date(2026, 11, 23)
    assert last_completed_session_date(_utc(2026, 11, 24, 21, 30)) == date(2026, 11, 24)


# ── post-close pipeline: held-bar ingest before the snapshot ─────────────────

from app.services.eod_verify import post_close as pc  # noqa: E402


def test_close_times_follow_dst_and_early_close():
    assert pc.close_utc(date(2026, 1, 15)) == _utc(2026, 1, 15, 21, 0)     # EST: 16:00 ET = 21:00 UTC
    assert pc.close_utc(date(2026, 7, 15)) == _utc(2026, 7, 15, 20, 0)     # EDT: 16:00 ET = 20:00 UTC
    assert pc.close_utc(date(2026, 11, 27)) == _utc(2026, 11, 27, 18, 0)   # early close 13:00 ET
    assert pc.close_utc(date(2026, 12, 24)) == _utc(2026, 12, 24, 18, 0)


def test_ingest_due_at_close_plus_settle():
    due, settle = pc.due_session, pc.settle_delay()
    assert settle == timedelta(minutes=10)
    assert due(_utc(2026, 1, 15, 21, 9), settle) is None
    assert due(_utc(2026, 1, 15, 21, 10), settle) == date(2026, 1, 15)
    assert due(_utc(2026, 7, 15, 20, 9), settle) is None
    assert due(_utc(2026, 7, 15, 20, 10), settle) == date(2026, 7, 15)
    assert due(_utc(2026, 11, 27, 18, 9), settle) is None
    assert due(_utc(2026, 11, 27, 18, 10), settle) == date(2026, 11, 27)
    assert due(_utc(2026, 1, 15, 21, 59), pc.SNAPSHOT_DEADLINE) is None
    assert due(_utc(2026, 1, 15, 22, 0), pc.SNAPSHOT_DEADLINE) == date(2026, 1, 15)
    assert due(_utc(2026, 11, 26, 22, 0), settle) is None                  # Thanksgiving


def test_post_close_ticks_noop_on_holiday(SL):
    state = pc.PostCloseState()
    f = Fetcher()
    calls = []
    with SL() as db:
        assert "skipped" in pc.tick_ingest(db, _utc(2026, 11, 26, 21, 10), state=state, fetcher=f,
                                           snapshot_runner=lambda db: calls.append(1))
        assert "skipped" in pc.tick_snapshot(db, _utc(2026, 11, 26, 22, 5), state=state,
                                             snapshot_runner=lambda db: calls.append(1))
    assert f.calls == [] and calls == [] and not state.snapshotted


def _daily_df(rows):
    import pandas as pd
    return pd.DataFrame([{"timestamp": pd.Timestamp(d, tz="America/New_York"), "open": c, "high": c,
                          "low": c, "close": c, "volume": 1000} for d, c in rows])


@pytest.fixture
def real_fetcher(monkeypatch):
    """The production DataFetcher path (sync_price_data_to_db with its
    session-final gate) with yfinance replaced by a fixed upstream frame and
    the clock pinned to ``clock["now"]``."""
    from app.services import data_fetcher as df_mod
    from app.services.eod_verify.bars import default_fetcher

    orig = df_mod.last_completed_session_date
    clock = {"now": None, "rows": []}
    monkeypatch.setattr(df_mod, "last_completed_session_date", lambda now_utc=None: orig(now_utc or clock["now"]))
    monkeypatch.setattr(df_mod.DataFetcher, "fetch_historical_data",
                        staticmethod(lambda *a, **k: _daily_df(clock["rows"])))
    return default_fetcher, clock


def _stored_close(SL, sid, d):
    lo = datetime(d.year, d.month, d.day)
    with SL() as db:
        row = db.query(PriceBar).filter(PriceBar.symbol_id == sid, PriceBar.timestamp >= lo,
                                        PriceBar.timestamp < lo + timedelta(days=1)).first()
        return None if row is None else row.close


def test_early_close_day_stores_bar_at_1310_et(SL, real_fetcher):
    fetcher, clock = real_fetcher
    D = date(2026, 11, 27)
    clock["rows"] = [(D.isoformat(), 123.0)]
    snaps = []
    state = pc.PostCloseState()
    with SL() as db:
        clock["now"] = _utc(2026, 11, 27, 18, 9)            # 13:09 ET
        assert "skipped" in pc.tick_ingest(db, clock["now"], state=state, fetcher=fetcher,
                                           snapshot_runner=lambda db: snaps.append(1) or {}, fetch_delay_s=0)
        fetcher(db, "AAPL", D - timedelta(days=7), D)       # the gate itself refuses the bar before 13:10
    assert _stored_close(SL, AAPL, D) is None
    with SL() as db:
        clock["now"] = _utc(2026, 11, 27, 18, 10)           # 13:10 ET
        res = pc.tick_ingest(db, clock["now"], state=state, fetcher=fetcher,
                             snapshot_runner=lambda db: snaps.append(1) or {}, fetch_delay_s=0)
    assert res["ingest"]["still_missing"] == [] and res["ingest"]["stored"] == 1
    assert _stored_close(SL, AAPL, D) == 123.0 and snaps == [1] and D in state.snapshotted


def test_normal_day_stores_bar_at_1610_et(SL, real_fetcher):
    fetcher, clock = real_fetcher
    _drop_bar(SL, AAPL, S)
    clock["rows"] = [(S.isoformat(), aapl_close(9))]
    snaps = []
    state = pc.PostCloseState()
    with SL() as db:
        clock["now"] = _utc(2026, 11, 24, 21, 5)            # 16:05 ET: not final yet
        fetcher(db, "AAPL", S - timedelta(days=7), S)
    assert _stored_close(SL, AAPL, S) is None
    with SL() as db:
        clock["now"] = _utc(2026, 11, 24, 21, 10)           # 16:10 ET
        res = pc.tick_ingest(db, clock["now"], state=state, fetcher=fetcher,
                             snapshot_runner=lambda db: snaps.append(1) or {}, fetch_delay_s=0)
    assert res["ingest"]["stored"] == 1 and snaps == [1]
    assert _stored_close(SL, AAPL, S) == aapl_close(9)


class LateFetcher(Fetcher):
    """Provider has no bar for the first ``late`` calls, then returns it."""

    def __init__(self, late, close):
        super().__init__()
        self.late, self.close = late, close

    def __call__(self, db, symbol, start, end):
        if len(self.calls) >= self.late:
            self.insert = {symbol: self.close}
        return super().__call__(db, symbol, start, end)


def test_bar_missing_on_first_tick_is_retried_then_snapshot(SL):
    _drop_bar(SL, AAPL, S)
    order = []
    state = pc.PostCloseState()
    f = LateFetcher(late=1, close=aapl_close(9))

    def snap(db):
        order.append("snapshot")
        return {}

    with SL() as db:
        r1 = pc.tick_ingest(db, _utc(2026, 11, 24, 21, 10), state=state, fetcher=f, snapshot_runner=snap,
                            fetch_delay_s=0)
        assert r1["waiting"] == ["AAPL"] and order == []
        r2 = pc.tick_ingest(db, _utc(2026, 11, 24, 21, 15), state=state, fetcher=f, snapshot_runner=snap,
                            fetch_delay_s=0)
        assert r2["ingest"]["stored"] == 1 and r2["fallback_live_quotes"] == [] and order == ["snapshot"]
        # later ticks and the fallback do nothing more for this session
        assert "skipped" in pc.tick_ingest(db, _utc(2026, 11, 24, 21, 20), state=state, fetcher=f,
                                           snapshot_runner=snap)
        assert "skipped" in pc.tick_snapshot(db, _utc(2026, 11, 24, 22, 0), state=state, snapshot_runner=snap)
    assert f.calls == ["AAPL", "AAPL"] and order == ["snapshot"]
    assert _stored_close(SL, AAPL, S) == aapl_close(9)


def test_provider_never_returns_bar_snapshot_at_close_plus_60(SL, caplog):
    _drop_bar(SL, AAPL, S)
    state = pc.PostCloseState()
    f = Fetcher()
    snaps = []
    with SL() as db:
        for minute in range(10, 60, 5):                     # 21:10 .. 21:55 UTC: keep retrying
            r = pc.tick_ingest(db, _utc(2026, 11, 24, 21, minute), state=state, fetcher=f,
                               snapshot_runner=lambda db: snaps.append(1) or {}, fetch_delay_s=0)
            assert r["waiting"] == ["AAPL"]
        assert snaps == []
        with caplog.at_level("WARNING", logger="app.services.eod_verify.post_close"):
            r = pc.tick_ingest(db, _utc(2026, 11, 24, 22, 0), state=state, fetcher=f,
                               snapshot_runner=lambda db: snaps.append(1) or {}, fetch_delay_s=0)
    assert snaps == [1] and r["fallback_live_quotes"] == ["AAPL"]
    assert any("live quotes" in m and "AAPL" in m for m in caplog.messages)
    assert len(f.calls) == 11
    # ... and the 22:15 verification makes it visible
    _, issues = run(SL)
    assert ("critical", "missing_bar", "AAPL") in {i[:3] for i in issues}


def test_snapshot_fallback_runs_when_ingest_did_not(SL):
    state = pc.PostCloseState()
    calls = []
    with SL() as db:
        assert "skipped" in pc.tick_snapshot(db, _utc(2026, 11, 24, 21, 59), state=state,
                                             snapshot_runner=lambda db: calls.append(1) or {})
        res = pc.tick_snapshot(db, _utc(2026, 11, 24, 22, 0), state=state,
                               snapshot_runner=lambda db: calls.append(1) or {})
    assert "snapshot" in res and calls == [1] and S in state.snapshotted


def test_ingest_skips_retired_and_already_stored(SL):
    with SL() as db:
        db.add(Portfolio(id=2, user_id=1, name="old", is_paper_trading=0, cash_balance=0.0, initial_cash=0.0))
        db.add(Transaction(id=10, portfolio_id=2, symbol_id=FB, transaction_type=TransactionType.BUY, quantity=1,
                           price=200, total_amount=200, fees=0, transaction_date=_txn_ts(SESSIONS[0])))
        db.commit()
        f = Fetcher()
        res = pc.ingest_held_bars(db, S, fetcher=f, fetch_delay_s=0)
    assert f.calls == [] and res["missing"] == 0     # AAPL already stored, FB retired


def _after_hours_snapshot(db):
    # the live quote is an after-hours print far from the close
    return ph.run_daily_snapshots(db, lambda syms: {s: {"price": 999.0} for s in syms}, today=S)


def test_clean_night_end_to_end_has_zero_snapshot_mismatch(SL, real_fetcher):
    """No bar stored at the close and an after-hours quote of 999: the chain
    stores the bar through the real DataFetcher gate at 16:10 ET, the snapshot
    marks at it, and the 22:15 verification finds nothing."""
    fetcher, clock = real_fetcher
    _drop_bar(SL, AAPL, S)
    with SL() as db:
        db.query(PortfolioSnapshot).filter(PortfolioSnapshot.snapshot_date >= datetime(2026, 11, 24)).delete()
        db.commit()
    clock["rows"] = [(S.isoformat(), aapl_close(9))]
    clock["now"] = _utc(2026, 11, 24, 21, 10)
    state = pc.PostCloseState()
    with SL() as db:
        res = pc.tick_ingest(db, clock["now"], state=state, fetcher=fetcher,
                             snapshot_runner=_after_hours_snapshot, fetch_delay_s=0)
        assert res["fallback_live_quotes"] == []
        snap = db.query(PortfolioSnapshot).filter(PortfolioSnapshot.portfolio_id == 1,
                                                  PortfolioSnapshot.snapshot_date >= datetime(2026, 11, 24)).one()
        assert snap.total_value == pytest.approx(6 * aapl_close(9)) and not snap.missing_symbols
    verify_fetcher = Fetcher()
    res, issues = run(SL, fetcher=verify_fetcher)
    assert verify_fetcher.calls == []                       # nothing left to fetch at 22:15
    assert "snapshot_mismatch" not in kinds(issues)
    assert res["status"] == "ok", issues

