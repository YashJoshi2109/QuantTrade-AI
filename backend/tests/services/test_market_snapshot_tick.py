"""The market snapshot refreshes by itself: scheduled tick, ordering fix, session rollover, labelling,
observability. Fake clock, fake calendar (real calendar, fake time), fake providers; no network.

Production, 2026-12-02 (US open 14:30 UTC): every quote was last fetched at ~14:17 UTC (before the open)
and nothing refreshed them for two hours, while /market/movers said "session 2026-12-01, complete".
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import tempfile
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.models.quote_snapshot import QuoteSnapshot
from app.services import canonical_quote as cq
from app.services import market_calendar as mc
from app.services import market_snapshot as ms
from app.services import quote_freshness as qf
from app.services.market_snapshot import MarketSnapshotService, build_snapshot, relabel_for_now, tick_loop

UTC = timezone.utc
PRE_OPEN_UTC = datetime(2026, 12, 2, 14, 17, tzinfo=UTC)        # Wed 09:17 ET, the last pass before the bell
OPEN_UTC = datetime(2026, 12, 2, 14, 30, tzinfo=UTC)            # 09:30 ET
N = 727
UNIVERSE = [(f"T{i:03d}", f"Name {i}", "Tech" if i % 2 else "Energy") for i in range(N)]
SYMS = [u[0] for u in UNIVERSE]


class Sim:
    """A controllable wall clock for the snapshot service and the quote modules."""

    def __init__(self, monkeypatch, start):
        self.wall = start
        monkeypatch.setattr(qf, "_now", lambda: self.wall)
        monkeypatch.setattr(cq, "_now", lambda: self.wall)

    def mono(self):
        return self.wall.timestamp()

    def advance(self, seconds):
        self.wall += timedelta(seconds=seconds)


class Providers:
    """Fake Public.com batch + fake per-symbol chain. The batch answers with what the exchange would
    show at the simulated time: a live regular-session print while open, else the last close."""

    def __init__(self, monkeypatch, sim):
        from app.services import public_client as pc, quote_cache as qc
        import app.services.tradingview_fetcher as tvf
        self.sim = sim
        self.batch_calls = []          # (wall, [symbols])
        self.chain_calls = []
        self.outage = False
        self.outage_until = None       # the provider fails until this simulated time

        async def get_quotes(self_, symbols):
            self.batch_calls.append((self.sim.wall, list(symbols)))
            if self.outage or (self.outage_until is not None and self.sim.wall < self.outage_until):
                raise RuntimeError("Public.com down")
            return {s: self.quote(s) for s in symbols}
        monkeypatch.setattr(pc.PublicClient, "get_quotes", get_quotes)

        async def fetch_quote(self_, symbol):
            self.chain_calls.append(symbol)
            return None
        monkeypatch.setattr(qc.QuoteCacheService, "_fetch_quote", fetch_quote)

        async def tv(symbols):
            return {}
        monkeypatch.setattr(tvf.TradingViewFetcher, "get_quotes_bulk", staticmethod(tv))

    def quote(self, s):
        wall = self.sim.wall
        if mc.session_at(wall) == mc.REGULAR:
            printed = wall - timedelta(seconds=1)
        else:
            d = mc.last_completed_session(wall)
            printed = datetime.combine(d, mc.close_time(d), tzinfo=mc.ET) - timedelta(seconds=2)
        return {"symbol": s, "price": 101.5, "change": 1.5, "change_percent": 1.5, "previous_close": 100.0,
                "volume": 1000, "timestamp": printed.isoformat(), "market_time": printed.isoformat(),
                "data_source": "public.com", "session": "regular"}

    def passes_after(self, t):
        """Batch calls made at or after `t`."""
        return [c for c in self.batch_calls if c[0] >= t]


def _stored_payload(sym, wall, close_day=date(2026, 12, 1)):
    printed = datetime.combine(close_day, mc.close_time(close_day), tzinfo=mc.ET) - timedelta(seconds=2)
    raw = {"symbol": sym, "price": 100.0, "change": 1.0, "change_percent": 1.0, "previous_close": 99.0,
           "volume": 1000, "market_time": printed.isoformat(), "timestamp": printed.isoformat(),
           "data_source": "public.com", "session": "regular"}
    return qf.clean_for_store(cq.canonicalize(raw, now=wall), wall)


def make_db(rows):
    path = os.path.join(tempfile.mkdtemp(), "q.db")
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine, tables=[QuoteSnapshot.__table__])
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = Session()
    for sym, payload, fetched, ttl in rows:
        db.add(QuoteSnapshot(symbol=sym, payload=payload, fetched_at=fetched, ttl_seconds=ttl))
    db.commit()
    db.close()
    return Session


class NoStore:
    async def get(self, k):
        return None

    async def set(self, k, v, ttl=60):
        return None


def previous_session_rows(fetched, ttl=300, symbols=SYMS):
    return [(s, _stored_payload(s, fetched), fetched, ttl) for s in symbols]


def make_service(sim, factory, universe=UNIVERSE, **kw):
    kw.setdefault("ttl_fn", ms._default_ttl)
    kw.setdefault("store", NoStore())
    kw.setdefault("rebuild_every", 15.0)
    return MarketSnapshotService(universe, session_factory=factory, clock=sim.mono, **kw)


def instrument(svc, sim):
    """Record every pass start with its time and the peak number of passes running at once."""
    rec = {"starts": [], "active": 0, "peak": 0}
    orig = svc._refresh

    async def wrapped(symbols):
        rec["starts"].append((sim.wall, len(symbols)))
        rec["active"] += 1
        rec["peak"] = max(rec["peak"], rec["active"])
        try:
            return await orig(symbols)
        finally:
            rec["active"] -= 1
    svc._refresh = wrapped
    return rec


async def settle(svc):
    """Wait until the service is idle. A finished rebuild's done-callback (which may start a refresh pass)
    runs one loop turn AFTER the task is done. Polling can wake in the very turn the task finishes, see
    "no pass running" and return before that callback ran; asyncio.run then cancels the pass it was about
    to start. So idleness must hold across a few loop turns, not at one instant."""
    quiet = 0
    for _ in range(4000):
        if svc._alive_any() or (svc._rebuild_task and not svc._rebuild_task.done()):
            quiet = 0
            await asyncio.sleep(0.005)
            continue
        quiet += 1
        if quiet >= 3:
            break
        await asyncio.sleep(0)
    await asyncio.sleep(0)


async def drive(svc, sim, until, leads=None):
    """Run the real tick loop on the current loop with a sleep that advances the simulated clock."""
    sleeps = []

    async def fake_sleep(s):
        await settle(svc)
        sleeps.append((sim.wall, s))
        if sim.wall + timedelta(seconds=s) > until:
            raise asyncio.CancelledError
        sim.advance(s)
    try:
        await tick_loop(svc, leads=leads, initial_delay=ms.TICK_INITIAL_DELAY_S, sleep=fake_sleep)
    except asyncio.CancelledError:
        pass
    await settle(svc)
    return sleeps


# ── 1. production sequence: the tick alone rolls the session over at the bell ──────────────────────────

@pytest.mark.parametrize("chain_budget_used,recovering", [(0, False), (ms.FALLBACK_HOURLY_LIMIT, True)])
def test_tick_alone_rolls_the_snapshot_to_todays_session_using_only_batch_calls(monkeypatch, chain_budget_used, recovering):
    sim = Sim(monkeypatch, PRE_OPEN_UTC)
    prov = Providers(monkeypatch, sim)
    svc = make_service(sim, make_db(previous_session_rows(PRE_OPEN_UTC)))
    rec = instrument(svc, sim)

    async def run():
        pre = await svc._rebuild()                    # the complete pass before the open
        assert pre.session_date == date(2026, 12, 1) and not pre.previous_session and pre.coverage == 1.0
        # the recovery and fallback limits (meant for the per-symbol chain only) are used up
        svc._chain_starts = [PRE_OPEN_UTC] * chain_budget_used
        svc._recovering = recovering
        await drive(svc, sim, until=OPEN_UTC + timedelta(minutes=3))      # no request at any point
        return svc._snapshot

    snap = asyncio.run(run())
    open_passes = [st for st in rec["starts"] if st[0] >= OPEN_UTC]
    assert open_passes, "the tick must start a pass after the open"
    first_at, first_n = open_passes[0]
    assert OPEN_UTC <= first_at <= OPEN_UTC + timedelta(seconds=60), f"first pass at {first_at}, the bell was {OPEN_UTC}"
    assert first_n == N, "every row of the previous session is eligible at 09:30:00 ET"
    calls = [c for c in prov.batch_calls if c[0] == first_at]       # the first pass after the bell
    assert len(calls) == 8 and sum(len(c[1]) for c in calls) == N, "727 symbols / 100 per call = 8 batch calls"
    assert prov.chain_calls == [], "no per-symbol fallback: the batch answered everything"
    assert snap.session_date == date(2026, 12, 2) and snap.previous_session is False
    assert snap.coverage == 1.0 and snap.partial is False
    assert rec["peak"] == 1


# ── 2. ordering bug ────────────────────────────────────────────────────────────────────────────────────

def test_a_single_request_after_a_quiet_period_starts_a_refresh(monkeypatch):
    """Before: get() decided on the expired set of the PREVIOUS rebuild (empty: everything was fresh when
    the last pass ended), scheduled a rebuild, and never looked again."""
    start = OPEN_UTC + timedelta(minutes=20)
    sim = Sim(monkeypatch, start)
    prov = Providers(monkeypatch, sim)
    live = [(s, qf.clean_for_store(cq.canonicalize(prov.quote(s), now=start), start), start, 60) for s in SYMS]
    svc = make_service(sim, make_db(live))

    async def run():
        await svc._rebuild()
        assert svc._expired == set(), "everything was fresh when the last rebuild ran"
        sim.advance(600)                           # a quiet period: no request, no tick
        await svc.get()                            # ONE request
        await settle(svc)
    asyncio.run(run())
    assert len(prov.batch_calls) == 8, "that one request must lead to a full refresh pass"
    assert svc.status()["last_pass"]["outcome"] == "ok"


def test_request_during_a_running_rebuild_does_not_decide_on_the_old_expired_set(monkeypatch):
    sim = Sim(monkeypatch, OPEN_UTC + timedelta(minutes=20))
    Providers(monkeypatch, sim)
    svc = make_service(sim, make_db([]))
    quotes = {s: {"symbol": s, "price": 10.0, "change": 0.1, "change_percent": 1.0, "volume": 1,
                  "market_time": (sim.wall - timedelta(seconds=30)).isoformat()} for s in SYMS[:20]}
    svc._snapshot = build_snapshot(UNIVERSE, quotes, {}, now=sim.wall)
    assert svc._snapshot.usable == 20
    svc._built_mono = sim.mono() - 1000                      # a rebuild is due
    svc._expired = {"T001"}                                 # the previous rebuild's (stale) set
    started = []
    svc._maybe_schedule_refresh = lambda force=False, source="request": started.append(source)

    async def run():
        await svc.get()
        await settle(svc)
    asyncio.run(run())
    assert started == ["rebuild"], f"only the rebuild's completion decides, got {started}"


# ── 3. no empty pass; gates are reported ───────────────────────────────────────────────────────────────

def test_no_pass_with_an_empty_symbol_list_and_the_gap_is_not_consumed(monkeypatch):
    sim = Sim(monkeypatch, OPEN_UTC + timedelta(minutes=20))
    Providers(monkeypatch, sim)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:5])
    svc._expired = {"T000"}
    svc._dead = {"T000"}                                     # dead and not due for its daily retry
    svc._tried_at["T000"] = sim.wall
    before = svc._last_refresh_mono

    async def run():
        assert svc._maybe_schedule_refresh() is None
        assert svc._last_refresh_mono == before, "an empty pass must not count as 'the pass that just ran'"
        assert svc._last_start is None
        assert svc.status()["last_attempt"]["reason"] == ms.R_NO_SYMBOLS
        assert await svc._refresh([]) == 0 and svc._last_pass is None
        svc._expired.add("T001")                             # a real symbol: not held back by a phantom pass
        task = svc._maybe_schedule_refresh()
        assert task is not None
        await task
    asyncio.run(run())


def test_each_gate_refuses_with_its_reason_and_reports_when_it_opens(monkeypatch):
    sim = Sim(monkeypatch, OPEN_UTC + timedelta(minutes=20))
    Providers(monkeypatch, sim)
    release = asyncio.Event
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:5], ttl_fn=lambda: 60)
    svc._expired = set()

    async def run():
        # nothing expired
        assert svc._decide_refresh(False, "tick")[1:] == (ms.R_NO_EXPIRED, None)
        svc._expired = {"T001"}
        # backoff
        svc._backoff_until = sim.mono() + 100
        svc._fail_streak = 2
        task, reason, retry = svc._decide_refresh(False, "tick")
        assert (task, reason) == (None, ms.R_BACKOFF) and 99 <= retry <= 100
        svc._backoff_until = -1e9
        # minimum gap (TTL 60 s in the regular session)
        svc._last_refresh_mono = sim.mono() - 10
        task, reason, retry = svc._decide_refresh(False, "tick")
        assert (task, reason) == (None, ms.R_MIN_GAP) and 49 <= retry <= 50
        assert svc.status()["last_attempt"]["reason"] == ms.R_MIN_GAP
        # already running
        gate = release()

        async def slow(chunk):
            await gate.wait()
            return {}
        svc._fetch_quotes = slow
        svc._last_refresh_mono = -1e9
        running = svc._maybe_schedule_refresh(source="tick")
        assert running is not None
        await asyncio.sleep(0)
        task, reason, _ = svc._decide_refresh(False, "tick")
        assert task is running and reason == ms.R_ALREADY_RUNNING
        assert svc.status()["refusals"][ms.R_ALREADY_RUNNING] >= 1
        gate.set()
        await running
    asyncio.run(run())


# ── 4. cadence, no overlap, outage and recovery ────────────────────────────────────────────────────────

def test_regular_hours_pass_recurs_at_the_ttl_without_any_request(monkeypatch):
    start = OPEN_UTC + timedelta(minutes=60)               # 10:30 ET
    sim = Sim(monkeypatch, start)
    prov = Providers(monkeypatch, sim)
    live = [(s, qf.clean_for_store(cq.canonicalize(prov.quote(s), now=start), start), start, 60) for s in SYMS]
    svc = make_service(sim, make_db(live))
    rec = instrument(svc, sim)

    async def run():
        await svc._rebuild()
        return await drive(svc, sim, until=start + timedelta(minutes=10))
    sleeps = asyncio.run(run())
    times = [t for t, _ in rec["starts"]]
    gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
    assert len(times) >= 9, times
    assert all(60 <= g <= 61 for g in gaps), gaps
    assert rec["peak"] == 1, "never two passes at once"
    assert all(s == ms.TICK_REGULAR_S for _, s in sleeps[1:]), sleeps


def test_cadences_by_session_and_the_boundary_passes():
    at = lambda y, m, d, h, mi, s=0: datetime(y, m, d, h, mi, s, tzinfo=UTC)
    assert ms.tick_cadence_s(at(2026, 12, 2, 15, 0)) == ms.TICK_REGULAR_S == 60       # 10:00 ET regular
    assert ms.tick_cadence_s(at(2026, 12, 2, 13, 0)) == ms.TICK_EXTENDED_S == 300     # 08:00 ET pre-market
    assert ms.tick_cadence_s(at(2026, 12, 2, 22, 0)) == ms.TICK_EXTENDED_S            # 17:00 ET after-hours
    assert ms.tick_cadence_s(at(2026, 12, 2, 5, 0)) == ms.TICK_CLOSED_S == 600        # 00:00 ET closed
    assert ms.tick_cadence_s(at(2026, 12, 5, 15, 0)) == ms.TICK_CLOSED_S              # Saturday
    # a long closed sleep is cut to land just after the open ...
    assert ms.tick_sleep_s(at(2026, 12, 2, 14, 27, 20)) == pytest.approx(170)           # lands at 14:30:10, TICK_BOUNDARY_DELAY_S after the bell
    # ... and after the close (16:00 ET = 21:00 UTC)
    assert ms.tick_sleep_s(at(2026, 12, 2, 20, 59, 30)) == pytest.approx(40)
    # early close day (2026-11-27, 13:00 ET = 18:00 UTC)
    assert ms.tick_sleep_s(at(2026, 11, 27, 17, 59, 50)) == pytest.approx(20)
    # on a boundary pass the next sleep goes back to the cadence
    assert ms.tick_sleep_s(at(2026, 12, 2, 14, 30, 10)) == ms.TICK_REGULAR_S
    # a closed gate shortens it to when the gate opens
    assert ms.tick_sleep_s(at(2026, 12, 2, 15, 0), retry_in=12.0) == pytest.approx(12.5)
    # Friday close -> next boundary is Monday's open
    assert ms.seconds_to_next_boundary(at(2026, 12, 5, 15, 0)) > 24 * 3600


def test_closed_hours_use_the_slow_cadence_and_extended_hours_the_middle_one(monkeypatch):
    sat = datetime(2026, 12, 5, 15, 0, tzinfo=UTC)
    sim = Sim(monkeypatch, sat)
    Providers(monkeypatch, sim)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:3])

    async def run():
        return await drive(svc, sim, until=sat + timedelta(hours=2))
    sleeps = asyncio.run(run())
    assert all(s == ms.TICK_CLOSED_S for _, s in sleeps[1:]), sleeps

    ah = datetime(2026, 12, 2, 21, 5, tzinfo=UTC)           # 16:05 ET after-hours
    sim2 = Sim(monkeypatch, ah)
    svc2 = make_service(sim2, make_db([]), universe=UNIVERSE[:3])
    sleeps2 = asyncio.run(drive(svc2, sim2, until=ah + timedelta(minutes=30)))
    assert all(s == ms.TICK_EXTENDED_S for _, s in sleeps2[1:]), sleeps2


def test_close_boundary_gets_its_own_pass(monkeypatch):
    start = datetime(2026, 12, 2, 20, 50, tzinfo=UTC)       # 15:50 ET
    sim = Sim(monkeypatch, start)
    prov = Providers(monkeypatch, sim)
    live = [(s, qf.clean_for_store(cq.canonicalize(prov.quote(s), now=start), start), start, 60) for s in SYMS[:50]]
    svc = make_service(sim, make_db(live), universe=UNIVERSE[:50])
    rec = instrument(svc, sim)

    async def run():
        await svc._rebuild()
        await drive(svc, sim, until=datetime(2026, 12, 2, 21, 2, tzinfo=UTC))
    asyncio.run(run())
    after = [(t, n) for t, n in rec["starts"] if t >= datetime(2026, 12, 2, 21, 0, tzinfo=UTC)]
    assert after and after[0][0] <= datetime(2026, 12, 2, 21, 0, 30, tzinfo=UTC), "a pass right after the 16:00 ET close"
    assert after[0][1] == 50, "the close pass covers the whole universe even though the rows are younger than their TTL"


def test_provider_outage_backs_off_and_recovers(monkeypatch):
    start = OPEN_UTC + timedelta(minutes=60)
    sim = Sim(monkeypatch, start)
    prov = Providers(monkeypatch, sim)
    old = start - timedelta(minutes=10)
    svc = make_service(sim, make_db(previous_session_rows(old, ttl=60, symbols=SYMS[:150])), universe=UNIVERSE[:150],
                       refresh_chunk=50)
    rec = instrument(svc, sim)
    prov.outage = True

    async def run():
        await svc._rebuild()
        await drive(svc, sim, until=start + timedelta(minutes=8))
        outage_passes = len(rec["starts"])
        refusals = dict(svc.status()["refusals"])
        streak = svc._fail_streak
        prov.outage = False
        await drive(svc, sim, until=sim.wall + timedelta(minutes=20))
        return outage_passes, refusals, streak
    n_out, refusals, streak = asyncio.run(run())
    times = [t for t, _ in rec["starts"]][:n_out]
    gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
    assert streak >= 2
    # the ranking on screen is still yesterday's, so the backoff is capped at BACKOFF_PREVIOUS_SESSION_CAP_S
    assert gaps[1] >= 120 and max(gaps) <= ms.BACKOFF_PREVIOUS_SESSION_CAP_S + 1, f"backoff capped at 120 s: {gaps}"
    assert n_out <= 5, "8 minutes of outage must not mean 8 passes"
    assert refusals.get(ms.R_BACKOFF, 0) >= 1, refusals
    assert all(len(set(c)) <= ms.FALLBACK_STALEST_LIMIT for c in [prov.chain_calls[:ms.FALLBACK_STALEST_LIMIT]])
    st = svc.status()
    assert svc._fail_streak == 0 and st["backoff_left_s"] == 0 and st["last_pass"]["outcome"] == "ok"
    assert svc._snapshot.session_date == date(2026, 12, 2) and not svc._snapshot.previous_session


# ── 5. labelling ───────────────────────────────────────────────────────────────────────────────────────

def test_snapshot_kept_across_the_open_is_labelled_previous_session_and_partial(monkeypatch):
    """The production payload: built before the open as the latest session, 41 rows then overwritten by
    stock-page requests, rebuilt after the open. The old branch kept the old snapshot unchanged
    (previous_session false, coverage 1.0, partial false) for a ranking that was all yesterday's."""
    sim = Sim(monkeypatch, PRE_OPEN_UTC)
    prov = Providers(monkeypatch, sim)
    rows = previous_session_rows(PRE_OPEN_UTC)
    factory = make_db(rows)
    svc = make_service(sim, factory)

    async def run():
        pre = await svc._rebuild()
        assert pre.session_date == date(2026, 12, 1) and not pre.previous_session
        sim.wall = datetime(2026, 12, 2, 16, 24, tzinfo=UTC)          # well into the session
        db = factory()
        for s in SYMS[:41]:                                            # stock pages refreshed 41 rows
            r = db.query(QuoteSnapshot).filter(QuoteSnapshot.symbol == s).one()
            r.payload = qf.clean_for_store(cq.canonicalize(prov.quote(s), now=sim.wall), sim.wall)
            r.fetched_at = sim.wall
        db.commit()
        db.close()
        return await svc._rebuild()
    snap = asyncio.run(run())
    m = snap.meta()
    assert m["session_date"] == "2026-12-01"
    assert m["previous_session"] is True and m["partial"] is True


def test_served_snapshot_is_relabelled_at_the_bell_without_waiting_for_a_rebuild(monkeypatch):
    sim = Sim(monkeypatch, PRE_OPEN_UTC)
    Providers(monkeypatch, sim)
    svc = make_service(sim, make_db(previous_session_rows(PRE_OPEN_UTC)), rebuild_every=3600.0)

    async def run():
        await svc._rebuild()
        svc._expired = set()
        sim.wall = OPEN_UTC + timedelta(seconds=5)
        sim.advance(0)
        svc._built_mono = sim.mono()                   # a rebuild is NOT due: the old object is served
        return await svc.get()
    snap = asyncio.run(run())
    assert snap.session_date == date(2026, 12, 1)
    assert snap.previous_session is True and snap.partial is True


def test_relabel_for_now_rules():
    s = build_snapshot(UNIVERSE[:10], {}, now=PRE_OPEN_UTC)
    from dataclasses import replace
    s = replace(s, session_date=date(2026, 12, 1), previous_session=False)
    assert relabel_for_now(s, PRE_OPEN_UTC).previous_session is False       # pre-open: Tuesday IS the latest session
    assert relabel_for_now(s, OPEN_UTC + timedelta(minutes=1)).previous_session is True
    assert relabel_for_now(s, datetime(2026, 12, 5, 15, 0, tzinfo=UTC)).previous_session is True   # Saturday: Friday is latest
    friday = replace(s, session_date=date(2026, 12, 4))
    assert relabel_for_now(friday, datetime(2026, 12, 5, 15, 0, tzinfo=UTC)).previous_session is False


# ── 6. the tick runs on the loop that serves requests ──────────────────────────────────────────────────

def test_tick_and_requests_share_one_loop_and_one_pass(monkeypatch):
    start = OPEN_UTC + timedelta(minutes=20)
    sim = Sim(monkeypatch, start)
    prov = Providers(monkeypatch, sim)
    old = start - timedelta(minutes=10)
    svc = make_service(sim, make_db([(s, qf.clean_for_store(cq.canonicalize(prov.quote(s), now=old), old), old, 60)
                                     for s in SYMS[:20]]), universe=UNIVERSE[:20])
    rec = instrument(svc, sim)
    gate = {}

    async def run():
        loop = asyncio.get_running_loop()
        gate["ev"] = asyncio.Event()
        orig = svc._fetch_quotes

        async def held(chunk):
            await gate["ev"].wait()
            return await orig(chunk)
        svc._fetch_quotes = held
        res = await svc.tick()
        assert res["started"] is True
        task = svc._refresh_task
        assert task.get_loop() is loop and svc._alive(task), "the tick's pass belongs to the serving loop"
        assert svc._rebuild_task.get_loop() is loop
        await svc.get()                                    # a request while the tick's pass runs
        assert svc._refresh_task is task and len(rec["starts"]) == 1, "the request joins it, never a second pass"
        gate["ev"].set()
        await task
        # a request starts the next one; the tick sees it as running
        sim.advance(120)
        await svc.get()
        await asyncio.sleep(0.05)
        res2 = await svc.tick()
        await settle(svc)
        return res2
    asyncio.run(run())
    assert rec["peak"] == 1


def test_a_task_from_another_loop_is_not_alive_which_is_why_the_tick_is_not_a_scheduler_job():
    svc = make_service.__wrapped__ if hasattr(make_service, "__wrapped__") else None
    holder = {}

    async def make():
        holder["t"] = asyncio.get_running_loop().create_task(asyncio.sleep(30))
        await asyncio.sleep(0)
    other = asyncio.new_event_loop()
    try:
        other.run_until_complete(make())
        s = MarketSnapshotService([("A", "A", "X")], session_factory=lambda: None, store=NoStore())

        async def check():
            return s._alive(holder["t"])
        assert asyncio.run(check()) is False, "a task on the background-jobs loop is invisible to the request loop"
    finally:
        holder["t"].cancel()
        other.run_until_complete(asyncio.sleep(0))
        other.close()


def test_tick_does_not_use_the_background_jobs_loop():
    import inspect
    src = inspect.getsource(ms.tick_loop) + inspect.getsource(MarketSnapshotService.tick)
    assert "run_async" not in src and "async_bridge" not in src and "run_coroutine_threadsafe" not in src
    main_src = open(os.path.join(os.path.dirname(__file__), "..", "..", "app", "main.py")).read()
    assert "asyncio.create_task(_snapshot_tick()" in main_src and "snapshot_tick_task.cancel()" in main_src


def test_only_the_scheduler_leader_ticks(monkeypatch):
    sim = Sim(monkeypatch, OPEN_UTC + timedelta(minutes=20))
    Providers(monkeypatch, sim)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:3])
    calls = []
    real_tick = svc.tick

    async def counting(force=False):
        calls.append(sim.wall)
        return await real_tick(force=force)
    svc.tick = counting
    state = {"leader": False}

    async def run():
        sleeps = []

        async def fake_sleep(s):
            sleeps.append(s)
            if len(sleeps) == 3:
                state["leader"] = True
            if len(sleeps) >= 6:
                raise asyncio.CancelledError
            sim.advance(s)
        try:
            await tick_loop(svc, leads=lambda: state["leader"], initial_delay=0, sleep=fake_sleep)
        except asyncio.CancelledError:
            pass
    asyncio.run(run())
    assert len(calls) == 3, "no tick while another process leads; ticking from the moment this one does"
    assert svc.status()["tick_enabled"] is True


# ── 7. probe ───────────────────────────────────────────────────────────────────────────────────────────

def _probe(monkeypatch, svc, at):
    import app.api.market as market
    from app.services.system_probes import probe_market_snapshot
    from app.services.system_status import ProbeContext
    monkeypatch.setattr(market, "market_snapshots", svc)
    return asyncio.run(probe_market_snapshot(ProbeContext(now=lambda: at.timestamp())))


def _fresh_service(sim, built=None):
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:20])
    quotes = {s: {"symbol": s, "price": 10.0, "change": 0.1, "change_percent": 1.0, "volume": 1,
                  "market_time": (sim.wall - timedelta(seconds=30)).isoformat()} for s in SYMS[:20]}
    stamps = {s: sim.wall - timedelta(seconds=30) for s in SYMS[:20]}
    svc._snapshot = build_snapshot(UNIVERSE[:20], quotes, stamps, now=sim.wall)
    return svc


def test_probe_ok_when_today_is_fresh_and_the_tick_is_alive(monkeypatch):
    from app.services.system_status import OK
    at = OPEN_UTC + timedelta(minutes=60)
    sim = Sim(monkeypatch, at)
    svc = _fresh_service(sim)
    svc.note_tick(True)
    r = _probe(monkeypatch, svc, at)
    assert r.status == OK, r.detail
    assert "tick alive" in r.detail and r.meta["tick_alive"] is True


def test_probe_degraded_when_the_session_is_not_todays_during_the_regular_session(monkeypatch):
    from app.services.system_status import DEGRADED
    sim = Sim(monkeypatch, datetime(2026, 12, 2, 16, 24, tzinfo=UTC))
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:20])
    old = sim.wall - timedelta(minutes=5)           # fetched recently, but the PRINTS are Tuesday's close
    quotes = {s: _stored_payload(s, old) for s in SYMS[:20]}
    svc._snapshot = build_snapshot(UNIVERSE[:20], quotes, {s: old for s in SYMS[:20]}, now=sim.wall)
    assert svc._snapshot.previous_session and svc._snapshot.partial
    r = _probe(monkeypatch, svc, sim.wall)
    assert r.status == DEGRADED and "not today's" in r.detail, r.detail
    assert r.meta["previous_session"] is True and r.meta["partial"] is True


def test_probe_old_snapshot_labelled_complete_is_still_reported_as_previous_session(monkeypatch):
    from app.services.system_status import DEGRADED
    sim = Sim(monkeypatch, PRE_OPEN_UTC)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:20])
    quotes = {s: _stored_payload(s, PRE_OPEN_UTC) for s in SYMS[:20]}
    svc._snapshot = build_snapshot(UNIVERSE[:20], quotes, {s: PRE_OPEN_UTC for s in SYMS[:20]}, now=PRE_OPEN_UTC)
    assert svc._snapshot.previous_session is False and svc._snapshot.coverage == 1.0   # as built, before the open
    at = datetime(2026, 12, 2, 16, 24, tzinfo=UTC)
    sim.wall = at
    r = _probe(monkeypatch, svc, at)
    assert r.status in (DEGRADED, "down"), r.detail          # and the quotes are 2 h old
    assert r.meta["previous_session"] is True and r.meta["partial"] is True


def test_probe_quote_age_bounds(monkeypatch):
    from app.services.system_status import DEGRADED, DOWN
    at = OPEN_UTC + timedelta(minutes=120)
    sim = Sim(monkeypatch, at)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:20])
    for age, want in ((25 * 60, DEGRADED), (90 * 60, DOWN)):
        stamp = at - timedelta(seconds=age)
        quotes = {s: {"symbol": s, "price": 10.0, "change": 0.1, "change_percent": 1.0, "volume": 1,
                      "market_time": stamp.isoformat()} for s in SYMS[:20]}
        svc._snapshot = build_snapshot(UNIVERSE[:20], quotes, {s: stamp for s in SYMS[:20]}, now=at)
        r = _probe(monkeypatch, svc, at)
        assert r.status == want and "quotes older than 20 min" in r.detail, (age, r.status, r.detail)


def test_probe_reports_attempts_refusals_counts_backoff_and_tick(monkeypatch):
    from app.services.system_status import DEGRADED
    at = OPEN_UTC + timedelta(minutes=60)
    sim = Sim(monkeypatch, at)
    Providers(monkeypatch, sim)
    svc = _fresh_service(sim)
    svc._expired = {"T001"}
    svc._backoff_until = sim.mono() + 120
    svc._fail_streak = 3
    svc._decide_refresh(False, "tick")
    svc._last_pass = {"started_at": at, "finished_at": at, "outcome": "failed", "duration_s": 3.0, "symbols": 20,
                      "attempted": 20, "answered": 0, "stale_at_start": 20, "answered_by_batch": 0, "stored": 0,
                      "chained": 12, "still_stale": 20, "source": "tick"}
    svc._last_success_at = at - timedelta(minutes=7)
    svc.note_tick(True)
    svc._tick_last_at = at - timedelta(minutes=30)               # stalled
    r = _probe(monkeypatch, svc, at)
    for text in ("refused: backoff", "last successful pass 7m", "stale at start 20", "answered by batch 0",
                 "stored 0", "chained 12", "still stale 20", "backoff 2m", "tick stalled"):
        assert text in r.detail, (text, r.detail)
    assert r.status == DEGRADED and r.meta["tick_alive"] is False
    assert r.meta["last_attempt"]["reason"] == ms.R_BACKOFF and r.meta["fail_streak"] == 3


def test_probe_without_a_tick_in_this_process_says_so_and_stays_ok(monkeypatch):
    from app.services.system_status import OK
    at = OPEN_UTC + timedelta(minutes=60)
    sim = Sim(monkeypatch, at)
    svc = _fresh_service(sim)
    r = _probe(monkeypatch, svc, at)
    assert r.status == OK and "tick not running in this process" in r.detail


# ── 8. logging ─────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def clean_root_logging():
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    for h in list(root.handlers):
        root.removeHandler(h)
    root.setLevel(logging.WARNING)                     # what the API had: nothing configured
    yield root
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in saved[0]:
        root.addHandler(h)
    root.setLevel(saved[1])


def test_info_from_the_snapshot_module_was_dropped_without_configuration(clean_root_logging):
    lg = logging.getLogger("app.services.market_snapshot")
    assert not lg.isEnabledFor(logging.INFO), "the production symptom: INFO is off while WARNING is on"
    assert lg.isEnabledFor(logging.WARNING)


def test_info_reaches_the_log_with_log_level_info(clean_root_logging, monkeypatch):
    from app.logging_setup import configure_logging
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    buf = io.StringIO()
    configure_logging(stream=buf)
    configure_logging(stream=buf)                       # idempotent: one handler, no duplicate lines
    logging.getLogger("app.services.market_snapshot").info("market_snapshot: pass stale=1")
    logging.getLogger("app.services.market_snapshot").debug("not at INFO")
    logging.getLogger("httpx").info("HTTP Request: GET https://example.invalid")
    logging.getLogger("apscheduler.executors.default").info("Running job")
    logging.getLogger("httpx").warning("httpx warning still shows")
    out = buf.getvalue()
    assert out.count("market_snapshot: pass stale=1") == 1
    assert "not at INFO" not in out and "HTTP Request" not in out and "Running job" not in out
    assert "httpx warning still shows" in out


def test_log_level_is_honoured(clean_root_logging, monkeypatch):
    from app.logging_setup import configure_logging, resolve_level
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    buf = io.StringIO()
    configure_logging(stream=buf)
    logging.getLogger("app.x").info("hidden")
    logging.getLogger("app.x").warning("shown")
    assert "hidden" not in buf.getvalue() and "shown" in buf.getvalue()
    assert resolve_level("debug") == logging.DEBUG and resolve_level("nonsense") == logging.INFO


def test_app_main_configures_logging():
    src = open(os.path.join(os.path.dirname(__file__), "..", "..", "app", "main.py")).read()
    assert "configure_logging()" in src


# ══ review round: I1, I2, M1-M9 ═══════════════════════════════════════════════════════════════════════════

def _live_rows(prov, start, symbols, ttl=60, fetched=None):
    fetched = fetched or start
    return [(s, qf.clean_for_store(cq.canonicalize(prov.quote(s), now=fetched), fetched), fetched, ttl) for s in symbols]


def test_boundary_pass_covers_all_symbols_even_when_most_rows_are_fresh(monkeypatch):
    """I1: 50 rows, 1 expired, 49 written seconds before the close with their TTL not yet out. The rebuild's
    completion used to start a pass over the 1 expired row, and tick(force=True) reported it as the boundary pass."""
    start = datetime(2026, 12, 2, 20, 59, 45, tzinfo=UTC)
    sim = Sim(monkeypatch, start)
    prov = Providers(monkeypatch, sim)
    uni = UNIVERSE[:50]
    rows = _live_rows(prov, start, SYMS[1:50]) + _live_rows(prov, start, SYMS[:1], fetched=start - timedelta(minutes=10))
    svc = make_service(sim, make_db(rows), universe=uni)
    rec = instrument(svc, sim)

    async def run():
        await svc._rebuild()
        sim.wall = datetime(2026, 12, 2, 21, 0, 10, tzinfo=UTC)
        res = await svc.tick(force=True)
        await settle(svc)
        return res
    res = asyncio.run(run())
    assert res["started"] is True
    assert [n for _, n in rec["starts"]] == [50], "ONE pass, over ALL symbols"
    assert rec["peak"] == 1


def test_boundary_pass_at_the_open_covers_all_symbols_with_fresh_premarket_rows(monkeypatch):
    start = datetime(2026, 12, 2, 14, 29, 50, tzinfo=UTC)
    sim = Sim(monkeypatch, start)
    prov = Providers(monkeypatch, sim)
    rows = [(s, _stored_payload(s, start), start, 300) for s in SYMS[:50]]
    rows[0] = (rows[0][0], rows[0][1], start - timedelta(minutes=10), 300)
    svc = make_service(sim, make_db(rows), universe=UNIVERSE[:50])
    rec = instrument(svc, sim)

    async def run():
        await svc._rebuild()
        sim.wall = OPEN_UTC + timedelta(seconds=10)
        await svc.tick(force=True)
        await settle(svc)
    asyncio.run(run())
    assert [n for _, n in rec["starts"]] == [50]


def test_regular_pass_running_at_the_bell_is_followed_by_the_forced_pass(monkeypatch):
    start = datetime(2026, 12, 2, 14, 29, 50, tzinfo=UTC)
    sim = Sim(monkeypatch, start)
    prov = Providers(monkeypatch, sim)
    old = start - timedelta(minutes=10)
    svc = make_service(sim, make_db([(s, _stored_payload(s, old), old, 300) for s in SYMS[:50]]), universe=UNIVERSE[:50])
    rec = instrument(svc, sim)
    gate = {}
    sleeps = []

    async def run():
        gate["ev"] = asyncio.Event()
        orig = svc._fetch_quotes
        first = {"held": True}

        async def held(chunk):
            if first["held"]:
                first["held"] = False
                await gate["ev"].wait()
            return await orig(chunk)
        svc._fetch_quotes = held

        async def fake_sleep(s):
            sleeps.append((sim.wall, s))
            if len(sleeps) > 8:
                raise asyncio.CancelledError
            if abs(s - ms.BOUNDARY_RETRY_S) < 1:
                gate["ev"].set()                     # the regular pass ends while the boundary pass waits
                await settle(svc)
            for _ in range(5):
                await asyncio.sleep(0)               # let a pass just started begin before the clock moves
            sim.advance(s)
        try:
            await tick_loop(svc, initial_delay=0, sleep=fake_sleep)
        except asyncio.CancelledError:
            pass
        await settle(svc)
    asyncio.run(run())
    sizes = [n for _, n in rec["starts"]]
    assert sizes[0] == 50 and len(sizes) >= 2, (rec["starts"], sleeps)
    print("STARTS", rec["starts"], sleeps)
    forced = [t for t, n in rec["starts"][1:] if t >= OPEN_UTC]
    assert forced and forced[0] <= OPEN_UTC + timedelta(seconds=60), "the forced pass runs shortly after the regular one ends"
    assert any(abs(s - ms.BOUNDARY_RETRY_S) < 1 for _, s in sleeps), sleeps
    assert rec["peak"] == 1


def test_after_rebuild_does_not_preempt_a_pending_boundary_pass(monkeypatch):
    sim = Sim(monkeypatch, OPEN_UTC + timedelta(minutes=20))
    Providers(monkeypatch, sim)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:5])
    svc._expired = {"T001"}
    started = []
    svc._maybe_schedule_refresh = lambda force=False, source="request": started.append(source)

    class T:
        def cancelled(self):
            return False

        def exception(self):
            return None
    svc._boundary_pending = True
    svc._boundary_deadline = sim.mono() + 100
    svc._after_rebuild(T())
    assert started == []
    svc._boundary_pending = False
    svc._after_rebuild(T())
    assert started == ["rebuild"]


def test_boundary_retry_gives_up_after_its_window(monkeypatch):
    sim = Sim(monkeypatch, datetime(2026, 12, 2, 14, 29, 50, tzinfo=UTC))
    Providers(monkeypatch, sim)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:5])
    svc._backoff_until = 1e18                              # a closed gate that never opens
    svc._effective_backoff_until = lambda: 1e18
    res = {"n": 0}

    async def fake_tick(force=False):
        res["n"] += 1
        return {"started": False, "reason": ms.R_ALREADY_RUNNING, "retry_in_s": None}
    svc.tick = fake_tick

    async def run():
        sleeps = []

        async def fake_sleep(s):
            sleeps.append(s)
            if len(sleeps) > 40:
                raise asyncio.CancelledError
            sim.advance(s)
        try:
            await tick_loop(svc, initial_delay=0, sleep=fake_sleep)
        except asyncio.CancelledError:
            pass
        return sleeps
    sleeps = asyncio.run(run())
    retries = len([s for s in sleeps if abs(s - ms.BOUNDARY_RETRY_S) < 1])
    assert 1 <= retries <= ms.BOUNDARY_RETRY_WINDOW_S / ms.BOUNDARY_RETRY_S + 1, sleeps
    assert ms.TICK_REGULAR_S in sleeps or ms.TICK_EXTENDED_S in sleeps, "after the window the loop is back on its cadence"


def test_provider_failing_through_the_open_rolls_over_within_minutes_of_recovery(monkeypatch):
    """I2: failing 09:20-09:35 ET. The bell starts a fresh failure streak and the previous-session backoff
    is capped, so the rollover follows the recovery by about two minutes, not 7 to 15."""
    start = datetime(2026, 12, 2, 14, 20, tzinfo=UTC)
    recover = datetime(2026, 12, 2, 14, 35, tzinfo=UTC)
    sim = Sim(monkeypatch, start)
    prov = Providers(monkeypatch, sim)
    prov.outage_until = recover
    old = start - timedelta(minutes=10)
    svc = make_service(sim, make_db([(s, _stored_payload(s, old), old, 300) for s in SYMS[:150]]),
                       universe=UNIVERSE[:150], refresh_chunk=50)

    async def run():
        await svc._rebuild()
        await drive(svc, sim, until=datetime(2026, 12, 2, 14, 45, tzinfo=UTC))
    asyncio.run(run())
    ok = [t for t, calls in prov.batch_calls if t >= recover]
    assert ok, "a pass must reach the recovered provider"
    assert ok[0] <= recover + timedelta(seconds=150), f"first pass after recovery at {ok[0]}"
    assert svc._snapshot.session_date == date(2026, 12, 2) and not svc._snapshot.previous_session


def test_boundary_resets_the_failure_streak(monkeypatch):
    sim = Sim(monkeypatch, OPEN_UTC + timedelta(seconds=10))
    Providers(monkeypatch, sim)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:5])
    svc._fail_streak, svc._backoff_until = 5, sim.mono() + 900

    async def run():
        res = await svc.tick(force=True)
        await settle(svc)
        return res
    res = asyncio.run(run())
    assert res["started"] is True and svc._fail_streak in (0, 1)


def test_backoff_is_capped_while_the_open_market_shows_the_previous_session(monkeypatch):
    sim = Sim(monkeypatch, OPEN_UTC + timedelta(minutes=20))
    Providers(monkeypatch, sim)
    old = sim.wall - timedelta(minutes=10)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:5])
    quotes = {s: _stored_payload(s, old) for s in SYMS[:5]}
    svc._snapshot = build_snapshot(UNIVERSE[:5], quotes, {s: old for s in SYMS[:5]}, now=sim.wall)
    assert svc._snapshot.previous_session
    svc._expired = {"T001"}
    svc._backoff_until = sim.mono() + 900
    svc._backoff_set_mono = sim.mono()
    sim.advance(121)

    async def go():
        task, reason, _ = svc._decide_refresh(False, "tick")
        assert reason is None and task is not None, "after 120 s the previous-session backoff is over"
        await task
    asyncio.run(go())


# ── M1: gating ──

def test_tick_gate_mode():
    assert ms.tick_gate_mode({}) == "always"
    assert ms.tick_gate_mode({"WEB_CONCURRENCY": "1"}) == "always"
    assert ms.tick_gate_mode({"WEB_CONCURRENCY": "2"}) == "leader"
    assert ms.tick_gate_mode({"SCHEDULER_MODE": "separate"}) == "leader"
    assert ms.tick_gate_mode({"SYSTEM_STATUS_COLLECTOR": "0"}) == "leader"      # the scheduler container
    assert ms.tick_gate_mode({"WEB_CONCURRENCY": "junk"}) == "always"
    assert ms.tick_gate_mode({"MARKET_SNAPSHOT_TICK_GATE": "leader"}) == "leader"


def test_sole_process_ticks_without_the_lease_and_the_probe_reports_it(monkeypatch):
    at = OPEN_UTC + timedelta(minutes=60)
    sim = Sim(monkeypatch, at)
    Providers(monkeypatch, sim)
    svc = _fresh_service(sim)
    calls = []
    real = svc.tick

    async def counting(force=False):
        calls.append(1)
        return await real(force=force)
    svc.tick = counting

    async def run():
        n = {"i": 0}

        async def fake_sleep(s):
            n["i"] += 1
            if n["i"] > 3:
                raise asyncio.CancelledError
            sim.advance(s)
        try:
            await tick_loop(svc, leads=lambda: False, gate="always", initial_delay=0, sleep=fake_sleep)
        except asyncio.CancelledError:
            pass
    asyncio.run(run())
    assert len(calls) == 3
    r = _probe(monkeypatch, svc, sim.wall)
    assert r.meta["scheduler_lease"] is False and r.meta["tick_gate"] == "always"
    assert "lease not held" in r.detail


def test_not_leader_tick_is_not_reported_alive(monkeypatch):
    from app.services.system_status import OK
    at = OPEN_UTC + timedelta(minutes=60)
    sim = Sim(monkeypatch, at)
    Providers(monkeypatch, sim)
    svc = _fresh_service(sim)
    svc.note_tick(True)
    first = svc.status()["tick_last_at"]

    async def run():
        n = {"i": 0}

        async def fake_sleep(s):
            n["i"] += 1
            if n["i"] > 4:
                raise asyncio.CancelledError
            sim.advance(300)
        try:
            await tick_loop(svc, leads=lambda: False, gate="leader", initial_delay=0, sleep=fake_sleep)
        except asyncio.CancelledError:
            pass
    asyncio.run(run())
    assert svc.status()["tick_last_at"] == first or svc.status()["tick_last_at"] < sim.wall - timedelta(minutes=10)
    r = _probe(monkeypatch, svc, at)
    assert r.meta["tick_alive"] is None and "another process holds the scheduler lease" in r.detail
    assert r.status == OK


# ── M2 ──

def test_failed_rebuild_skips_the_decision_and_is_reported(monkeypatch):
    sim = Sim(monkeypatch, OPEN_UTC + timedelta(minutes=20))
    Providers(monkeypatch, sim)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:5])
    svc._expired = {"T001"}

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(ms, "_load_cached_quotes", boom)

    async def run():
        return await svc.tick()
    res = asyncio.run(run())
    assert res == {"started": False, "reason": ms.R_REBUILD_FAILED, "retry_in_s": None}
    assert svc._last_start is None and svc.status()["last_attempt"]["reason"] == ms.R_REBUILD_FAILED


def test_a_database_write_failure_is_not_a_provider_failure(monkeypatch):
    start = OPEN_UTC + timedelta(minutes=20)
    sim = Sim(monkeypatch, start)
    prov = Providers(monkeypatch, sim)
    old = start - timedelta(minutes=10)
    svc = make_service(sim, make_db([(s, _stored_payload(s, old), old, 60) for s in SYMS[:30]]), universe=UNIVERSE[:30])
    monkeypatch.setattr(ms, "_persist_chunk", lambda *a, **k: (0, 0, set()))     # what a failed commit returns

    async def run():
        await svc._rebuild()
        task = svc._maybe_schedule_refresh()
        await task
    asyncio.run(run())
    assert prov.batch_calls and svc._fail_streak == 0 and svc._backoff_until < 0
    assert svc.status()["last_pass"]["outcome"] == "ok"


# ── M3 ──

def test_an_older_rebuild_finishing_late_does_not_overwrite_a_newer_one(monkeypatch):
    import time as _t
    start = OPEN_UTC + timedelta(minutes=20)
    sim = Sim(monkeypatch, start)
    prov = Providers(monkeypatch, sim)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:10])
    calls = {"n": 0}
    full = {s: qf.clean_for_store(cq.canonicalize(prov.quote(s), now=start), start) for s in SYMS[:10]}
    stamps = {s: start for s in SYMS[:10]}

    def loader(factory, symbols):
        calls["n"] += 1
        if calls["n"] == 1:
            _t.sleep(0.3)
            return {}, {}, set(SYMS[:10])            # the OLD read: nothing stored yet
        return dict(full), dict(stamps), set()

    monkeypatch.setattr(ms, "_load_cached_quotes", loader)

    async def run():
        a = asyncio.ensure_future(svc._rebuild())
        await asyncio.sleep(0.05)
        b = asyncio.ensure_future(svc._rebuild())
        await asyncio.gather(a, b)
        return svc._snapshot
    snap = asyncio.run(run())
    assert snap.usable == 10 and svc._expired == set()


# ── M4, M5 ──

def test_a_failing_tick_plan_does_not_kill_the_loop(monkeypatch):
    sim = Sim(monkeypatch, OPEN_UTC + timedelta(minutes=20))
    Providers(monkeypatch, sim)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:3])

    def bad(*a, **k):
        raise RuntimeError("calendar")
    monkeypatch.setattr(ms, "tick_plan", bad)
    sleeps = []

    async def run():
        async def fake_sleep(s):
            sleeps.append(s)
            if len(sleeps) > 3:
                raise asyncio.CancelledError
        try:
            await tick_loop(svc, initial_delay=0, sleep=fake_sleep)
        except asyncio.CancelledError:
            pass
    asyncio.run(run())
    assert sleeps[1:] == [ms.TICK_REGULAR_S] * 3


def test_a_tick_that_failed_to_start_is_degraded_in_the_probe(monkeypatch):
    from app.services.system_status import DEGRADED
    at = OPEN_UTC + timedelta(minutes=60)
    sim = Sim(monkeypatch, at)
    svc = _fresh_service(sim)
    svc.note_tick(False, "ImportError", failed=True)
    r = _probe(monkeypatch, svc, at)
    assert r.status == DEGRADED and "tick failed to start" in r.detail and r.meta["tick_failed"] is True
    src = open(os.path.join(os.path.dirname(__file__), "..", "..", "app", "main.py")).read()
    assert "failed=True" in src and 'exception("Market snapshot tick not started' in src


# ── M6 ──

def test_closed_market_with_a_current_snapshot_makes_no_provider_calls(monkeypatch):
    sat = datetime(2026, 12, 5, 15, 0, tzinfo=UTC)
    sim = Sim(monkeypatch, sat)
    prov = Providers(monkeypatch, sim)
    fri = datetime(2026, 12, 4, 22, 0, tzinfo=UTC)          # Friday evening, after the close
    rows = [(s, _stored_payload(s, fri, close_day=date(2026, 12, 4)), fri, 600) for s in SYMS[:50]]
    svc = make_service(sim, make_db(rows), universe=UNIVERSE[:50])

    async def run():
        first = await svc.tick()
        await drive(svc, sim, until=sat + timedelta(hours=3))
        return first
    first = asyncio.run(run())
    assert first["reason"] == ms.R_MARKET_CLOSED and prov.batch_calls == []
    assert svc.status()["refusals"][ms.R_MARKET_CLOSED] >= 1


def test_closed_market_with_an_incomplete_snapshot_still_fetches(monkeypatch):
    sat = datetime(2026, 12, 5, 15, 0, tzinfo=UTC)
    sim = Sim(monkeypatch, sat)
    prov = Providers(monkeypatch, sim)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:50])

    async def run():
        return await svc.tick()
    res = asyncio.run(run())
    assert res["started"] is True and prov.batch_calls


# ── M7 ──

def test_rows_are_eligible_a_margin_before_their_ttl_runs_out(monkeypatch):
    start = OPEN_UTC + timedelta(minutes=60)
    sim = Sim(monkeypatch, start)
    prov = Providers(monkeypatch, sim)
    ages = {0: 5, 1: 30, 2: 44, 3: 46, 4: 61}
    rows = []
    for i, age in ages.items():
        f = start - timedelta(seconds=age)
        rows.append((SYMS[i], qf.clean_for_store(cq.canonicalize(prov.quote(SYMS[i]), now=f), f), f, 60))
    svc = make_service(sim, make_db(rows), universe=UNIVERSE[:5])

    async def run():
        await svc._rebuild()
    asyncio.run(run())
    assert ms.EXPIRY_MARGIN_S == 15
    assert svc._expired == {SYMS[3], SYMS[4]}, "age >= TTL - 15 s (45 s) is due; younger rows wait"


# ── M9 ──

def test_probe_does_not_flag_the_previous_session_in_the_first_minutes_after_the_open(monkeypatch):
    from app.services.system_status import DEGRADED
    for after, degraded in ((60, False), (170, False), (200, True)):
        at = OPEN_UTC + timedelta(seconds=after)
        sim = Sim(monkeypatch, at)
        svc = make_service(sim, make_db([]), universe=UNIVERSE[:20])
        old = OPEN_UTC - timedelta(minutes=3)
        quotes = {s: _stored_payload(s, old) for s in SYMS[:20]}
        svc._snapshot = build_snapshot(UNIVERSE[:20], quotes, {s: old for s in SYMS[:20]}, now=at)
        assert svc._snapshot.previous_session
        r = _probe(monkeypatch, svc, at)
        assert (r.status == DEGRADED) is degraded, (after, r.status, r.detail)


# ── env ──

@pytest.mark.parametrize("junk", ["abc", "", "nan", "inf", "-5", "0"])
def test_junk_refresh_deadline_env_cannot_break_construction(monkeypatch, junk):
    monkeypatch.setenv("MARKET_SNAPSHOT_REFRESH_DEADLINE_S", junk)
    svc = MarketSnapshotService(UNIVERSE[:2], session_factory=lambda: None, store=NoStore())
    assert svc.refresh_deadline == 240.0
    monkeypatch.setenv("MARKET_SNAPSHOT_REFRESH_DEADLINE_S", "90")
    assert MarketSnapshotService(UNIVERSE[:2], session_factory=lambda: None, store=NoStore()).refresh_deadline == 90.0


# ══ second review round: N1, N4, effective backoff, tick start failure ═══════════════════════════════════

def test_lease_lost_during_a_pending_boundary_releases_the_hold(monkeypatch):
    """N1: a forced pass that did not start, then the lease goes: _boundary_pending must not stay set."""
    start = datetime(2026, 12, 2, 14, 29, 50, tzinfo=UTC)
    sim = Sim(monkeypatch, start)
    Providers(monkeypatch, sim)
    old = start - timedelta(minutes=10)
    svc = make_service(sim, make_db([(s, _stored_payload(s, old), old, 300) for s in SYMS[:20]]), universe=UNIVERSE[:20])
    state = {"lease": True}
    real = svc.tick

    async def blocked(force=False):
        res = await real(force=False)
        if force:
            svc._boundary_pending = True
            svc._boundary_deadline = sim.mono() + 150
            return {"started": False, "reason": ms.R_ALREADY_RUNNING, "retry_in_s": None}
        return res
    svc.tick = blocked

    async def run():
        n = {"i": 0}

        async def fake_sleep(s):
            n["i"] += 1
            if n["i"] == 3:
                state["lease"] = False               # the lease is lost while the boundary pass is pending
            if n["i"] > 5:
                raise asyncio.CancelledError
            await settle(svc)
            sim.advance(s)
        try:
            await tick_loop(svc, leads=lambda: state["lease"], gate="leader", initial_delay=0, sleep=fake_sleep)
        except asyncio.CancelledError:
            pass
    asyncio.run(run())
    assert svc._boundary_pending is False


def test_a_stuck_boundary_hold_expires_by_itself(monkeypatch):
    sim = Sim(monkeypatch, OPEN_UTC + timedelta(minutes=20))
    Providers(monkeypatch, sim)
    start = sim.wall - timedelta(minutes=10)
    svc = make_service(sim, make_db([(s, _stored_payload(s, start), start, 60) for s in SYMS[:20]]), universe=UNIVERSE[:20])
    rec = instrument(svc, sim)

    async def run():
        await svc._rebuild()                           # a snapshot exists, so requests only schedule rebuilds
        svc._built_mono = -1e9
        svc._boundary_pending = True
        svc._boundary_deadline = sim.mono() + ms.BOUNDARY_RETRY_WINDOW_S + 30
        await svc.get()                                # request-triggered rebuild while the hold is fresh
        await settle(svc)
        held = len(rec["starts"])
        sim.advance(ms.BOUNDARY_RETRY_WINDOW_S + 31)    # nobody ever cleared it
        svc._built_mono = -1e9
        await svc.get()
        await settle(svc)
        return held
    held = asyncio.run(run())
    assert held == 0, "inside its window the hold keeps requests from pre-empting the forced pass"
    assert len(rec["starts"]) == 1 and svc._boundary_pending is False, "after it, a request-triggered rebuild starts a pass"


def test_status_and_warning_show_the_effective_backoff(monkeypatch, caplog):
    sim = Sim(monkeypatch, OPEN_UTC + timedelta(minutes=20))
    Providers(monkeypatch, sim)
    old = sim.wall - timedelta(minutes=10)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:5])
    quotes = {s: _stored_payload(s, old) for s in SYMS[:5]}
    svc._snapshot = build_snapshot(UNIVERSE[:5], quotes, {s: old for s in SYMS[:5]}, now=sim.wall)
    assert svc._snapshot.previous_session
    svc._fail_streak = 3                                   # the next failure would be 4 -> 480 s
    caplog.set_level(logging.WARNING)
    svc._note_pass_result(10, 0)
    assert svc.status()["backoff_left_s"] == ms.BACKOFF_PREVIOUS_SESSION_CAP_S
    assert "next pass in 120s" in caplog.text


def test_boundary_resets_the_failure_streak_exactly(monkeypatch):
    sim = Sim(monkeypatch, OPEN_UTC + timedelta(seconds=10))
    Providers(monkeypatch, sim)
    svc = make_service(sim, make_db([]), universe=UNIVERSE[:5])
    svc._fail_streak, svc._backoff_until = 5, sim.mono() + 900

    async def run():
        await svc.tick(force=True)
        seen = (svc._fail_streak, svc._backoff_until)      # before the pass has run
        await settle(svc)
        return seen, svc._fail_streak
    seen, after = asyncio.run(run())
    assert seen == (0, -1e9) and after == 0


def test_a_tick_start_that_raises_is_logged_and_degrades_the_probe(monkeypatch, caplog):
    from app.services.system_status import DEGRADED
    import app.main as main
    at = OPEN_UTC + timedelta(minutes=60)
    sim = Sim(monkeypatch, at)
    svc = _fresh_service(sim)
    import app.api.market as market
    monkeypatch.setattr(market, "market_snapshots", svc)

    def boom(*a, **k):
        raise RuntimeError("cannot start")
    monkeypatch.setattr(ms, "tick_gate_mode", boom)
    caplog.set_level(logging.ERROR)

    async def go():
        return main._start_snapshot_tick()
    assert asyncio.run(go()) is None
    assert "Market snapshot tick not started" in caplog.text
    r = _probe(monkeypatch, svc, at)
    assert r.status == DEGRADED and "tick failed to start" in r.detail and r.meta["tick_failed"] is True


def test_closed_market_is_not_current_while_a_symbol_has_never_been_stored(monkeypatch):
    sat = datetime(2026, 12, 5, 15, 0, tzinfo=UTC)
    sim = Sim(monkeypatch, sat)
    Providers(monkeypatch, sim)
    fri = datetime(2026, 12, 4, 22, 0, tzinfo=UTC)
    rows = [(s, _stored_payload(s, fri, close_day=date(2026, 12, 4)), fri, 600) for s in SYMS[:49]]   # T049 has no row
    svc = make_service(sim, make_db(rows), universe=UNIVERSE[:50])

    async def run():
        await svc._rebuild()
        assert svc._snapshot.coverage >= ms.PARTIAL_COVERAGE_THRESHOLD       # 98%: "complete" by coverage
        before = svc._market_closed_and_current()
        svc._nothing_count["T049"] = ms.UNKNOWN_AFTER_ATTEMPTS               # known never-quoting symbol
        after = svc._market_closed_and_current()
        return before, after
    before, after = asyncio.run(run())
    assert before is False and after is True


def test_next_boundary_includes_the_end_of_the_extended_session():
    at = lambda *a: datetime(*a, tzinfo=UTC)
    # 19:59:30 ET on a normal day (01:00 UTC next day is 20:00 ET) -> 20:00:10 ET
    assert ms.seconds_to_next_boundary(at(2026, 12, 3, 0, 59, 30)) == pytest.approx(40)
    # half day 2026-11-27: close 13:00 ET, extended session still ends 20:00 ET
    assert ms.seconds_to_next_boundary(at(2026, 11, 27, 18, 1)) == pytest.approx(7 * 3600 - 60 + 10)
    # Friday evening: Monday's open is next only after the 20:00 boundary has passed
    assert ms.seconds_to_next_boundary(at(2026, 12, 5, 1, 0, 11)) > 24 * 3600


def test_forced_pass_ten_seconds_after_the_extended_session_ends(monkeypatch):
    start = datetime(2026, 12, 3, 0, 58, tzinfo=UTC)         # 19:58 ET Wednesday
    sim = Sim(monkeypatch, start)
    prov = Providers(monkeypatch, sim)
    rows = _live_rows(prov, start, SYMS[:50], ttl=300)       # every row fresh: only a forced pass refreshes them
    svc = make_service(sim, make_db(rows), universe=UNIVERSE[:50])
    rec = instrument(svc, sim)

    async def run():
        await svc._rebuild()
        await drive(svc, sim, until=datetime(2026, 12, 3, 1, 5, tzinfo=UTC))
    asyncio.run(run())
    after = [(t, n) for t, n in rec["starts"] if t >= datetime(2026, 12, 3, 1, 0, tzinfo=UTC)]
    assert after and after[0][0] <= datetime(2026, 12, 3, 1, 0, 30, tzinfo=UTC) and after[0][1] == 50
