import asyncio
import threading
import time

import pytest

from app.services import yf_guard as yg


@pytest.fixture(autouse=True)
def _clean():
    yg.reset()
    yield
    yg.reset()


async def test_concurrency_is_bounded_and_waiters_use_no_thread(monkeypatch, pool_probe):
    monkeypatch.setattr(yg, "YF_MAX_CONCURRENT", 3)
    yg._sems.clear()
    running = {"now": 0, "max": 0}
    lock = threading.Lock()

    def fn():
        with lock:
            running["now"] += 1
            running["max"] = max(running["max"], running["now"])
        time.sleep(0.1)
        with lock:
            running["now"] -= 1
        return 1
    res = await asyncio.gather(*[yg.run_yf(fn, timeout=5) for _ in range(12)])
    assert res == [1] * 12 and running["max"] <= 3
    # a waiter holds no pool thread: the pool never had more than 3 jobs at once (see conftest.pool_probe)
    assert pool_probe.peak <= 3


async def test_timeout_keeps_the_slot_until_the_thread_ends(monkeypatch):
    monkeypatch.setattr(yg, "YF_MAX_CONCURRENT", 1)
    yg._sems.clear()
    release = threading.Event()
    started = []

    def hung():
        started.append(1)
        release.wait(5)
    with pytest.raises(asyncio.TimeoutError):
        await yg.run_yf(hung, timeout=0.2)
    # the hung thread still holds the only slot: the next call is refused, not given another thread
    with pytest.raises(yg.YFinanceUnavailable):
        await yg.run_yf(lambda: 1, timeout=0.2)
    assert started == [1]
    release.set()
    await asyncio.sleep(0.1)
    assert await yg.run_yf(lambda: 2, timeout=1) == 2


async def test_breaker_opens_after_consecutive_failures_then_recovers(monkeypatch):
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("HTTP Error 401: Invalid Crumb")
    for _ in range(yg.YF_BREAKER_FAILURES):
        with pytest.raises(RuntimeError):
            await yg.run_yf(boom, timeout=2)
    with pytest.raises(yg.YFinanceUnavailable):
        await yg.run_yf(boom, timeout=2)
    assert len(calls) == yg.YF_BREAKER_FAILURES, "no call reaches yfinance while the breaker is open"
    yg._state["open_until"] = 0.0
    assert await yg.run_yf(lambda: "ok", timeout=2) == "ok"
    assert yg._state["fails"] == 0


async def test_empty_results_count_when_asked():
    for _ in range(yg.YF_BREAKER_FAILURES):
        assert await yg.run_yf(lambda: None, timeout=2, fail_on_none=True) is None
    with pytest.raises(yg.YFinanceUnavailable):
        await yg.run_yf(lambda: None, timeout=2, fail_on_none=True)


async def test_earnings_history_uses_the_guard(monkeypatch):
    from app.services import earnings_calendar as ec
    from app.services.redis_cache_service import cache_service
    seen = []

    async def fake_run_yf(fn, *a, **kw):
        seen.append(kw)
        return []
    monkeypatch.setattr(yg, "run_yf", fake_run_yf)

    async def noget(key):
        return None

    async def noset(*a, **kw):
        return None
    monkeypatch.setattr(cache_service, "get", noget)
    monkeypatch.setattr(cache_service, "set", noset)
    await ec.fetch_eps_history("AAPL", finnhub_fn=lambda s: [], yf_fn=lambda s: None)
    assert seen and seen[0].get("fail_on_none") is True


async def test_each_call_type_has_its_own_breaker():
    def boom():
        raise RuntimeError("HTTP Error 401: Invalid Crumb")
    for _ in range(yg.YF_BREAKER_FAILURES):
        with pytest.raises(RuntimeError):
            await yg.run_yf(boom, timeout=2, kind="earnings_history")
    with pytest.raises(yg.YFinanceUnavailable):
        await yg.run_yf(boom, timeout=2, kind="earnings_history")
    assert await yg.run_yf(lambda: "quote", timeout=2) == "quote", "the earnings scrape failing does not block quotes"
    for _ in range(yg.YF_BREAKER_FAILURES):
        with pytest.raises(RuntimeError):
            await yg.run_yf(boom, timeout=2)
    with pytest.raises(yg.YFinanceUnavailable):
        await yg.run_yf(lambda: 1, timeout=2)
    assert await yg.run_yf(lambda: 1, timeout=2, kind="history") == 1, "and quotes failing does not block the scrape"
