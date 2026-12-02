"""Quotes are fresh by PRINT time. An old print answered again must not look freshly fetched
(prod 2026-12-02: every row fetched_at < 2 h old, 612 of 727 prints days to weeks old)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.models.quote_snapshot import QuoteSnapshot
from app.services import canonical_quote as cq
from app.services import market_snapshot as ms
from app.services import quote_freshness as qf
from app.services.market_snapshot import MarketSnapshotService, build_snapshot

# Wednesday 2026-12-02 03:21 UTC: closed; the latest regular session is Tuesday 2026-12-01.
NOW = datetime(2026, 12, 2, 3, 21, tzinfo=timezone.utc)
LATEST_CLOSE = "2026-12-01T21:00:00+00:00"
OLD_CLOSE = "2026-11-20T21:00:00+00:00"
OLD_PRINT = "2026-11-23T06:51:15+00:00"      # an overnight-venue trade, days old


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr(qf, "_now", lambda: NOW)
    monkeypatch.setattr(cq, "_now", lambda: NOW)


def _factory(rows):
    # a file database: the service reads and writes from worker threads, which a single shared in-memory
    # connection would interleave
    import os
    import tempfile
    path = os.path.join(tempfile.mkdtemp(), "q.db")
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine, tables=[QuoteSnapshot.__table__])
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = Session()
    for sym, payload, fetched in rows:
        db.add(QuoteSnapshot(symbol=sym, payload=payload, fetched_at=fetched, ttl_seconds=600))
    db.commit()
    db.close()
    return Session


def _row(session_factory, symbol):
    db = session_factory()
    try:
        r = db.query(QuoteSnapshot).filter(QuoteSnapshot.symbol == symbol).one()
        return dict(r.payload), r.fetched_at.replace(tzinfo=timezone.utc)
    finally:
        db.close()


def stored_stale(symbol="YUM", market_time=OLD_CLOSE, price=160.7, **extra):
    """A canonical payload as production holds it: regular close of an old session."""
    return {"symbol": symbol, "price": price, "change": 1.37, "change_percent": 0.86, "previous_close": 159.33,
            "market_time": market_time, "as_of": market_time, "timestamp": OLD_PRINT, "data_source": "public.com",
            "quote_version": cq.QUOTE_VERSION, "stale": True, "regular": {"price": price}, **extra}


def public_overnight(symbol="YUM", price=160.7):
    """What PublicClient.get_quotes returns when Public's `last` is an old overnight print."""
    return {"symbol": symbol, "price": price, "change": 1.37, "change_percent": 0.86, "previous_close": 159.33,
            "public_previous_close": 159.33, "public_one_day_change": 1.37, "volume": 1000,
            "timestamp": OLD_PRINT, "market_time": OLD_PRINT, "data_source": "public.com",
            "session": "overnight", "reference_close_date": "2026-11-20", "reference_close": price,
            "reference_prior_close": 159.33}


def public_fresh(symbol="NVDA", price=156.67):
    return {"symbol": symbol, "price": price, "change": 4.12, "change_percent": 2.7, "previous_close": 152.55,
            "volume": 1000, "timestamp": "2026-12-02T03:14:41+00:00", "market_time": "2026-12-02T03:14:41+00:00",
            "data_source": "public.com", "session": "overnight", "reference_close_date": "2026-12-01",
            "reference_close": price, "reference_prior_close": 152.55}


class Providers:
    """Fake batch provider + fake per-symbol chain; counts calls, no network."""

    def __init__(self, monkeypatch, batch=None, chain=None):
        from app.services import public_client as pc, quote_cache as qc
        self.batch_calls: list = []
        self.chain_calls: list = []
        batch = batch or {}
        chain = chain or {}

        async def get_quotes(self_, symbols):
            self.batch_calls.append(list(symbols))
            return {s: dict(batch[s]) for s in symbols if s in batch}
        monkeypatch.setattr(pc.PublicClient, "get_quotes", get_quotes)

        async def fetch_quote(self_, symbol):
            self.chain_calls.append(symbol)
            q = chain.get(symbol)
            return cq.canonicalize(dict(q)) if q else None
        monkeypatch.setattr(qc.QuoteCacheService, "_fetch_quote", fetch_quote)

        async def tv(symbols):
            return {}
        import app.services.tradingview_fetcher as tvf
        monkeypatch.setattr(tvf.TradingViewFetcher, "get_quotes_bulk", staticmethod(tv))


def yahoo_close(symbol, price=162.1):
    return {"symbol": symbol, "price": price, "change": 1.4, "change_percent": 0.87, "previous_close": 160.7,
            "market_time": LATEST_CLOSE, "timestamp": NOW.isoformat(), "data_source": "yahoo_direct"}


def run_pass(svc, symbols):
    async def go():
        return await svc._refresh(list(symbols))
    return asyncio.run(go())


def make_service(factory, universe, **kw):
    kw.setdefault("ttl_fn", lambda: 600)
    kw.setdefault("store", type("S", (), {"get": staticmethod(lambda k: _none()), "set": staticmethod(lambda *a, **k: _none())})())
    return MarketSnapshotService(universe, session_factory=factory, **kw)


async def _none():
    return None


# ── 1. the bug, reproduced ─────────────────────────────────────────────────

def test_old_public_print_answered_again_is_not_stored_as_freshly_fetched(monkeypatch):
    """Public's batch returns YUM's old overnight `last` (timestamp 2026-11-23) on every pass and no
    other provider answers. Before the fix the row got fetched_at = now and the same old payload."""
    fetched = NOW - timedelta(hours=3)
    f = _factory([("YUM", stored_stale(), fetched)])
    Providers(monkeypatch, batch={"YUM": public_overnight()})
    svc = make_service(f, [("YUM", "Yum", "Cons")])
    run_pass(svc, ["YUM"])
    payload, got_fetched = _row(f, "YUM")
    assert got_fetched == fetched, "fetched_at must not advance for a print that is not newer"
    assert payload["market_time"] == OLD_CLOSE
    assert payload[qf.FAILURE_KEY]["count"] == 1, "the attempt is recorded in the payload instead"


# ── 2. old print falls through to the regular providers ───────────────────

def test_stale_public_print_is_replaced_by_a_current_close_from_the_fallback_chain(monkeypatch):
    f = _factory([("YUM", stored_stale(), NOW - timedelta(hours=3))])
    p = Providers(monkeypatch, batch={"YUM": public_overnight()}, chain={"YUM": yahoo_close("YUM")})
    run_pass(make_service(f, [("YUM", "Yum", "Cons")]), ["YUM"])
    payload, fetched = _row(f, "YUM")
    assert p.chain_calls == ["YUM"], "the chain is tried for a symbol whose batch print is old"
    assert payload["market_time"].startswith("2026-12-01T21:00") and payload["price"] == 162.1
    assert fetched == NOW.replace(tzinfo=timezone.utc) and qf.FAILURE_KEY not in payload
    assert not qf.is_stale_print(payload, fetched, NOW)


def test_every_provider_old_keeps_the_stored_quote_stale_with_its_real_print_time(monkeypatch):
    fetched = NOW - timedelta(hours=3)
    f = _factory([("YUM", stored_stale(), fetched)])
    Providers(monkeypatch, batch={"YUM": public_overnight()}, chain={"YUM": {**yahoo_close("YUM"), "market_time": OLD_CLOSE}})
    run_pass(make_service(f, [("YUM", "Yum", "Cons")]), ["YUM"])
    payload, got = _row(f, "YUM")
    assert got == fetched and payload["market_time"] == OLD_CLOSE and payload["stale"] is True
    assert qf.bucket_of(payload, got, NOW) == "10_plus_days" or qf.bucket_of(payload, got, NOW) == "3_to_10_days"


def test_a_newer_but_still_old_print_is_stored_and_stays_stale(monkeypatch):
    f = _factory([("YUM", stored_stale(), NOW - timedelta(hours=3))])
    newer = {**yahoo_close("YUM"), "market_time": "2026-11-30T21:00:00+00:00"}
    Providers(monkeypatch, batch={}, chain={"YUM": newer})
    run_pass(make_service(f, [("YUM", "Yum", "Cons")]), ["YUM"])
    payload, got = _row(f, "YUM")
    assert payload["market_time"].startswith("2026-11-30") and payload["stale"] is True
    assert got == NOW.replace(tzinfo=timezone.utc)


# ── 3. a batch that omits symbols refreshes nothing ────────────────────────

def test_symbols_the_batch_omits_are_not_refreshed(monkeypatch):
    fetched = NOW - timedelta(hours=1)
    f = _factory([("YUM", stored_stale(), fetched), ("CRM", stored_stale("CRM"), fetched)])
    p = Providers(monkeypatch, batch={}, chain={})        # batch answers nothing, chain finds nothing
    svc = make_service(f, [("YUM", "Yum", "C"), ("CRM", "Crm", "T")])
    run_pass(svc, ["YUM", "CRM"])
    for sym in ("YUM", "CRM"):
        payload, got = _row(f, sym)
        assert got == fetched, "no provider data: fetched_at stays"
        assert payload["market_time"] == OLD_CLOSE and payload[qf.FAILURE_KEY]["count"] == 1
    assert sorted(p.chain_calls) == ["CRM", "YUM"]


# ── 4. stale by print is refetched although the row looks fresh ────────────

def test_row_fresh_by_ttl_but_stale_by_print_is_refetched(monkeypatch):
    fetched = NOW - timedelta(seconds=30)            # well inside the 600 s TTL
    f = _factory([("YUM", stored_stale(), fetched), ("NVDA", {**stored_stale("NVDA", LATEST_CLOSE), "stale": False}, fetched)])
    p = Providers(monkeypatch, batch={"YUM": public_overnight(), "NVDA": public_fresh()}, chain={"YUM": yahoo_close("YUM")})
    svc = make_service(f, [("YUM", "Yum", "C"), ("NVDA", "Nvidia", "T")], rebuild_every=0.0)

    async def go():
        await svc.get()
        await asyncio.sleep(0.5)
        return svc
    asyncio.run(go())
    assert any("YUM" in c for c in p.batch_calls), "YUM is refetched"
    assert not any("NVDA" in c for c in p.batch_calls), "NVDA's print is current: left to its TTL"
    assert _row(f, "YUM")[0]["market_time"].startswith("2026-12-01T21:00")


def test_refresh_order_is_by_print_time_not_row_write_time(monkeypatch):
    # rows were all written minutes ago; their prints differ
    fetched = NOW - timedelta(minutes=5)
    rows = [("AAA", stored_stale("AAA", "2026-11-30T21:00:00+00:00"), fetched),
            ("BBB", stored_stale("BBB", "2026-11-13T21:00:00+00:00"), fetched),
            ("CCC", stored_stale("CCC", "2026-11-25T21:00:00+00:00"), fetched)]
    f = _factory(rows)
    p = Providers(monkeypatch, batch={}, chain={})
    svc = make_service(f, [(s, s, "X") for s, _, _ in rows], refresh_chunk=10)

    async def go():
        await svc._rebuild()
        task = svc._maybe_schedule_refresh()
        await task
    asyncio.run(go())
    assert p.batch_calls[0] == ["BBB", "CCC", "AAA"]


# ── 5. dead symbols: evidence, retry, resurrection ─────────────────────────

def test_dead_needs_old_print_and_repeated_attempts_on_several_days():
    old = (NOW - timedelta(days=20)).isoformat()
    base = {"price": 5.0, "market_time": old}
    assert not qf.is_dead(base, None, NOW), "an old print alone is not evidence"
    one_day = {**base, qf.FAILURE_KEY: {"count": 9, "days": ["2026-12-01"], "last_at": NOW.isoformat()}}
    assert not qf.is_dead(one_day, None, NOW), "many attempts on one day are not enough"
    ev = {**base, qf.FAILURE_KEY: {"count": 3, "days": ["2026-11-29", "2026-11-30", "2026-12-01"]}}
    assert qf.is_dead(ev, None, NOW)
    recent = {"price": 5.0, "market_time": (NOW - timedelta(days=2)).isoformat(), qf.FAILURE_KEY: ev[qf.FAILURE_KEY]}
    assert not qf.is_dead(recent, None, NOW), "a print within DEAD_SYMBOL_DAYS is never dead"


def test_with_failure_records_days_and_never_touches_the_price():
    p = qf.with_failure({"price": 1.0, "market_time": OLD_CLOSE}, NOW)
    p = qf.with_failure(p, NOW + timedelta(days=1))
    f = p[qf.FAILURE_KEY]
    assert f["count"] == 2 and f["days"] == ["2026-12-01", "2026-12-02"] and p["price"] == 1.0 and p["market_time"] == OLD_CLOSE


def test_dead_symbol_is_excluded_from_coverage_but_still_retried_daily_and_resurrected(monkeypatch):
    old = (NOW - timedelta(days=20)).isoformat()
    ev = lambda last: {"count": 5, "days": ["2026-11-28", "2026-11-30", "2026-12-01"], "last_at": last}
    fetched = NOW - timedelta(hours=1)
    due = ("DEAD1", stored_stale("DEAD1", old, **{qf.FAILURE_KEY: ev((NOW - timedelta(hours=30)).isoformat())}), fetched)
    notdue = ("DEAD2", stored_stale("DEAD2", old, **{qf.FAILURE_KEY: ev((NOW - timedelta(hours=2)).isoformat())}), fetched)
    f = _factory([due, notdue])
    resurrected = {**yahoo_close("DEAD1"), "market_time": LATEST_CLOSE}
    p = Providers(monkeypatch, batch={}, chain={"DEAD1": resurrected})
    uni = [("DEAD1", "d1", "X"), ("DEAD2", "d2", "X")]
    svc = make_service(f, uni, refresh_chunk=10, rebuild_every=0.0)

    async def go():
        snap = await svc._rebuild()
        assert snap.dead_symbols == 2 and snap.meta()["excluded_symbols"] == 2
        assert svc._expired == {"DEAD1"}, "only the one whose daily retry is due"
        await svc._maybe_schedule_refresh()
        return svc._snapshot
    snap = asyncio.run(go())
    assert [c for c in p.chain_calls] == ["DEAD1"]
    payload, got = _row(f, "DEAD1")
    assert payload["market_time"].startswith("2026-12-01T21:00") and qf.FAILURE_KEY not in payload
    assert snap.dead_symbols == 1, "DEAD1 is back in the universe, DEAD2 is still excluded"


def test_dead_symbols_are_listed_by_name_in_the_admin_summary():
    old = (NOW - timedelta(days=20)).isoformat()
    ev = {"count": 5, "days": ["2026-11-28", "2026-11-30", "2026-12-01"], "last_at": NOW.isoformat()}
    f = _factory([("BKH", stored_stale("BKH", old, **{qf.FAILURE_KEY: ev}), NOW - timedelta(hours=1)),
                  ("NVDA", {**stored_stale("NVDA", LATEST_CLOSE), "stale": False}, NOW)])
    db = f()
    out = qf.freshness_summary(db, ["BKH", "NVDA", "NOROW"], now=NOW)
    db.close()
    assert out["dead"] == ["BKH"] and out["dead_total"] == 1
    assert out["buckets"] == {"latest_session": 1, "previous_session": 0, "3_to_10_days": 0, "10_plus_days": 1, "none": 1}
    assert out["by_source"]["public.com"]["latest_session"] == 1
    assert [w["symbol"] for w in out["worst"]] == ["NOROW", "BKH"] or [w["symbol"] for w in out["worst"]] == ["BKH", "NOROW"]
    assert out["latest_session"] == "2026-12-01"


# ── 6. movers coverage follows print time ──────────────────────────────────

def test_coverage_counts_print_time_not_fetch_time():
    uni = [(f"S{i:03d}", "n", "T") for i in range(100)]
    fresh_fetch = NOW - timedelta(minutes=5)
    quotes = {s: {"price": 10, "change_percent": 1.0, "market_time": LATEST_CLOSE} for s, _, _ in uni[:15]}
    quotes.update({s: {"price": 10, "change_percent": 1.0, "market_time": OLD_CLOSE} for s, _, _ in uni[15:]})
    snap = build_snapshot(uni, quotes, {s: fresh_fetch for s, _, _ in uni}, now=NOW)
    assert snap.usable == 15 and snap.universe_size == 100
    assert snap.coverage == 0.15 and snap.partial and snap.dead_symbols == 0
    # (the production table: 110 of 727 current, 364 excluded as "dead" by age alone, coverage 0.303)
    assert snap.meta()["excluded_symbols"] == 0, "no recorded attempts: old prints are not excluded from the denominator"


# ── 7. one-time recovery is bounded and finishes ───────────────────────────

def test_recovery_walks_all_stale_symbols_within_the_fallback_budget(monkeypatch):
    n = 130
    uni = [(f"R{i:03d}", "n", "T") for i in range(n)]
    fetched = NOW - timedelta(minutes=5)
    f = _factory([(s, stored_stale(s, OLD_CLOSE), fetched) for s, _, _ in uni])
    p = Providers(monkeypatch, batch={s: public_overnight(s) for s, _, _ in uni},
                  chain={s: yahoo_close(s) for s, _, _ in uni})
    svc = make_service(f, uni, refresh_chunk=100, rebuild_every=0.0)
    passes = []

    async def go():
        await svc._rebuild()
        for _ in range(10):
            before = len(p.chain_calls)
            if not svc._expired:
                break
            svc._last_refresh_mono = -1e9
            svc._backoff_until = -1e9
            await svc._maybe_schedule_refresh()
            passes.append(len(p.chain_calls) - before)
    asyncio.run(go())
    assert max(passes) <= ms.FALLBACK_STALEST_LIMIT, "no pass exceeds the per-pass fallback cap"
    assert sum(passes) == n and len(passes) == 4, passes             # 130 symbols / 40 per pass
    assert not svc._expired
    assert len(set(p.chain_calls)) == n, "each symbol is walked exactly once; none starved, none repeated"


# ── 8. the other writers and the cached read path ──────────────────────────

def _cache_service(rows):
    from app.services.quote_cache import QuoteCacheService
    f = _factory(rows)
    return QuoteCacheService(f()), f


def test_bulk_cache_writer_does_not_advance_fetched_at_for_an_old_print_answered_again():
    fetched = NOW - timedelta(hours=2)
    svc, f = _cache_service([("YUM", stored_stale(), fetched)])
    again = cq.canonicalize({"symbol": "YUM", "price": 160.7, "previous_close": 159.33, "data_source": "yahoo_direct",
                             "market_time": OLD_CLOSE, "timestamp": NOW.isoformat()}, now=NOW)
    assert qf.is_stale_print(again, None, NOW)
    svc._update_cache_bulk({"YUM": again}, 600)
    payload, got = _row(f, "YUM")
    assert got == fetched and payload[qf.FAILURE_KEY]["count"] == 1 and payload["data_source"] == "public.com"
    current = cq.canonicalize(yahoo_close("YUM"), now=NOW)
    svc._update_cache_bulk({"YUM": current}, 600)
    payload, got = _row(f, "YUM")
    assert got == NOW and payload["market_time"].startswith("2026-12-01T21:00")


def test_single_cache_writer_follows_the_same_rule():
    fetched = NOW - timedelta(hours=2)
    svc, f = _cache_service([("YUM", stored_stale(), fetched)])
    again = cq.canonicalize({"symbol": "YUM", "price": 160.7, "previous_close": 159.33, "data_source": "yahoo_direct",
                             "market_time": OLD_CLOSE}, now=NOW)
    svc._update_cache("YUM", again, 600)
    assert _row(f, "YUM")[1] == fetched


def test_cached_row_with_an_old_print_is_a_miss_even_inside_its_ttl():
    svc, _ = _cache_service([("YUM", stored_stale(), NOW - timedelta(seconds=20)),
                             ("NVDA", {**stored_stale("NVDA", LATEST_CLOSE), "stale": False}, NOW - timedelta(seconds=20))])
    got = svc._get_cached_quotes_bulk(["YUM", "NVDA"])
    assert got["YUM"] is None and got["NVDA"]["price"] == 160.7


def test_old_print_after_a_failed_refetch_is_served_stale_not_refetched_every_request():
    p = stored_stale(**{qf.FAILURE_KEY: {"count": 1, "days": ["2026-12-02"], "last_at": (NOW - timedelta(minutes=2)).isoformat()}})
    svc, _ = _cache_service([("YUM", p, NOW - timedelta(seconds=20))])
    got = svc._get_cached_quotes_bulk(["YUM"])["YUM"]
    assert got is not None and got["stale"] is True and got["market_time"] == OLD_CLOSE


def test_chain_does_not_stop_at_a_stale_public_print(monkeypatch):
    from app.services.quote_cache import QuoteCacheService
    svc = QuoteCacheService(None)

    async def pub(symbol):
        return public_overnight(symbol)

    async def yahoo(symbol):
        return yahoo_close(symbol)
    monkeypatch.setattr(svc, "_fetch_from_public", pub)
    monkeypatch.setattr(svc, "_fetch_from_yahoo_direct", yahoo)
    q = asyncio.run(svc._fetch_quote_chain("YUM"))
    assert q["data_source"] == "yahoo_direct" and q["market_time"].startswith("2026-12-01T21:00") and not q["stale"]


def test_chain_returns_the_stale_public_quote_when_nobody_has_a_newer_print(monkeypatch):
    from app.services.quote_cache import QuoteCacheService
    svc = QuoteCacheService(None)

    async def pub(symbol):
        return public_overnight(symbol)

    async def nothing(symbol):
        return None
    monkeypatch.setattr(svc, "_fetch_from_public", pub)
    for name in ("_fetch_from_yahoo_direct", "_fetch_from_alpaca", "_fetch_from_yfinance", "_fetch_from_twelve_data",
                 "_fetch_from_finnhub", "_fetch_from_robinhood", "_fetch_from_fmp"):
        monkeypatch.setattr(svc, name, nothing)
    import app.services.tradingview_fetcher as tvf

    async def tvq(symbol):
        return None
    monkeypatch.setattr(tvf.TradingViewFetcher, "get_quote", staticmethod(tvq))
    q = asyncio.run(svc._fetch_quote_chain("YUM"))
    assert q["stale"] is True and q["market_time"] == OLD_CLOSE        # labelled with its real print time


# ── 9. batch outage rule and the fallback window ───────────────────────────

def test_empty_batch_for_dead_or_unknown_symbols_is_not_an_outage(monkeypatch):
    Providers(monkeypatch, batch={}, chain={})
    svc = make_service(_factory([]), [("DEAD", "d", "X"), ("GHOST", "g", "X")])
    svc._dead = {"DEAD"}
    svc._nothing_count = {"GHOST": 2}
    asyncio.run(svc._fetch_default(["DEAD", "GHOST"]))
    assert svc._pass.batch_failed is False
    live = make_service(_factory([]), [("AAPL", "a", "X"), ("DEAD", "d", "X")])
    live._dead = {"DEAD"}
    asyncio.run(live._fetch_default(["AAPL", "DEAD"]))
    assert live._pass.batch_failed is True, "an empty answer for a chunk with a live symbol is an outage"


def test_fallback_window_goes_to_live_symbols_first_and_rotates(monkeypatch):
    uni = [(f"Q{i:03d}", "n", "T") for i in range(60)]
    f = _factory([(s, stored_stale(s), NOW - timedelta(minutes=5)) for s, _, _ in uni[:50]])   # 10 never quoted
    p = Providers(monkeypatch, batch={}, chain={})
    svc = make_service(f, uni, refresh_chunk=100)
    svc._nothing_count = {s: 3 for s, _, _ in uni[50:]}          # never quoted, repeatedly
    asyncio.run(svc._rebuild())
    asyncio.run(svc._fetch_default([s for s, _, _ in uni]))
    first = p.chain_calls[:ms.FALLBACK_STALEST_LIMIT]
    assert len(p.chain_calls) == ms.FALLBACK_STALEST_LIMIT
    assert not any(s in {x for x, _, _ in uni[50:]} for s in first), "symbols that never quote do not take the window"


# ── 10. the probe ──────────────────────────────────────────────────────────

def _probe(monkeypatch, rows, now_utc):
    from app.db import database
    from app.services import system_probes as sp
    from app.services.system_status import ProbeContext
    f = _factory(rows)
    monkeypatch.setattr(database, "SessionLocal", f)
    monkeypatch.setattr(sp, "_latest_share_cache", {"at": 0.0, "value": None})
    monkeypatch.setattr("app.services.stock_briefs.universe_symbols", lambda: [f"P{i:02d}" for i in range(40)])
    from app.services import quote_cache
    monkeypatch.setattr(quote_cache, "pipeline_stats", lambda *a, **k: {
        "recent_n": 0, "recent_ok": 0, "sources": {}, "p50_ms": None, "last_ok_at": None})
    monkeypatch.setattr(sp, "_market_regular", lambda: False)
    ctx = ProbeContext(now=lambda: now_utc.timestamp())
    return asyncio.run(sp.probe_quote_pipeline(ctx))


def _probe_rows(n_current):
    fetched = NOW - timedelta(minutes=2)
    return [(f"P{i:02d}", stored_stale(f"P{i:02d}", LATEST_CLOSE if i < n_current else OLD_CLOSE), fetched) for i in range(40)]


def test_probe_is_degraded_when_under_80_percent_hold_a_latest_session_print(monkeypatch):
    r = _probe(monkeypatch, _probe_rows(20), NOW)
    assert r.status == "degraded" and "50%" in r.detail and "2026-12-01" in r.detail
    assert r.meta["latest_session_share"] == 0.5


def test_probe_is_ok_at_80_percent_or_more(monkeypatch):
    assert _probe(monkeypatch, _probe_rows(34), NOW).status == "ok"


def test_probe_leaves_the_first_30_minutes_after_the_open_alone(monkeypatch):
    open_plus_10 = datetime(2026, 12, 2, 14, 40, tzinfo=timezone.utc)      # 09:40 ET Wednesday
    monkeypatch.setattr(qf, "_now", lambda: open_plus_10)
    assert _probe(monkeypatch, _probe_rows(0), open_plus_10).status == "ok"
    open_plus_45 = datetime(2026, 12, 2, 15, 15, tzinfo=timezone.utc)
    monkeypatch.setattr(qf, "_now", lambda: open_plus_45)
    assert _probe(monkeypatch, _probe_rows(0), open_plus_45).status == "degraded"
