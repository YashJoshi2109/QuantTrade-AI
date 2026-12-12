"""One way to run async code from synchronous code.

Background jobs (APScheduler threads) and sync route handlers sometimes need
to call async services. They used to do that with a private helper per module
that created a fresh event loop per call (or shared one loop between several
scheduler threads), then ran ``run_until_complete`` on it. That mixes badly with
objects that are bound to a loop: an httpx client, an asyncio.Lock/Event, an
async Redis pool. Used from a second loop they fail with "bound to a different
event loop"; used after their loop was closed they fail with "Event loop is
closed"; and two jobs sharing one loop fail with "This event loop is already
running".

Rules this module enforces:

* Request threads (sync routes run by Starlette in an AnyIO worker thread) hand
  the coroutine to the server's own loop with ``anyio.from_thread.run``. The
  coroutine then shares the loop with everything the server created.
* Every other thread (scheduler jobs, startup threads, tests, a scheduler-only
  container with no HTTP traffic) hands it to ONE long-lived background loop
  that runs in its own daemon thread, via ``asyncio.run_coroutine_threadsafe``.
  Many threads can submit at once; the loop is never re-entered, never closed
  between calls, and is closed once, by ``shutdown()``.
* A caller that gives up (timeout) cancels the task on the loop and waits a
  short grace period for it to unwind, so a timed-out job does not keep running
  unobserved.
* Anything that is bound to a loop and must be closed with it registers an
  async closer with ``on_loop_shutdown``; ``shutdown()`` runs them on the
  background loop before it stops.

After a timeout (rule for callers): the helper cancels the task and waits ``CANCEL_GRACE_S``, but
cancelling cannot interrupt code that is blocked in a thread (``asyncio.to_thread``) or in
synchronous calls. That work may still be running when ``TimeoutError`` is raised. The caller must
therefore not touch anything the job was using (a DB session, a connection) again, and does its
failure bookkeeping with fresh resources (see ``stock_briefs._fail_run_safely``).

Why not run jobs on the server loop: several job bodies make blocking calls
(sync SQLAlchemy sessions, pandas) between awaits. On the server loop that would
freeze every request for as long as the job blocks.
"""
from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import logging
import os
import threading
import time
from typing import Any, Awaitable, Callable, List, Optional

logger = logging.getLogger(__name__)

# A job must not outlive its Redis run lock, or the next tick could start a second copy. The
# lock is taken before the clock here starts, so stop a minute before it can lapse.
_LOCK_MARGIN_S = 60.0


def _default_job_timeout_s() -> float:
    from app.services.scheduler_guard import DEFAULT_JOB_TTL_MS
    return max(60.0, DEFAULT_JOB_TTL_MS / 1000.0 - _LOCK_MARGIN_S)


DEFAULT_JOB_TIMEOUT_S = _default_job_timeout_s()
EXECUTOR_THREADS = 16          # the loop's default executor (the server loop has 32)
LAG_WARN_S = 1.0               # a background-loop stall longer than this is logged
LAG_LOG_EVERY_S = 60.0
_LAG_TICK_S = 0.25
# After cancelling a timed-out job, how long to wait for it to unwind.
CANCEL_GRACE_S = 5.0

_lock = threading.Lock()
_closed = False                # set by shutdown(): no new loop is created afterwards
_last_lag_s = 0.0
_max_lag_s = 0.0
_loop: Optional[asyncio.AbstractEventLoop] = None
_thread: Optional[threading.Thread] = None
_closers: List[Callable[[], Awaitable[Any]]] = []


async def _lag_monitor() -> None:
    """Measures how late a short sleep wakes up: the time the loop spent blocked."""
    global _last_lag_s, _max_lag_s
    last_log = 0.0
    loop = asyncio.get_running_loop()
    while True:
        t0 = loop.time()
        await asyncio.sleep(_LAG_TICK_S)
        lag = max(0.0, loop.time() - t0 - _LAG_TICK_S)
        _last_lag_s = lag
        _max_lag_s = max(_max_lag_s, lag)
        if lag > LAG_WARN_S and time.monotonic() - last_log > LAG_LOG_EVERY_S:
            last_log = time.monotonic()
            logger.warning("async_bridge: the background loop was blocked for %.1fs (a job is running "
                           "synchronous code on it)", lag)


def loop_lag() -> dict:
    """Last and worst measured lag of the background loop, in seconds (0 when it is not running)."""
    return {"last_s": round(_last_lag_s, 3), "max_s": round(_max_lag_s, 3),
            "running": _loop is not None and not _loop.is_closed()}


def _loop_main(loop: asyncio.AbstractEventLoop, ready: threading.Event) -> None:
    asyncio.set_event_loop(loop)
    loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(
        max_workers=EXECUTOR_THREADS, thread_name_prefix="qt-bg-exec"))
    logger.info("async_bridge: background loop is %s (default executor: %d threads)",
                type(loop).__module__ + "." + type(loop).__qualname__, EXECUTOR_THREADS)
    monitor = loop.create_task(_lag_monitor())
    loop.call_soon(ready.set)
    try:
        loop.run_forever()
    finally:
        try:
            monitor.cancel()
            pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:  # noqa: BLE001
            logger.debug("async_bridge: loop cleanup failed", exc_info=True)
        finally:
            loop.close()


def background_loop() -> asyncio.AbstractEventLoop:
    """The long-lived background loop, started on first use."""
    global _loop, _thread
    with _lock:
        if _closed:
            raise RuntimeError("async_bridge is shut down; no new background work is accepted")
        if _loop is not None and not _loop.is_closed() and _thread is not None and _thread.is_alive():
            return _loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()
        t = threading.Thread(target=_loop_main, args=(loop, ready), name="qt-background-loop", daemon=True)
        t.start()
        if not ready.wait(10):
            raise RuntimeError("background event loop did not start")
        _loop, _thread = loop, t
        return loop


def on_loop_shutdown(closer: Callable[[], Awaitable[Any]]) -> None:
    """Register an async function that closes loop-bound resources. It runs on the
    background loop at ``shutdown()``."""
    with _lock:
        if closer not in _closers:
            _closers.append(closer)


def shutdown(timeout: float = 20.0) -> None:
    """Run the closers, then stop and close the background loop, within ONE overall deadline
    (gunicorn's graceful timeout is 30 s). Safe to call twice. Afterwards the bridge refuses new
    work instead of quietly starting a fresh loop."""
    global _loop, _thread, _closed
    deadline = time.monotonic() + timeout
    with _lock:
        _closed = True
        loop, thread, closers = _loop, _thread, list(_closers)
        _loop = _thread = None
        _closers.clear()
    if loop is None or loop.is_closed():
        return
    for closer in closers:
        left = deadline - time.monotonic()
        if left <= 0:
            logger.warning("async_bridge: shutdown deadline reached; skipping closer %s",
                           getattr(closer, "__name__", closer))
            continue
        try:
            asyncio.run_coroutine_threadsafe(closer(), loop).result(min(left, 5.0))
        except Exception as e:  # noqa: BLE001
            logger.warning("async_bridge: closer %s failed: %s: %s", getattr(closer, "__name__", closer),
                           type(e).__name__, e)
    loop.call_soon_threadsafe(loop.stop)
    if thread is not None:
        thread.join(max(0.5, deadline - time.monotonic()))


def reopen() -> None:
    """Allow the bridge to start again after shutdown() (tests only: an app lifespan shutdown in
    one test must not disable it for the rest of the session)."""
    global _closed
    with _lock:
        _closed = False


def reset_for_tests() -> None:
    shutdown()
    reopen()


atexit.register(shutdown)


def _in_anyio_worker_thread() -> bool:
    """True inside a thread started by Starlette/AnyIO for a sync route."""
    try:
        import anyio.from_thread as ft
        ft.run_sync(lambda: None)
        return True
    except Exception:  # noqa: BLE001 - not a worker thread (or no AnyIO loop): use the background loop
        return False


def _has_running_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def run_async(coro_or_fn, *args, timeout: Optional[float] = None, **kwargs):
    """Run a coroutine (or call an async function with args) to completion from
    synchronous code and return its result.

    ``timeout`` (seconds) bounds the wait for jobs on the background loop: on
    expiry the task is cancelled, we wait up to ``CANCEL_GRACE_S`` for it to
    unwind, and ``TimeoutError`` is raised. Scheduler jobs get
    ``DEFAULT_JOB_TIMEOUT_S`` when they pass none; pass ``timeout=0`` for no limit.

    Raises RuntimeError if called from a thread that is itself running an event
    loop: awaiting is the right thing there, and blocking would deadlock it.
    """
    coro = coro_or_fn(*args, **kwargs) if callable(coro_or_fn) and not asyncio.iscoroutine(coro_or_fn) else coro_or_fn
    if _has_running_loop():
        if asyncio.iscoroutine(coro):
            coro.close()
        raise RuntimeError("run_async() called from a running event loop; await the coroutine instead")

    if _in_anyio_worker_thread():
        import anyio.from_thread as ft

        async def _wrap():
            return await coro
        return ft.run(_wrap)

    loop = background_loop()
    finished = threading.Event()

    async def _tracked():
        try:
            return await coro
        finally:
            finished.set()

    fut = asyncio.run_coroutine_threadsafe(_tracked(), loop)
    limit = DEFAULT_JOB_TIMEOUT_S if timeout is None else (timeout or None)
    try:
        return fut.result(limit)
    except concurrent.futures.TimeoutError:
        fut.cancel()  # cancels the task on the loop thread
        if not finished.wait(CANCEL_GRACE_S):
            logger.warning("async_bridge: cancelled job still unwinding after %.0fs "
                           "(blocked in synchronous code?)", CANCEL_GRACE_S)
        raise TimeoutError(f"async job exceeded {limit:.0f}s and was cancelled") from None
