"""Forecast cache that never goes empty: stale-while-revalidate, bounded waits, budgets, warm retries."""
from __future__ import annotations

import asyncio
import logging
import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from app.api import forecast as api


def _fc(t="AAPL", as_of="2026-12-01"):
    return {"ticker": t, "as_of": as_of, "generated_at": "2026-12-01T21:00:00+00:00", "horizons": [],
            "last_close": 100.0}


@pytest.fixture
def env(monkeypatch):
    store: dict = {}

    async def fake_get(key):
        return store.get(key)

    async def fake_set(key, value, ttl=60):
        store[key] = value
        store.setdefault("_ttl", {})[key] = ttl

    monkeypatch.setattr(api.cache_service, "get", fake_get)
    monkeypatch.setattr(api.cache_service, "set", fake_set)
    api._jobs.clear()
    api._warm_fail.clear()
    api._neg.clear()
    api._warm_spend.clear()
    api._warm_state["last_fit"] = time.monotonic()
    api._gates.clear()
    api._last_failure.clear()
    calls = []
    gate = threading.Event()
    gate.set()

    def fake_compute(t, evaluation, state=None, deadline=None, sink=None):
        calls.append(t)
        assert gate.wait(10)
        return {**_fc(t, "2026-12-02"), "_state": {"s": 1}}

    monkeypatch.setattr(api, "_compute", fake_compute)
    return store, calls, gate, monkeypatch


# ── serve stale while revalidating ───────────────────────────────────────

async def test_expired_fresh_serves_last_good_marked_and_refreshes(env):
    store, calls, gate, _ = env
    store[api._last_key("AAPL")] = _fc("AAPL", "2026-12-01")
    out = await api._get_or_compute("AAPL")
    assert out["stale"] is True and out["refreshing"] is True and out["as_of"] == "2026-12-01"
    assert "2026-12-01" in out["stale_note"]
    job = api._live_job("AAPL")
    assert job is not None
    await job.task
    assert calls == ["AAPL"]
    assert store[api._forecast_key("AAPL")]["as_of"] == "2026-12-02"
    assert store[api._last_key("AAPL")]["as_of"] == "2026-12-02"
    assert store["_ttl"][api._last_key("AAPL")] == api._LAST_GOOD_TTL_S >= 3 * 86400
    assert (await api._get_or_compute("AAPL")).get("stale") is None   # fresh again, unmarked


async def test_never_fitted_ticker_computes_and_fills_both_keys(env):
    store, calls, gate, _ = env
    out = await api._get_or_compute("MSFT", wait_s=5)
    assert out["ticker"] == "MSFT" and "stale" not in out
    assert api._forecast_key("MSFT") in store and api._last_key("MSFT") in store


async def test_concurrent_requests_share_one_fit(env):
    store, calls, gate, _ = env
    gate.clear()
    t1 = asyncio.create_task(api._get_or_compute("NVDA", wait_s=5))
    t2 = asyncio.create_task(api._get_or_compute("NVDA", wait_s=5))
    await asyncio.sleep(0.2)
    gate.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1 == r2 and calls == ["NVDA"]


# ── bounded wait, pending, background continues ──────────────────────────

async def test_slow_fit_returns_pending_202_then_cache_fills(env):
    store, calls, gate, mp = env
    mp.setattr(api, "INTERACTIVE_WAIT_S", 0.3)
    gate.clear()
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        t0 = time.monotonic()
        r = await c.get("/api/v1/forecast/TSLA")
        assert time.monotonic() - t0 < 3
        assert r.status_code == 202
        assert r.json()["status"] == "pending" and r.json()["ticker"] == "TSLA"
        assert r.headers["retry-after"] == str(api._PENDING_RETRY_S)
        assert api._live_job("TSLA") is not None, "the fit keeps running after the request gave up"
        gate.set()
        await api._live_job("TSLA").task
        r2 = await c.get("/api/v1/forecast/TSLA")
        assert r2.status_code == 200 and r2.json()["ticker"] == "TSLA"
    assert calls == ["TSLA"]


async def test_http_stale_and_validation_paths(env):
    store, calls, gate, _ = env
    store[api._last_key("AAPL")] = _fc("AAPL")
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/v1/forecast/AAPL")
        assert r.status_code == 200 and r.json()["stale"] is True and r.json()["refreshing"] is True
        assert (await c.get("/api/v1/forecast/bad$x")).status_code == 400
        await api._live_job("AAPL").task


async def test_short_history_still_422(env):
    store, calls, gate, mp = env

    def bad(t, evaluation, state=None, deadline=None, sink=None):
        raise ValueError("needs at least 500 closes")
    mp.setattr(api, "_compute", bad)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/v1/forecast/NEWIPO")
    assert r.status_code == 422


# ── budgets: no orphan threads, partial work kept ────────────────────────

def test_fit_stops_between_stages_when_budget_is_gone(monkeypatch):
    import numpy as np
    import pandas as pd

    idx = pd.bdate_range("2021-01-01", periods=1300)
    monkeypatch.setattr(api, "_load_closes", lambda t: pd.Series(100 + np.arange(1300) * 0.01, index=idx))
    monkeypatch.setattr(api, "forecast_history_problem", lambda t, c: None)
    called = []
    monkeypatch.setattr(api, "_load_exog", lambda t: called.append("exog"))
    with pytest.raises(api.FitTimeout):
        api._compute_unlimited("AAPL", None, None, deadline=time.monotonic() - 1)
    assert called == [], "no further downloads once the budget is gone"


def test_evaluation_deadline_leaves_room_for_the_final_fit(monkeypatch):
    import numpy as np
    import pandas as pd

    idx = pd.bdate_range("2021-01-01", periods=1300)
    monkeypatch.setattr(api, "_load_closes", lambda t: pd.Series(100 + np.arange(1300) * 0.01, index=idx))
    monkeypatch.setattr(api, "forecast_history_problem", lambda t, c: None)
    monkeypatch.setattr(api, "_load_exog", lambda t: None)
    monkeypatch.setattr(api, "_load_earnings", lambda t: None)
    seen = {}

    def fake_forecast(close, **kw):
        seen["deadline"] = kw["deadline"]
        seen["on_evaluation"] = kw["on_evaluation"]
        return {"_state": None}
    monkeypatch.setattr(api, "forecast", fake_forecast)
    monkeypatch.setattr(api, "annotate_forecast", lambda o: o)
    hard = time.monotonic() + 100
    api._compute_unlimited("AAPL", None, None, deadline=hard, sink=lambda ev: None)
    assert seen["deadline"] <= hard - api._FINAL_FIT_RESERVE_S + 0.01
    assert callable(seen["on_evaluation"])
    with pytest.raises(api.FitTimeout, match="evaluation"):
        api._compute_unlimited("AAPL", None, None, deadline=time.monotonic() + 5)


async def test_finished_evaluation_is_cached_even_when_final_fit_times_out(env):
    store, calls, gate, mp = env

    def timeout_after_eval(t, evaluation, state=None, deadline=None, sink=None):
        sink({"version": api.EVAL_VERSION, "budget_hit": False, "origins": 40})
        raise api.FitTimeout("fit budget exhausted in the final fit")
    mp.setattr(api, "_compute", timeout_after_eval)
    with pytest.raises(api.FitTimeout):
        await api._get_or_compute("IWM", wait_s=5)
    assert store[api._eval_key("IWM")]["origins"] == 40
    assert store["_ttl"][api._eval_key("IWM")] == api._EVAL_TTL_S
    assert api._last_failure["type"] == "FitTimeout" and api._last_failure["ticker"] == "IWM"
    assert api._forecast_key("IWM") not in store


async def test_partial_evaluation_gets_the_short_ttl(env):
    store, calls, gate, mp = env

    def partial(t, evaluation, state=None, deadline=None, sink=None):
        sink({"version": api.EVAL_VERSION, "budget_hit": True})
        raise api.FitTimeout("x")
    mp.setattr(api, "_compute", partial)
    with pytest.raises(api.FitTimeout):
        await api._get_or_compute("IWM", wait_s=5)
    assert store["_ttl"][api._eval_key("IWM")] == api._EVAL_PARTIAL_TTL_S


def test_engine_calls_on_evaluation_only_when_it_evaluates():
    import numpy as np
    import pandas as pd
    from app.services.forecasting import engine

    seen = []
    idx = pd.bdate_range("2019-01-01", periods=900)
    close = pd.Series(100 * np.exp(np.cumsum(np.random.default_rng(1).normal(0, 0.01, 900))), index=idx)
    out = engine.forecast(close, n_origins=3, horizons=(1, 5), on_evaluation=seen.append)
    assert len(seen) == 1 and seen[0]["version"]
    seen.clear()
    engine.forecast(close, n_origins=3, horizons=(1, 5), evaluation=out["_evaluation"], on_evaluation=seen.append)
    assert seen == []


# ── warm loop ────────────────────────────────────────────────────────────

async def test_warm_retries_failed_ticker_with_backoff_in_same_session(env, caplog):
    store, calls, gate, mp = env
    mp.setattr(api, "_WARM_BACKOFF_S", (0.3, 0.3))
    attempts = {"n": 0}

    def flaky(t, evaluation, state=None, deadline=None, sink=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise TimeoutError()          # empty message, like the production log
        return _fc(t)
    mp.setattr(api, "_compute", flaky)
    caplog.set_level(logging.WARNING)
    assert await api.warm_forecasts(("IWM",), pause=0) == 0
    assert "TimeoutError" in caplog.text and "forecast warm failed for IWM: \n" not in caplog.text
    assert await api.warm_forecasts(("IWM",), pause=0) == 0, "still backing off"
    assert attempts["n"] == 1
    await asyncio.sleep(0.35)
    assert await api.warm_forecasts(("IWM",), pause=0) == 1
    assert api._forecast_key("IWM") in store and "IWM" not in api._warm_fail


async def test_short_history_ticker_is_not_retried_soon(env):
    store, calls, gate, mp = env

    def short(t, evaluation, state=None, deadline=None, sink=None):
        raise ValueError("too short")
    mp.setattr(api, "_compute", short)
    await api.warm_forecasts(("NEWIPO",), pause=0)
    await api.warm_forecasts(("NEWIPO",), pause=0)
    assert api._warm_fail["NEWIPO"][0] == 1
    assert api._backoff_until("NEWIPO") - time.monotonic() > 3600


async def test_warm_pauses_while_an_interactive_fit_is_active(env):
    store, calls, gate, mp = env
    mp.setattr(api, "_wait_for_interactive_idle", api._wait_for_interactive_idle)
    gate.clear()
    user = asyncio.create_task(api._get_or_compute("AAPL", wait_s=10))
    await asyncio.sleep(0.1)
    assert api._interactive_active()
    warm = asyncio.create_task(api.warm_forecasts(("MSFT",), pause=0))
    await asyncio.sleep(1.5)
    assert calls == ["AAPL"], "warm did not start while the user's fit was running"
    gate.set()
    await user
    assert await warm == 1
    assert calls == ["AAPL", "MSFT"]


async def test_warm_fits_one_at_a_time(env):
    store, calls, gate, mp = env
    running = {"now": 0, "max": 0}

    def tracked(t, evaluation, state=None, deadline=None, sink=None):
        running["now"] += 1
        running["max"] = max(running["max"], running["now"])
        time.sleep(0.05)
        running["now"] -= 1
        return _fc(t)
    mp.setattr(api, "_compute", tracked)
    assert await api.warm_forecasts(("A", "B", "C"), pause=0) == 3
    assert running["max"] == 1


def test_expiry_is_staggered_across_the_popular_tickers():
    base = api._seconds_to_next_close()
    ttls = [api._fresh_ttl(t) for t in api.WARM_TICKERS]
    assert len(set(ttls)) > len(ttls) * 0.8
    assert all(0 <= x - base < api._EXPIRY_STAGGER_S + 5 for x in ttls)
    assert max(ttls) - min(ttls) > 300


async def test_job_queue_is_bounded_and_popular_tickers_keep_their_room(env):
    store, calls, gate, mp = env
    gate.clear()
    for i in range(api._MAX_OTHER_JOBS):
        api._ensure_job(f"ZZ{i}", "interactive")
    with pytest.raises(api.ForecastBusy):
        api._ensure_job("ZZEXTRA", "interactive")      # a fifth unknown/unpopular ticker is refused
    api._ensure_job("AAPL", "interactive")              # a popular one still gets in
    api._ensure_job("MSFT", "warm")
    assert len(api.active_jobs()) == api._MAX_OTHER_JOBS + 2
    gate.set()
    await asyncio.gather(*[j.task for j in api.active_jobs()], return_exceptions=True)


# ── summary and probe ────────────────────────────────────────────────────

async def test_summary_serves_last_good_marked_stale(env):
    store, calls, gate, mp = env
    store[api._last_key("AAPL")] = {
        "as_of": "2026-11-25", "last_close": 236.48, "benchmark": {"name": "ARIMA(0,1,0)"},
        "horizons": [{"h": 20, "date": "2026-12-23", "point": 238.1, "exp_return_pct": 0.69, "prob_up": 0.56,
                      "bands": {"80": [219.5, 257.3], "95": [209.0, 268.4]}, "reliability": "no_edge",
                      "calibration": {"status": "calibrated"},
                      "eval": {"holdout_origins": 40, "coverage": {"80": 0.78, "95": 0.93}}}],
        "beats_naive": {"20": False},
        "ml_model": {"promoted": False, "gates_passed": 6, "gates_total": 10, "gates_required": 8},
    }
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/v1/forecasts/summary", params={"tickers": "AAPL", "warm": "false"})
    item = r.json()["items"][0]
    assert item["status"] == "ready" and item["stale"] is True


async def test_probe_counts_fresh_stale_pending_and_last_failure(env, monkeypatch):
    from app.services import system_probes as sp, warmup
    from app.services import provider_meter as pm

    store, calls, gate, mp = env

    class Mem:
        def get(self, k):
            return store.get(k)
    monkeypatch.setattr(api.cache_service, "_memory", Mem())
    tickers = api.WARM_TICKERS
    for t in tickers[:10]:
        store[api._forecast_key(t)] = _fc(t)
        store[api._last_key(t)] = _fc(t)
    for t in tickers[10:25]:
        store[api._last_key(t)] = _fc(t)          # expired fresh, last-good still served
    api._last_failure.update(ticker="IWM", type="FitTimeout", message="", at=time.time() - 120)
    warmup.mark_skipped("test")
    monkeypatch.setattr(pm.meter, "snapshot", lambda: {"forecast_compute": {
        "recent_n": 5, "recent_ok": 0, "last_error": "FitTimeout", "recent_latency_ms": []}})
    monkeypatch.setenv("RUN_BACKGROUND_JOBS", "1")
    monkeypatch.setenv("FORECAST_WARM", "1")
    ctx = sp.ProbeContext(meter={}, daily={}, now=lambda: time.time(), redis=None)
    res = await sp.probe_forecast(ctx)
    assert "10 fresh" in res.detail and "15 stale (served, refreshing)" in res.detail and "5 pending" in res.detail
    assert "last failure: FitTimeout for IWM" in res.detail
    assert res.status == sp.DEGRADED, "all fits failing but 25/30 still served is degraded, not down"
    assert res.meta["fresh"] == 10 and res.meta["stale"] == 15 and res.meta["pending"] == 5

    store.clear()
    res2 = await sp.probe_forecast(ctx)
    assert res2.status == sp.DOWN
    warmup.reset()


# ── I3: unknown tickers, negative cache, admin-only refresh, no-store ──────

def _app():
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    return app


async def test_unknown_ticker_is_refused_without_a_download_and_remembered(env):
    store, calls, gate, mp = env
    lookups = []
    mp.setattr(api, "_known_ticker", lambda t: lookups.append(t) or False)
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r1 = await c.get("/api/v1/forecast/ZZZZ")
        r2 = await c.get("/api/v1/forecast/ZZZZ")
    assert r1.status_code == 404 and r2.status_code == 404
    assert calls == [] and lookups == ["ZZZZ"], "no fit, and the second refusal needs no lookup"
    assert api._neg["ZZZZ"][0] - time.monotonic() > api._NEG_UNKNOWN_S - 5
    assert api._NEG_UNKNOWN_S == 600
    assert r1.headers["cache-control"] == "no-store"


async def test_failures_and_short_history_are_not_retried_on_every_poll(env):
    store, calls, gate, mp = env

    def fail(t, evaluation, state=None, deadline=None, sink=None):
        calls.append(t)
        if t == "NEWIPO":
            raise ValueError("needs at least 500 closes")
        raise RuntimeError("yahoo down")
    mp.setattr(api, "_compute", fail)
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        for _ in range(3):
            assert (await c.get("/api/v1/forecast/NEWIPO")).status_code == 422
        for _ in range(3):
            assert (await c.get("/api/v1/forecast/QQQQ")).status_code == 503
    assert calls == ["NEWIPO", "QQQQ"], "one attempt each, then the negative cache answers"
    assert 600 <= api._NEG_FAILURE_S <= 900


async def test_a_cached_forecast_is_served_even_while_the_ticker_is_negative_cached(env):
    store, calls, gate, mp = env
    api._neg_put("AAPL", 503, "x", 600)
    store[api._forecast_key("AAPL")] = _fc("AAPL")
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        assert (await c.get("/api/v1/forecast/AAPL")).status_code == 200


async def test_refresh_is_for_admins_only(env):
    store, calls, gate, mp = env
    store[api._forecast_key("AAPL")] = _fc("AAPL", "2026-12-01")
    mp.setattr(api, "_is_admin_request", lambda request: False)
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.get("/api/v1/forecast/AAPL", params={"refresh": "true"})
        assert r.status_code == 200 and r.json()["as_of"] == "2026-12-01" and calls == []
        mp.setattr(api, "_is_admin_request", lambda request: True)
        r = await c.get("/api/v1/forecast/AAPL", params={"refresh": "true"})
    assert r.status_code == 200 and r.json()["as_of"] == "2026-12-02" and calls == ["AAPL"]


async def test_pending_and_stale_responses_are_no_store(env):
    store, calls, gate, mp = env
    mp.setattr(api, "INTERACTIVE_WAIT_S", 0.2)
    gate.clear()
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.get("/api/v1/forecast/TSLA")
        assert r.status_code == 202 and r.headers["cache-control"] == "no-store"
        store[api._last_key("AAPL")] = _fc("AAPL")
        r2 = await c.get("/api/v1/forecast/AAPL")
        assert r2.json()["stale"] is True and r2.headers["cache-control"] == "no-store"
        gate.set()
        await asyncio.gather(*[j.task for j in api.active_jobs()], return_exceptions=True)


async def test_timeout_message_matches_behaviour(env):
    store, calls, gate, mp = env

    def slow(t, evaluation, state=None, deadline=None, sink=None):
        raise api.FitTimeout("budget")
    mp.setattr(api, "_compute", slow)
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.get("/api/v1/forecast/IWM")
    assert r.status_code == 504 and "retried in the background" not in r.json()["detail"]


async def test_partial_evaluation_does_not_replace_a_better_last_good(env):
    store, calls, gate, mp = env
    good = {**_fc("AAPL", "2026-11-30"), "backtest": {"budget_hit": False}}
    store[api._last_key("AAPL")] = good

    def partial(t, evaluation, state=None, deadline=None, sink=None):
        return {**_fc(t, "2026-12-02"), "backtest": {"budget_hit": True}}
    mp.setattr(api, "_compute", partial)
    out = await api._get_or_compute("AAPL", wait_s=5, priority="warm")
    assert out["backtest"]["budget_hit"] is True
    assert store[api._forecast_key("AAPL")]["as_of"] == "2026-12-02", "today's partial forecast is still served"
    assert store[api._last_key("AAPL")] is good, "but it does not replace the complete one"


def test_after_evaluation_check_uses_the_remaining_budget(monkeypatch):
    import numpy as np
    import pandas as pd

    idx = pd.bdate_range("2021-01-01", periods=1300)
    monkeypatch.setattr(api, "_load_closes", lambda t: pd.Series(100 + np.arange(1300) * 0.01, index=idx))
    monkeypatch.setattr(api, "forecast_history_problem", lambda t, c: None)
    monkeypatch.setattr(api, "_load_exog", lambda t: None)
    monkeypatch.setattr(api, "_load_earnings", lambda t: None)
    monkeypatch.setattr(api, "annotate_forecast", lambda o: o)
    kept = []

    def fake_forecast(close, **kw):
        kw["on_evaluation"]({"version": 1})
        return {"_state": None}
    monkeypatch.setattr(api, "forecast", fake_forecast)
    api._compute_unlimited("AAPL", None, None, deadline=time.monotonic() + 100, sink=kept.append)   # fine
    assert kept == [{"version": 1}]
    with pytest.raises(api.FitTimeout, match="final fit"):
        api._compute_unlimited("AAPL", {"version": api.EVAL_VERSION}, None, deadline=time.monotonic() + 1)


# ── I4: priority gate, load gate, hourly cap ───────────────────────────────

async def test_gate_interactive_goes_first_and_one_warm_at_a_time():
    g = api._Gate(slots=2)
    loop = asyncio.get_running_loop()

    def w(p):
        return api._Waiter(priority=p, fut=loop.create_future())
    a, b = w("interactive"), w("interactive")
    await g.acquire(a)
    await g.acquire(b)                                   # both slots taken
    w1, c, w2 = w("warm"), w("interactive"), w("warm")
    tasks = [asyncio.create_task(g.acquire(x)) for x in (w1, c, w2)]
    await asyncio.sleep(0.05)
    assert not any(x.fut.done() for x in (w1, c, w2))
    g.release("interactive")                             # one slot frees: the later interactive jumps the queued warm
    await asyncio.sleep(0.05)
    assert c.fut.done() and not w1.fut.done()
    g.release("interactive")                             # next free slot: the first warm
    await asyncio.sleep(0.05)
    assert w1.fut.done() and not w2.fut.done()
    g.release("interactive")                             # c done: a slot is free but a warm fit is running
    await asyncio.sleep(0.05)
    assert not w2.fut.done(), "never two warm fits at once"
    g.release("warm")
    await asyncio.sleep(0.05)
    assert w2.fut.done()
    await asyncio.gather(*tasks)


async def test_warm_waiter_is_promoted_when_a_user_asks():
    g = api._Gate(slots=1)
    loop = asyncio.get_running_loop()
    busy = api._Waiter("interactive", loop.create_future())
    await g.acquire(busy)
    w1, w2 = api._Waiter("warm", loop.create_future()), api._Waiter("warm", loop.create_future())
    t = [asyncio.create_task(g.acquire(x)) for x in (w1, w2)]
    await asyncio.sleep(0.02)
    g.promote(w2)
    g.release("interactive")
    await asyncio.sleep(0.05)
    assert w2.fut.done() and not w1.fut.done()
    g.release(w2.held)
    await asyncio.sleep(0.05)
    assert w1.fut.done()
    await asyncio.gather(*t)


async def test_warm_pass_is_skipped_when_the_host_is_busy(env):
    store, calls, gate, mp = env

    async def busy():
        return False, "process CPU 1.90 cores"
    mp.setattr(api, "_warm_load_ok", busy)
    assert await api.warm_forecasts(("AAPL", "MSFT"), pause=0) == 0 and calls == []
    # start-up warm-up is not gated
    assert await api.warm_forecasts(("AAPL",), pause=0, gated=False) == 1


async def test_load_check_reads_loop_lag_and_cpu(monkeypatch):
    monkeypatch.setattr(api, "WARM_MAX_PROCESS_CPU", -1.0)
    ok, why = await api._warm_load_ok(0.05)
    assert not ok and "CPU" in why
    monkeypatch.setattr(api, "WARM_MAX_PROCESS_CPU", 100.0)
    monkeypatch.setattr(api, "WARM_MAX_LOOP_LAG_MS", -1.0)
    ok, why = await api._warm_load_ok(0.05)
    assert not ok and "lag" in why
    monkeypatch.setattr(api, "WARM_MAX_LOOP_LAG_MS", 10_000.0)
    assert (await api._warm_load_ok(0.05))[0] is True


async def test_warm_fits_are_capped_per_hour(env):
    store, calls, gate, mp = env
    async def fine():
        return True, ""
    mp.setattr(api, "_warm_load_ok", fine)
    assert api.WARM_HOURLY_BUDGET_S == 900
    api._warm_spend.append((time.monotonic() - 100, 900.0))
    assert await api.warm_forecasts(("AAPL", "MSFT"), pause=0) == 0 and calls == []
    api._warm_spend[:] = [(time.monotonic() - 3700, 900.0)]      # spent more than an hour ago
    assert await api.warm_forecasts(("AAPL",), pause=0) == 1
    assert sum(sec for _, sec in api._warm_spend) < 900          # the old entry expired; the new fit counted


async def test_copilot_forecast_reads_last_good_and_starts_no_job(env):
    store, calls, gate, mp = env
    from app.services.copilot.sources import LiveSources
    src = LiveSources()
    assert await src.forecast("AAPL") is None
    store[api._last_key("AAPL")] = {**_fc("AAPL"), "horizons": []}
    await src.forecast("AAPL")      # reads the last-good copy (no exception, no job)
    assert api.active_jobs() == [] and calls == []


# ── no thread ever waits for a fit slot ───────────────────────────────────

async def test_burst_of_distinct_tickers_never_occupies_more_than_the_fit_slots(env):
    store, calls, gate, mp = env
    state = {"now": 0, "max": 0, "threads": set()}
    lock = threading.Lock()

    def slow(t, evaluation, state_=None, deadline=None, sink=None):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
            state["threads"].add(threading.get_ident())
        time.sleep(0.15)
        with lock:
            state["now"] -= 1
        return _fc(t)
    mp.setattr(api, "_compute", slow)
    tickers = list(api.WARM_TICKERS[:api._MAX_POPULAR_JOBS]) + [f"ZQ{i}" for i in range(30)]
    mp.setattr(api, "_known_ticker", lambda t: True)

    async def one(t):
        try:
            return await api._get_or_compute(t, wait_s=0.05)
        except Exception as e:  # pending / busy: fine
            return type(e).__name__

    loop = asyncio.get_running_loop()
    results = await asyncio.gather(*[one(t) for t in tickers])
    ex = loop._default_executor
    # fits (<= 2) plus the bounded symbols-table lookups (<= 4); nothing else can occupy the pool
    assert ex is None or len(ex._threads) <= api._FIT_SLOT_COUNT + api._LOOKUP_SLOTS
    await asyncio.gather(*[j.task for j in api.active_jobs()], return_exceptions=True)
    assert state["max"] <= api._FIT_SLOT_COUNT
    assert len(api.active_jobs()) == 0
    assert results.count("ForecastBusy") >= 26, "the surplus unpopular tickers were refused, not queued in threads"
    assert not hasattr(api, "_FIT_SLOTS"), "no threading semaphore is left to block a pool thread"


async def test_warming_is_not_skipped_for_ever_under_load(env):
    """Under sustained load one warm fit is still allowed every WARM_LOAD_FLOOR_S, inside the hourly budget."""
    store, calls, gate, mp = env

    async def busy():
        return False, "process CPU 1.90 cores"
    mp.setattr(api, "_warm_load_ok", busy)
    api._warm_state["last_fit"] = time.monotonic() - api.WARM_LOAD_FLOOR_S - 1
    assert await api.warm_forecasts(("AAPL", "MSFT"), pause=0) == 1, "nothing fitted for a long time: one allowed"
    assert calls == ["AAPL"]
    assert await api.warm_forecasts(("MSFT",), pause=0) == 0, "the floor allows one per interval, not all"
    api._warm_state["last_fit"] = time.monotonic() - api.WARM_LOAD_FLOOR_S - 1
    assert await api.warm_forecasts(("MSFT",), pause=0) == 1
    # still inside the hourly budget
    api._warm_spend.append((time.monotonic(), api.WARM_HOURLY_BUDGET_S + 1))
    api._warm_state["last_fit"] = time.monotonic() - api.WARM_LOAD_FLOOR_S - 1
    assert await api.warm_forecasts(("GOOG",), pause=0) == 0
    api._warm_spend.clear()


def test_known_ticker_accepts_both_share_class_spellings(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.db import database
    from app.db.database import Base
    from app.models.symbol import Symbol
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine, tables=[Symbol.__table__])
    S = sessionmaker(bind=engine)
    db = S()
    db.add(Symbol(symbol="BRK.B", name="Berkshire Hathaway B"))
    db.commit()
    db.close()
    monkeypatch.setattr(database, "SessionLocal", S)
    assert api._known_ticker("BRK.B") and api._known_ticker("BRK-B")
    assert not api._known_ticker("BRK-C") and not api._known_ticker("ZZZZ")
    assert api._ticker_spellings("brk-b") == ["BRK-B", "BRK.B"]
