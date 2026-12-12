"""Bounded, time-limited calls into yfinance from async code.

yfinance scrapes Yahoo through blocking calls. When Yahoo fails (``HTTP Error 401 ... Invalid
Crumb``) such calls pile up in the executor. Every call made through ``run_yf`` is bounded:

* at most YF_MAX_CONCURRENT calls run at once per event loop; others wait in async code (no thread);
* a call that does not finish within YF_TIMEOUT_S (queueing included) raises, and its concurrency slot
  stays taken until its thread really ends, so a hung provider cannot spawn more threads;
* after YF_BREAKER_FAILURES consecutive failures the breaker rejects calls for YF_BREAKER_OPEN_S.
  Each call type (``kind``: "quotes", "history", "earnings_history") has its own breaker, so the
  earnings-history scrape failing does not block quotes and the other way round.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Dict

logger = logging.getLogger(__name__)

YF_MAX_CONCURRENT = 4
YF_TIMEOUT_S = 20.0
YF_BREAKER_FAILURES = 5
YF_BREAKER_OPEN_S = 60.0

_sems: Dict[Any, asyncio.Semaphore] = {}
DEFAULT_KIND = "quotes"
_states: Dict[str, Dict[str, float]] = {}


class YFinanceUnavailable(RuntimeError):
    """The yfinance breaker is open, or the call could not get a slot in time."""


def _sem() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    for lp in [lp for lp in _sems if lp.is_closed()]:
        _sems.pop(lp, None)
    s = _sems.get(loop)
    if s is None:
        s = _sems[loop] = asyncio.Semaphore(YF_MAX_CONCURRENT)
    return s


def _st(kind: str) -> Dict[str, float]:
    s = _states.get(kind)
    if s is None:
        s = _states[kind] = {"fails": 0, "open_until": 0.0}
    return s


# Back-compat view of the default (quotes) breaker.
_state = _st(DEFAULT_KIND)


def reset(kind: str | None = None) -> None:
    for k, s in list(_states.items()):
        if kind is None or k == kind:
            s.update(fails=0, open_until=0.0)


def _fail(why: str, kind: str = DEFAULT_KIND) -> None:
    st = _st(kind)
    st["fails"] += 1
    if st["fails"] >= YF_BREAKER_FAILURES and time.monotonic() >= st["open_until"]:
        st["open_until"] = time.monotonic() + YF_BREAKER_OPEN_S
        logger.warning("yfinance %s breaker open for %.0fs after %d failures (last: %s)",
                       kind, YF_BREAKER_OPEN_S, st["fails"], why)


async def run_yf(fn: Callable, *args, timeout: float | None = None, fail_on_none: bool = False,
                 kind: str = DEFAULT_KIND):
    """Run blocking ``fn(*args)`` in a worker thread under the bounds above. ``kind`` picks the breaker."""
    state = _st(kind)
    if time.monotonic() < state["open_until"]:
        raise YFinanceUnavailable(f"yfinance {kind} breaker is open")
    limit = YF_TIMEOUT_S if timeout is None else timeout
    deadline = time.monotonic() + limit
    sem = _sem()
    try:
        await asyncio.wait_for(sem.acquire(), limit)
    except asyncio.TimeoutError:
        _fail("no free slot", kind)
        raise YFinanceUnavailable("yfinance is busy") from None
    fut = asyncio.ensure_future(asyncio.to_thread(fn, *args))

    def _release(f: "asyncio.Future") -> None:
        sem.release()                 # the slot is freed when the thread really ends
        if not f.cancelled():
            f.exception()
    fut.add_done_callback(_release)
    try:
        res = await asyncio.wait_for(asyncio.shield(fut), max(0.1, deadline - time.monotonic()))
    except asyncio.TimeoutError:
        _fail("timeout", kind)
        raise
    except Exception as e:  # noqa: BLE001
        _fail(type(e).__name__, kind)
        raise
    if res is None and fail_on_none:
        _fail("empty result", kind)
    else:
        state["fails"] = 0
    return res
