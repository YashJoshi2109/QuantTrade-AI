"""Bounded, time-limited calls into yfinance from async code.

yfinance scrapes Yahoo through blocking calls. When Yahoo fails (``HTTP Error 401 ... Invalid
Crumb``) such calls pile up in the executor. Every call made through ``run_yf`` is bounded:

* at most YF_MAX_CONCURRENT calls run at once per event loop; others wait in async code (no thread);
* a call that does not finish within YF_TIMEOUT_S (queueing included) raises, and its concurrency slot
  stays taken until its thread really ends, so a hung provider cannot spawn more threads;
* after YF_BREAKER_FAILURES consecutive failures the breaker rejects calls for YF_BREAKER_OPEN_S.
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
_state = {"fails": 0, "open_until": 0.0}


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


def reset() -> None:
    _state.update(fails=0, open_until=0.0)


def _fail(why: str) -> None:
    _state["fails"] += 1
    if _state["fails"] >= YF_BREAKER_FAILURES and time.monotonic() >= _state["open_until"]:
        _state["open_until"] = time.monotonic() + YF_BREAKER_OPEN_S
        logger.warning("yfinance breaker open for %.0fs after %d failures (last: %s)",
                       YF_BREAKER_OPEN_S, _state["fails"], why)


async def run_yf(fn: Callable, *args, timeout: float | None = None, fail_on_none: bool = False):
    """Run blocking ``fn(*args)`` in a worker thread under the bounds above."""
    if time.monotonic() < _state["open_until"]:
        raise YFinanceUnavailable("yfinance breaker is open")
    limit = YF_TIMEOUT_S if timeout is None else timeout
    deadline = time.monotonic() + limit
    sem = _sem()
    try:
        await asyncio.wait_for(sem.acquire(), limit)
    except asyncio.TimeoutError:
        _fail("no free slot")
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
        _fail("timeout")
        raise
    except Exception as e:  # noqa: BLE001
        _fail(type(e).__name__)
        raise
    if res is None and fail_on_none:
        _fail("empty result")
    else:
        _state["fails"] = 0
    return res
