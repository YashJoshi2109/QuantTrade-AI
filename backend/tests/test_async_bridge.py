"""Loop-safety of background jobs: one shared helper, loop-bound clients kept per loop."""
import asyncio
import sys
import threading
import time
import types

import pytest

from app.services import async_bridge, public_client as pc


class FakeAsyncClient:
    """Mimics httpx/anyio behaviour: bound to the loop that first used it."""

    created: list = []

    def __init__(self, auth_config=None):
        self._loop = None
        self._lock = None
        self.closed = False
        self._qt_account_id = None
        FakeAsyncClient.created.append(self)

    def _bind(self):
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
            self._lock = asyncio.Lock()
        elif self._loop is not loop:
            raise RuntimeError("<asyncio.locks.Event object> is bound to a different event loop")
        if loop.is_closed():  # pragma: no cover
            raise RuntimeError("Event loop is closed")

    async def get_accounts(self):
        self._bind()
        return types.SimpleNamespace(accounts=[types.SimpleNamespace(account_id="A1")])

    async def get_quotes(self, instruments, account_id):
        self._bind()
        async with self._lock:
            await asyncio.sleep(0)
        return [{"outcome": "SUCCESS", "instrument": {"symbol": i.symbol}, "last": 10.0, "previous_close": 9.0}
                for i in instruments]

    async def aclose(self):
        self.closed = True


@pytest.fixture
def fake_sdk(monkeypatch):
    FakeAsyncClient.created = []
    sdk = types.ModuleType("public_api_sdk")
    sdk.AsyncPublicApiClient = FakeAsyncClient
    sdk.ApiKeyAuthConfig = lambda api_secret_key: object()
    sdk.InstrumentType = types.SimpleNamespace(CRYPTO="CRYPTO", EQUITY="EQUITY")
    models = types.ModuleType("public_api_sdk.models")
    models.OrderInstrument = lambda symbol, type: types.SimpleNamespace(symbol=symbol, type=type)
    sdk.models = models
    monkeypatch.setitem(sys.modules, "public_api_sdk", sdk)
    monkeypatch.setitem(sys.modules, "public_api_sdk.models", models)
    monkeypatch.setattr(pc.settings, "PUBLIC_API_SECRET_KEY", "k", raising=False)

    async def _noop(self, results):
        return None
    monkeypatch.setattr(pc.PublicClient, "_fill_previous_closes", _noop)
    pc._reset_async_clients_for_tests()
    yield
    pc._reset_async_clients_for_tests()


@pytest.fixture(autouse=True)
def _bridge_clean():
    yield
    async_bridge.reset_for_tests()


class _ServerLoop:
    """A running 'server' loop in its own thread, like uvicorn's."""

    def __enter__(self):
        self.loop = asyncio.new_event_loop()
        started = threading.Event()

        def run():
            asyncio.set_event_loop(self.loop)
            self.loop.call_soon(started.set)
            self.loop.run_forever()
        self.t = threading.Thread(target=run, daemon=True)
        self.t.start()
        started.wait(5)
        return self

    def call(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(10)

    def __exit__(self, *a):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.t.join(5)
        self.loop.close()


def test_job_thread_and_server_loop_share_public_client_without_loop_errors(fake_sdk, caplog):
    caplog.set_level("WARNING")
    with _ServerLoop() as server:
        # the server loop creates and uses its client first (a request)
        assert "AAPL" in server.call(pc.public_client.get_quotes(["AAPL"]))
        # a scheduler thread (no loop) runs a job coroutine that uses the same module-level client
        for _ in range(3):
            res = async_bridge.run_async(pc.public_client.get_quotes(["MSFT", "NVDA"]))
            assert set(res) == {"MSFT", "NVDA"}
        # and the server keeps working afterwards
        assert "TSLA" in server.call(pc.public_client.get_quotes(["TSLA"]))
    text = caplog.text
    assert "different event loop" not in text
    assert "Event loop is closed" not in text
    assert "already running" not in text
    # one client per loop: the request loop and the background loop
    assert len(FakeAsyncClient.created) == 2


def test_concurrent_job_threads_do_not_hit_already_running(fake_sdk):
    errors = []

    def job(sym):
        try:
            async_bridge.run_async(pc.public_client.get_quotes([sym]))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=job, args=(f"S{i}",)) for i in range(8)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert errors == []
    assert len(FakeAsyncClient.created) == 1


def test_no_running_server_loop_still_works(fake_sdk):
    """Startup, tests, scheduler-only container: nothing else is running a loop."""
    out = async_bridge.run_async(pc.public_client.get_quotes(["AAPL"]))
    assert "AAPL" in out
    # a function plus args form works too
    async def add(a, b):
        return a + b
    assert async_bridge.run_async(add, 2, 3) == 5


def test_run_async_inside_running_loop_refuses_instead_of_deadlocking():
    async def inner():
        return 1

    async def outer():
        with pytest.raises(RuntimeError, match="running event loop"):
            async_bridge.run_async(inner())
    asyncio.run(outer())


def test_request_thread_runs_on_server_loop(fake_sdk):
    """Sync routes (AnyIO worker threads) use the server loop, not the background one."""
    import anyio

    seen = {}

    async def whoami():
        seen["loop"] = asyncio.get_running_loop()

    async def main():
        seen["server"] = asyncio.get_running_loop()
        await anyio.to_thread.run_sync(lambda: async_bridge.run_async(whoami()))
    asyncio.run(main())
    assert seen["loop"] is seen["server"]


def test_timeout_cancels_the_job_coroutine():
    state = {"started": threading.Event(), "cancelled": False}

    async def hang():
        state["started"].set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        async_bridge.run_async(hang(), timeout=0.3)
    assert time.monotonic() - t0 < 4
    assert state["started"].is_set()
    assert state["cancelled"] is True
    # the loop is still healthy for the next job
    async def ok():
        return "ok"
    assert async_bridge.run_async(ok()) == "ok"


def test_shutdown_runs_closers_and_closes_loop_and_clients(fake_sdk):
    async_bridge.run_async(pc.public_client.get_quotes(["AAPL"]))
    loop = async_bridge.background_loop()
    assert FakeAsyncClient.created and not FakeAsyncClient.created[0].closed
    async_bridge.shutdown()
    assert FakeAsyncClient.created[0].closed
    assert loop.is_closed()
    # after shutdown new work is refused instead of silently starting another loop
    with pytest.raises(RuntimeError, match="shut down"):
        async_bridge.run_async(pc.public_client.get_quotes(["AAPL"]))
    async_bridge.reopen()
    # and (tests only) a later job gets a fresh loop and a fresh client
    out = async_bridge.run_async(pc.public_client.get_quotes(["AAPL"]))
    assert "AAPL" in out
    assert len(FakeAsyncClient.created) == 2


def test_cache_service_uses_a_redis_client_per_loop():
    from app.services.redis_cache_service import RedisCacheService

    made = []

    class R:
        def __init__(self):
            self.loop = None
            self.store = {}
            made.append(self)

        async def get(self, k):
            lp = asyncio.get_running_loop()
            self.loop = self.loop or lp
            if self.loop is not lp:
                raise RuntimeError("attached to a different loop")
            return self.store.get(k)

        async def setex(self, k, ttl, v):
            self.store[k] = v

        async def aclose(self):
            pass

    svc = RedisCacheService()

    async def home():
        svc.init_redis(R(), factory=R)
        await svc.get("x")
    asyncio.run(home())
    assert len(made) == 1

    async def job():
        await svc.set("k", {"a": 1}, 5)
        return await svc.get("k")
    assert async_bridge.run_async(job()) == {"a": 1}
    assert len(made) == 2


def test_default_timeout_is_below_the_scheduler_lock_ttl():
    from app.services import scheduler_guard
    assert async_bridge.DEFAULT_JOB_TIMEOUT_S == scheduler_guard.DEFAULT_JOB_TTL_MS / 1000 - 60


def test_timeout_while_the_job_is_stuck_in_a_thread(monkeypatch):
    """Cancelling cannot interrupt a thread: the helper still returns (with TimeoutError) after the
    grace period, the loop stays usable, and the thread is left to finish on its own."""
    monkeypatch.setattr(async_bridge, "CANCEL_GRACE_S", 0.3)
    release = threading.Event()
    state = {"thread_done": False, "cancelled": False}

    def blocking():
        release.wait(10)
        state["thread_done"] = True

    async def stuck():
        try:
            await asyncio.to_thread(blocking)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        async_bridge.run_async(stuck(), timeout=0.3)
    assert time.monotonic() - t0 < 3
    assert state["cancelled"] is True and state["thread_done"] is False   # thread still running
    async def ok():
        return "still serving"
    assert async_bridge.run_async(ok()) == "still serving"
    release.set()
    for _ in range(50):
        if state["thread_done"]:
            break
        time.sleep(0.05)
    assert state["thread_done"]


def test_background_loop_has_a_16_thread_executor_and_reports_lag():
    async def probe():
        loop = asyncio.get_running_loop()
        ex = loop._default_executor
        return ex._max_workers, type(loop).__name__
    workers, _ = async_bridge.run_async(probe())
    assert workers == async_bridge.EXECUTOR_THREADS == 16
    # a job that blocks the loop is visible in the lag figure
    async def block():
        time.sleep(0.6)
    async_bridge.run_async(block())
    time.sleep(0.5)
    lag = async_bridge.loop_lag()
    assert lag["running"] and lag["max_s"] >= 0.3


def test_lag_over_one_second_is_logged_once_per_minute(caplog, monkeypatch):
    caplog.set_level("WARNING")
    async def block():
        time.sleep(1.4)
    async_bridge.run_async(block())
    time.sleep(0.6)
    async_bridge.run_async(block())
    time.sleep(0.6)
    assert sum("background loop was blocked" in r.message for r in caplog.records) == 1


def test_bridge_works_under_uvloop():
    uvloop = pytest.importorskip("uvloop")
    async_bridge.reset_for_tests()
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
    try:
        async def kind():
            return type(asyncio.get_running_loop()).__module__

        assert "uvloop" in async_bridge.run_async(kind())

        async def work():
            await asyncio.sleep(0.01)
            return await asyncio.to_thread(lambda: 7)
        assert async_bridge.run_async(work()) == 7
        with pytest.raises(TimeoutError):
            async def hang():
                await asyncio.sleep(3600)
            async_bridge.run_async(hang(), timeout=0.2)
    finally:
        asyncio.set_event_loop_policy(None)
        async_bridge.reset_for_tests()


def test_status_page_api_line_shows_the_jobs_loop_lag():
    from app.services import system_probes as sp

    async def ok():
        return 1
    async_bridge.run_async(ok())
    time.sleep(0.4)
    ctx = sp.ProbeContext(meter={}, daily={}, now=lambda: time.time(), redis=None)
    res = asyncio.run(sp.probe_api(ctx))
    assert "jobs loop lag" in res.detail and "background_loop_lag_ms" in res.meta
