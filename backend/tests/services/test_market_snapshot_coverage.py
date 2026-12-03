"""Market snapshot: honest coverage, same-session quotes only, restart keeps the last good snapshot."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.models.quote_snapshot import QuoteSnapshot
from app.services import canonical_quote as cq
from app.services import market_snapshot as ms
from app.services import quote_freshness as qf
from app.services.market_snapshot import MarketSnapshotService, build_snapshot, latest_session_date

UNIVERSE = [(f"S{i:02d}", f"Stock {i}", "Tech" if i % 2 else "Energy") for i in range(40)]

# Wednesday 2026-12-02 15:00 UTC = 10:00 ET, regular session
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
TODAY_TRADE = "2026-12-02T14:30:00+00:00"
YESTERDAY_TRADE = "2026-12-01T20:59:00+00:00"


@pytest.fixture(autouse=True)
def _regular_session_clock(monkeypatch):
    """Pin the quote clock to NOW (regular session): a refresh only runs when the market is open
    or the snapshot is not current, so tests that expect one must not depend on the real time."""
    monkeypatch.setattr(qf, "_now", lambda: NOW)
    monkeypatch.setattr(cq, "_now", lambda: NOW)


def _q(i, market_time=TODAY_TRADE, pct=None):
    pct = (i - 20) * 0.4 if pct is None else pct
    return {"symbol": f"S{i:02d}", "price": 100 + i, "change": pct, "change_percent": pct, "volume": 1000,
            "market_time": market_time}


def _factory(rows):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine, tables=[QuoteSnapshot.__table__])
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = Session()
    for sym, payload, fetched in rows:
        db.add(QuoteSnapshot(symbol=sym, payload=payload, fetched_at=fetched, ttl_seconds=60))
    db.commit()
    db.close()
    return Session


class MemStore:
    def __init__(self):
        self.d = {}

    async def get(self, k):
        return self.d.get(k)

    async def set(self, k, v, ttl=60):
        import json
        self.d[k] = json.loads(json.dumps(v, default=str))


def test_latest_session_date_rules():
    assert str(latest_session_date(NOW)) == "2026-12-02"                       # open: today
    assert str(latest_session_date(datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc))) == "2026-12-01"   # pre-open
    assert str(latest_session_date(datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc))) == "2026-12-04"   # Saturday
    assert str(latest_session_date(datetime(2026, 12, 2, 23, 0, tzinfo=timezone.utc))) == "2026-12-02"    # after close


def test_previous_session_quotes_are_not_ranked_but_counted():
    quotes = {f"S{i:02d}": _q(i, YESTERDAY_TRADE if i < 10 else TODAY_TRADE) for i in range(40)}
    snap = build_snapshot(UNIVERSE, quotes, now=NOW)
    assert snap.usable == 30 and snap.stale_session == 10
    assert not ({"S00", "S05"} & {r.symbol for r in snap.rows})
    assert not ({"S00", "S05"} & {r.symbol for r in snap.gainers(50) + snap.losers(50)})


def test_same_session_previous_quote_is_kept_after_close_and_over_weekend():
    friday_close = "2026-12-04T20:59:00+00:00"
    quotes = {f"S{i:02d}": _q(i, friday_close) for i in range(40)}
    sat = datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)
    assert build_snapshot(UNIVERSE, quotes, now=sat).usable == 40


def test_quote_without_market_time_uses_fetch_time_for_session():
    q = {"price": 10, "change_percent": 1.0}
    fresh = build_snapshot([("A", "A", "X")], {"A": q}, {"A": NOW - timedelta(minutes=5)}, now=NOW)
    old = build_snapshot([("A", "A", "X")], {"A": q}, {"A": NOW - timedelta(days=1)}, now=NOW)
    assert fresh.usable == 1 and fresh.session_date.isoformat() == "2026-12-02" and not fresh.previous_session
    assert old.usable == 1 and old.previous_session and old.session_date.isoformat() == "2026-12-01"
    older = build_snapshot([("A", "A", "X")], {"A": q}, {"A": NOW - timedelta(days=3)}, now=NOW)
    assert older.usable == 0


def test_payload_flags_partial_and_complete():
    full = build_snapshot(UNIVERSE, {f"S{i:02d}": _q(i) for i in range(40)}, now=NOW).meta()
    assert full["partial"] is False and full["usable_quotes"] == 40 and full["universe_size"] == 40
    assert full["coverage"] == 1.0 and full["coverage_threshold"] == ms.PARTIAL_COVERAGE_THRESHOLD
    part = build_snapshot(UNIVERSE, {f"S{i:02d}": _q(i) for i in range(20)}, now=NOW).meta()
    assert part["partial"] is True and part["usable_quotes"] == 20 and part["coverage"] == 0.5
    edge = build_snapshot(UNIVERSE, {f"S{i:02d}": _q(i) for i in range(36)}, now=NOW).meta()   # exactly 90%
    assert edge["partial"] is False


def test_partial_refresh_keeps_previous_same_session_quotes():
    now = NOW
    rows = [(f"S{i:02d}", _q(i, now.isoformat()), now - timedelta(hours=1)) for i in range(40)]
    fetched = []

    async def fetch(symbols):
        fetched.append(list(symbols))
        return {s: {**_q(int(s[1:]), now.isoformat(), 9.0), "symbol": s} for s in symbols[:10]}   # only 10 answer

    svc = MarketSnapshotService(UNIVERSE, session_factory=_factory(rows), fetch_quotes=fetch, ttl_fn=lambda: 60,
                                rebuild_every=0.0, refresh_chunk=40, store=MemStore())

    async def run():
        await svc.get()
        await asyncio.sleep(0.5)
        return await svc.get()
    snap = asyncio.run(run())
    assert fetched, "expired rows must be refreshed"
    assert snap.usable == 40, "symbols the provider did not answer keep their previous quote"
    assert snap.partial is False


def test_refresh_continues_with_stalest_symbols_after_deadline(monkeypatch):
    now = NOW
    rows = [(f"S{i:02d}", _q(i, now.isoformat()), now - timedelta(hours=1 + i)) for i in range(40)]
    seen = []

    async def fetch(symbols):
        seen.append(list(symbols))
        await asyncio.sleep(0.05)
        return {}

    clock = {"t": 0.0}

    def tick():
        clock["t"] += 1.0
        return clock["t"]

    svc = MarketSnapshotService(UNIVERSE, session_factory=_factory(rows), fetch_quotes=fetch, ttl_fn=lambda: 60,
                                rebuild_every=0.0, refresh_chunk=10, refresh_concurrency=1,
                                refresh_deadline=3.0, store=MemStore(), clock=tick)

    async def run():
        await svc.get()
        await asyncio.sleep(0.8)
    asyncio.run(run())
    assert seen, "a refresh ran"
    first = seen[0]
    assert first[0] == "S39", "stalest (oldest fetch) goes first"
    assert svc._last_pass_partial is True


def test_restart_loads_persisted_snapshot_with_its_real_time():
    store = MemStore()
    now = NOW
    rows = [(f"S{i:02d}", _q(i, now.isoformat()), now) for i in range(40)]
    svc1 = MarketSnapshotService(UNIVERSE, session_factory=_factory(rows), fetch_quotes=lambda s: {},
                                 ttl_fn=lambda: 3600, store=store)
    snap1 = asyncio.run(svc1.get())
    assert not snap1.partial and ms.PERSIST_KEY in store.d
    assert len(store.d[ms.PERSIST_KEY]["rows"]) <= ms.PERSIST_MAX_ROWS

    # "restart": new service, empty DB (cold), same Redis
    async def no_fetch(symbols):
        return {}
    svc2 = MarketSnapshotService(UNIVERSE, session_factory=_factory([]), fetch_quotes=no_fetch,
                                 ttl_fn=lambda: 3600, store=store)

    async def first():
        return await svc2.get()
    snap2 = asyncio.run(first())
    assert snap2.restored is True and snap2.usable == 40
    assert abs((snap2.built_at - snap1.built_at).total_seconds()) < 1
    assert snap2.meta()["restored"] is True and snap2.meta()["as_of"] == snap1.built_at.isoformat()


def test_restored_snapshot_drops_rows_from_an_older_session():
    store = MemStore()
    old = NOW - timedelta(days=3)
    store.d[ms.PERSIST_KEY] = {"v": 1, "built_at": old.isoformat(), "universe_size": 40,
                               "rows": [[f"S{i:02d}", {"price": 10, "change_percent": 1.0,
                                                       "market_time": old.isoformat()}, old.isoformat()]
                                        for i in range(40)]}
    svc = MarketSnapshotService(UNIVERSE, session_factory=_factory([]), fetch_quotes=lambda s: {},
                                ttl_fn=lambda: 60, store=store)
    snap = asyncio.run(svc._restore())
    assert snap is not None and snap.usable == 0 and snap.stale_session == 40 and snap.partial


def test_partial_snapshot_never_overwrites_the_persisted_complete_one():
    store = MemStore()
    now = NOW
    rows = [(f"S{i:02d}", _q(i, now.isoformat()), now) for i in range(40)]
    svc = MarketSnapshotService(UNIVERSE, session_factory=_factory(rows), fetch_quotes=lambda s: {},
                                ttl_fn=lambda: 3600, store=store)
    asyncio.run(svc.get())
    before = store.d[ms.PERSIST_KEY]
    partial = build_snapshot(UNIVERSE, {"S01": _q(1, now.isoformat())}, now=now)
    svc._persisted_mono = -1e9
    asyncio.run(svc._persist(partial, {}, {}))
    assert store.d[ms.PERSIST_KEY] is before


# ── the open of the day: never an almost empty ranking ─────────────────────

def _et(y, m, d, hh, mm, ss=0):
    from zoneinfo import ZoneInfo
    return datetime(y, m, d, hh, mm, ss, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)


def _qs(n_today, n_prev, today_iso, prev_iso, total=40):
    out = {}
    for i in range(total):
        if i < n_today:
            out[f"S{i:02d}"] = _q(i, today_iso)
        elif i < n_today + n_prev:
            out[f"S{i:02d}"] = _q(i, prev_iso)
    return out


def test_open_0930_with_only_yesterdays_quotes_serves_the_previous_session():
    now = _et(2026, 12, 2, 9, 30, 5)                 # Wednesday, 5 s after the open
    snap = build_snapshot(UNIVERSE, _qs(0, 40, "2026-12-02T14:29:59+00:00", "2026-12-01T20:59:00+00:00"), now=now)
    assert snap.previous_session is True and snap.session_date.isoformat() == "2026-12-01"
    assert snap.usable == 40 and snap.partial, "yesterday's ranking is not complete for today"
    m = snap.meta()
    assert m["partial"] is True and m["previous_session"] is True and m["session_date"] == "2026-12-01"
    assert len(snap.gainers(50)) > 0 and len(snap.losers(50)) > 0


def test_0945_with_60_percent_of_today_ranks_today_and_says_partial():
    now = _et(2026, 12, 2, 9, 45)
    snap = build_snapshot(UNIVERSE, _qs(24, 16, "2026-12-02T14:40:00+00:00", "2026-12-01T20:59:00+00:00"), now=now)
    assert snap.previous_session is False and snap.session_date.isoformat() == "2026-12-02"
    assert snap.usable == 24 and snap.partial and snap.stale_session == 16
    assert not ({"S30", "S35"} & {r.symbol for r in snap.rows}), "yesterday's rows are not mixed in"


def test_0945_with_30_percent_of_today_keeps_the_previous_session():
    now = _et(2026, 12, 2, 9, 45)
    quotes = _qs(12, 0, "2026-12-02T14:40:00+00:00", "x")
    quotes.update({f"S{i:02d}": _q(i, "2026-12-01T20:59:00+00:00") for i in range(12, 30)})
    snap = build_snapshot(UNIVERSE, quotes, now=now)
    assert snap.previous_session and snap.usable == 18          # only yesterday's, as it was


def test_monday_premarket_describes_friday_and_is_not_labelled_previous():
    now = _et(2026, 11, 30, 8, 0)                    # Monday 08:00 ET, pre-market
    snap = build_snapshot(UNIVERSE, _qs(0, 40, "x", "2026-11-27T18:00:00+00:00"), now=now)
    assert snap.session_date.isoformat() == "2026-11-27" and snap.previous_session is False and snap.usable == 40


def test_holiday_describes_the_last_trading_day():
    now = _et(2026, 11, 26, 11, 0)                   # Thanksgiving
    snap = build_snapshot(UNIVERSE, _qs(0, 40, "x", "2026-11-25T21:00:00+00:00"), now=now)
    assert snap.session_date.isoformat() == "2026-11-25" and snap.previous_session is False and snap.usable == 40


def test_requests_do_not_wait_on_a_refresh_when_a_snapshot_exists():
    now = NOW
    rows = [(f"S{i:02d}", _q(i, now.isoformat()), now - timedelta(hours=2)) for i in range(5)]   # < 12 rows
    started = []

    async def slow(symbols):
        started.append(1)
        await asyncio.sleep(5)
        return {}
    svc = MarketSnapshotService(UNIVERSE, session_factory=_factory(rows), fetch_quotes=slow, ttl_fn=lambda: 60,
                                rebuild_every=0.0, store=MemStore())

    async def run():
        await svc.get()                       # first call: 5 usable rows, nothing to wait for but the DB read
        t0 = asyncio.get_running_loop().time()
        snap = await svc.get(force_refresh=True)
        return snap, asyncio.get_running_loop().time() - t0
    snap, took = asyncio.run(run())
    assert took < 1.0 and snap.usable == 5


def test_snapshot_is_rebuilt_after_every_chunk():
    now = NOW
    rows = [(f"S{i:02d}", _q(i, now.isoformat()), now - timedelta(hours=1)) for i in range(40)]
    seen = []

    async def fetch(symbols):
        return {s: {**_q(int(s[1:]), now.isoformat(), 5.0), "symbol": s} for s in symbols}
    svc = MarketSnapshotService(UNIVERSE, session_factory=_factory(rows), fetch_quotes=fetch, ttl_fn=lambda: 60,
                                rebuild_every=999, refresh_chunk=10, refresh_concurrency=1, store=MemStore())
    orig = svc._rebuild

    async def counting():
        out = await orig()
        seen.append(out.newest_quote_at)
        return out
    svc._rebuild = counting

    async def run():
        await svc.get()
        svc._built_mono = 0
        await svc._maybe_schedule_refresh(force=True)
    asyncio.run(run())
    assert len(seen) >= 1 + 4 + 1


def test_dead_symbols_are_excluded_from_the_denominator():
    now = NOW
    quotes = {f"S{i:02d}": _q(i) for i in range(30)}
    old = (now - timedelta(days=20)).isoformat()
    evidence = {"count": 4, "days": ["2026-11-29", "2026-11-30", "2026-12-01"], "last_at": now.isoformat()}
    quotes.update({f"S{i:02d}": {**_q(i), "market_time": old, "refresh_failures": evidence}
                   for i in range(30, 38)})   # 8 dead: old print AND repeated real attempts found nothing newer
    snap = build_snapshot(UNIVERSE, quotes, now=now)
    assert snap.dead_symbols == 8 and snap.usable == 30
    assert snap.coverage == round(30 / 32, 4) and snap.partial is False      # 93.75% of the live universe (75% of all 40 would be partial)
    assert snap.meta()["excluded_symbols"] == 8


def test_persist_is_off_the_request_path_and_only_marked_when_it_succeeded():
    class FailingStore(MemStore):
        async def set_strict(self, k, v, ttl=60):
            return False
    store = FailingStore()
    now = NOW
    rows = [(f"S{i:02d}", _q(i, now.isoformat()), now) for i in range(40)]
    svc = MarketSnapshotService(UNIVERSE, session_factory=_factory(rows), fetch_quotes=lambda s: {},
                                ttl_fn=lambda: 3600, store=store)

    async def run():
        snap = await svc.get()
        await svc._persist_task
        return snap
    snap = asyncio.run(run())
    assert not snap.partial and svc._persisted_mono < 0, "a failed write is not recorded as persisted"


def test_two_first_requests_do_not_let_the_restored_copy_overwrite_a_rebuild():
    store = MemStore()
    now = NOW
    old = now - timedelta(minutes=1)
    store.d[ms.PERSIST_KEY] = {"v": 1, "built_at": old.isoformat(), "universe_size": 40, "rows": [
        [f"S{i:02d}", {"price": 1.0, "change_percent": 1.0, "market_time": now.isoformat()}, now.isoformat()]
        for i in range(40)]}
    rows = [(f"S{i:02d}", _q(i, now.isoformat()), now) for i in range(40)]
    svc = MarketSnapshotService(UNIVERSE, session_factory=_factory(rows), fetch_quotes=lambda s: {},
                                ttl_fn=lambda: 3600, store=store, rebuild_every=0.0)

    async def run():
        a, b = await asyncio.gather(svc.get(), svc.get())
        await asyncio.sleep(0.2)
        return svc._snapshot
    snap = asyncio.run(run())
    assert snap.restored is False, "the rebuilt snapshot must win over the restored one"


# ── outage: bounded fan-out and backoff ────────────────────────────────────

class _Counting:
    """Stands in for the providers: counts batch and per-symbol calls and their concurrency."""

    def __init__(self, monkeypatch, batch_fails=True):
        from app.services import public_client as pc, quote_cache as qc
        self.batch_calls = 0
        self.chain_calls = 0
        self.running = 0
        self.max_running = 0
        outer = self

        async def get_quotes(self_, symbols):
            outer.batch_calls += 1
            if batch_fails:
                raise RuntimeError("Public.com down")
            return {}
        monkeypatch.setattr(pc.PublicClient, "get_quotes", get_quotes)

        async def fetch_quote(self_, symbol):
            outer.chain_calls += 1
            outer.running += 1
            outer.max_running = max(outer.max_running, outer.running)
            await asyncio.sleep(0.01)
            outer.running -= 1
            return None
        monkeypatch.setattr(qc.QuoteCacheService, "_fetch_quote", fetch_quote)

        async def tv(symbols):
            return {}
        import app.services.tradingview_fetcher as tvf
        monkeypatch.setattr(tvf.TradingViewFetcher, "get_quotes_bulk", staticmethod(tv))


def _big_universe(n=700):
    return [(f"X{i:03d}", f"X{i}", "Tech") for i in range(n)]


def test_outage_bounds_the_per_symbol_fan_out(monkeypatch):
    c = _Counting(monkeypatch)
    uni = _big_universe()
    now = NOW
    rows = [(s, {"price": 10.0, "change_percent": 1.0, "market_time": now.isoformat()}, now - timedelta(hours=3))
            for s, _, _ in uni]
    svc = MarketSnapshotService(uni, session_factory=_factory(rows), ttl_fn=lambda: 60, store=MemStore(),
                                refresh_chunk=100, refresh_concurrency=2)

    async def run():
        await svc.get()
        await svc._maybe_schedule_refresh(force=True)
    asyncio.run(run())
    assert c.batch_calls <= 2, "after the first failures the batch provider is not asked again this pass"
    assert c.chain_calls <= ms.FALLBACK_STALEST_LIMIT, "fallback limited to the stalest symbols"
    assert c.max_running <= ms.FALLBACK_CONCURRENCY


def test_fallback_concurrency_is_bounded_process_wide(monkeypatch):
    c = _Counting(monkeypatch, batch_fails=False)      # batch answers nothing: every symbol is "missing"
    uni = _big_universe(120)

    async def run():
        svc = MarketSnapshotService(uni, session_factory=_factory([]), ttl_fn=lambda: 60, store=MemStore())
        # two chunks at once, both with gaps, outside an outage
        svc._pass.batch_failed = False

        async def chunk(syms):
            monkeypatch.setattr("app.services.market_snapshot.FALLBACK_STALEST_LIMIT", 10_000)
            return await svc._fetch_default(syms)
        await asyncio.gather(chunk([s for s, _, _ in uni[:60]]), chunk([s for s, _, _ in uni[60:]]))
    asyncio.run(run())
    assert c.max_running <= ms.FALLBACK_CONCURRENCY


def test_failed_passes_back_off_exponentially_and_force_cannot_bypass_it(monkeypatch):
    c = _Counting(monkeypatch)
    clock = {"t": 1000.0}
    uni = _big_universe(50)
    now = NOW
    rows = [(s, {"price": 10.0, "change_percent": 1.0, "market_time": now.isoformat()}, now - timedelta(hours=3))
            for s, _, _ in uni]
    svc = MarketSnapshotService(uni, session_factory=_factory(rows), ttl_fn=lambda: 60, store=MemStore(),
                                rebuild_every=0.0, clock=lambda: clock["t"])

    async def passes():
        await svc.get()
        if svc._refresh_task is not None:      # the first request's own pass (the rebuild decides now)
            await svc._refresh_task
        svc._fail_streak, svc._backoff_until = 0, -1e9      # start the sequence from a clean state
        waits = []
        for n in range(6):
            clock["t"] += 2000                         # far beyond any backoff: only backoff can refuse
            before = clock["t"]
            task = svc._maybe_schedule_refresh(force=True)
            assert task is not None, f"pass {n} should start"
            await task
            waits.append(svc._backoff_until - clock["t"])
            # inside the backoff window nothing starts, forced or not
            clock["t"] += waits[-1] - 1
            assert svc._maybe_schedule_refresh(force=True) is None
            assert svc._maybe_schedule_refresh() is None
        return waits
    waits = asyncio.run(passes())
    assert [round(w) for w in waits] == [60, 120, 240, 480, 900, 900]


def test_a_good_pass_resets_the_backoff():
    svc = MarketSnapshotService(UNIVERSE, session_factory=_factory([]), fetch_quotes=lambda s: {}, store=MemStore(),
                                clock=lambda: 50.0)
    svc._note_pass_result(100, 0)
    svc._note_pass_result(100, 5)
    assert svc._fail_streak == 2
    svc._note_pass_result(100, 90)
    assert svc._fail_streak == 0 and svc._backoff_until < 0
