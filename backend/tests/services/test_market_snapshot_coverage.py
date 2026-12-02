"""Market snapshot: honest coverage, same-session quotes only, restart keeps the last good snapshot."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.models.quote_snapshot import QuoteSnapshot
from app.services import market_snapshot as ms
from app.services.market_snapshot import MarketSnapshotService, build_snapshot, latest_session_date

UNIVERSE = [(f"S{i:02d}", f"Stock {i}", "Tech" if i % 2 else "Energy") for i in range(40)]

# Wednesday 2026-12-02 15:00 UTC = 10:00 ET, regular session
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
TODAY_TRADE = "2026-12-02T14:30:00+00:00"
YESTERDAY_TRADE = "2026-12-01T20:59:00+00:00"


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
    assert fresh.usable == 1 and old.usable == 0


def test_payload_flags_partial_and_complete():
    full = build_snapshot(UNIVERSE, {f"S{i:02d}": _q(i) for i in range(40)}, now=NOW).meta()
    assert full["partial"] is False and full["usable_quotes"] == 40 and full["universe_size"] == 40
    assert full["coverage"] == 1.0 and full["coverage_threshold"] == ms.PARTIAL_COVERAGE_THRESHOLD
    part = build_snapshot(UNIVERSE, {f"S{i:02d}": _q(i) for i in range(20)}, now=NOW).meta()
    assert part["partial"] is True and part["usable_quotes"] == 20 and part["coverage"] == 0.5
    edge = build_snapshot(UNIVERSE, {f"S{i:02d}": _q(i) for i in range(36)}, now=NOW).meta()   # exactly 90%
    assert edge["partial"] is False


def test_partial_refresh_keeps_previous_same_session_quotes():
    now = datetime.now(timezone.utc)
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
    now = datetime.now(timezone.utc)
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
    now = datetime.now(timezone.utc)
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
    old = datetime.now(timezone.utc) - timedelta(days=3)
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
    now = datetime.now(timezone.utc)
    rows = [(f"S{i:02d}", _q(i, now.isoformat()), now) for i in range(40)]
    svc = MarketSnapshotService(UNIVERSE, session_factory=_factory(rows), fetch_quotes=lambda s: {},
                                ttl_fn=lambda: 3600, store=store)
    asyncio.run(svc.get())
    before = store.d[ms.PERSIST_KEY]
    partial = build_snapshot(UNIVERSE, {"S01": _q(1, now.isoformat())}, now=now)
    svc._persisted_mono = -1e9
    asyncio.run(svc._persist(partial, {}, {}))
    assert store.d[ms.PERSIST_KEY] is before
