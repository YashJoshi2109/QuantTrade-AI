"""One door for every request to SEC (www.sec.gov / data.sec.gov).

SEC's fair-access policy allows at most 10 requests per second per client and
blocks clients that exceed it (HTTP 403/429). Before this module each call site
slept 0.12 s on its own, so the statement refresh job, the research page's sync
threads and the header fetch together could exceed the limit, and a block was
treated like any other failure.

* ``acquire()``: one process-wide limiter, MAX_RPS (7) requests per second in total.
* ``trip()`` / ``blocked_for()``: on HTTP 403 or 429 the circuit opens for at least
  CIRCUIT_MIN_S (10 min; longer when Retry-After says so). It is kept in process and,
  when Redis is reachable, in ``qt:sec:blocked_until`` so the other processes stop too.
* ``get_bytes()``: streamed download with a byte cap (Content-Length is checked first,
  then the stream), so one huge companyfacts file cannot exhaust the container.
* ``rss_mib()``: resident memory of this process, for callers that skip heavy work.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from typing import Dict, Optional

import requests

logger = logging.getLogger(__name__)

MAX_RPS = 7.0
CIRCUIT_MIN_S = 600.0
BLOCKED_KEY = "qt:sec:blocked_until"
_MIN_INTERVAL = 1.0 / MAX_RPS

_lock = threading.Lock()
_next_slot = 0.0
_blocked_until = 0.0          # epoch seconds
_redis_cache: dict = {}


class SecBlocked(Exception):
    """SEC refused us (403/429) or the circuit is open: stop all SEC work for now."""

    def __init__(self, message: str, retry_after_s: float = CIRCUIT_MIN_S):
        super().__init__(message)
        self.retry_after_s = retry_after_s


class SecTooLarge(Exception):
    """A download exceeded its byte cap."""


def _redis():
    if "c" not in _redis_cache:
        try:
            from app.services.scheduler_guard import sync_redis_from_env
            _redis_cache["c"] = sync_redis_from_env()
        except Exception:  # noqa: BLE001
            _redis_cache["c"] = None
    return _redis_cache["c"]


def acquire() -> None:
    """Block until this process may send one more request."""
    global _next_slot
    with _lock:
        now = time.monotonic()
        wait = _next_slot - now
        _next_slot = max(now, _next_slot) + _MIN_INTERVAL
    if wait > 0:
        time.sleep(wait)


def blocked_for() -> float:
    """Seconds the circuit stays open (0 when closed)."""
    left = _blocked_until - time.time()
    if left > 0:
        return left
    r = _redis()
    if r is not None:
        try:
            v = r.get(BLOCKED_KEY)
            if v:
                left = float(v.decode() if isinstance(v, bytes) else v) - time.time()
                return max(0.0, left)
        except Exception:  # noqa: BLE001
            pass
    return 0.0


def trip(retry_after_s: Optional[float] = None) -> float:
    """Open the circuit for max(CIRCUIT_MIN_S, Retry-After). Returns the seconds."""
    global _blocked_until
    secs = max(CIRCUIT_MIN_S, float(retry_after_s or 0))
    _blocked_until = time.time() + secs
    r = _redis()
    if r is not None:
        try:
            r.set(BLOCKED_KEY, str(_blocked_until), ex=int(secs) + 60)
        except Exception:  # noqa: BLE001
            pass
    logger.error("SEC blocked us (403/429): no SEC requests for %.0f s", secs)
    return secs


def reset() -> None:
    """Close the circuit (tests)."""
    global _blocked_until, _next_slot
    _blocked_until = 0.0
    _next_slot = 0.0
    _redis_cache.clear()


def _retry_after(resp) -> Optional[float]:
    try:
        return float(resp.headers.get("Retry-After"))
    except (TypeError, ValueError):
        return None


def get_bytes(url: str, headers: Dict[str, str], timeout: float = 30, max_bytes: Optional[int] = None) -> bytes:
    """GET through the limiter and the circuit. Raises SecBlocked on 403/429 (or an
    open circuit), SecTooLarge past ``max_bytes`` (decoded), requests errors otherwise."""
    left = blocked_for()
    if left > 0:
        raise SecBlocked(f"SEC circuit open for another {left:.0f} s", left)
    acquire()
    resp = requests.get(url, headers=headers, timeout=timeout, stream=True)
    try:
        if resp.status_code in (403, 429):
            raise SecBlocked(f"SEC answered HTTP {resp.status_code}", trip(_retry_after(resp)))
        resp.raise_for_status()
        if max_bytes:
            try:
                if int(resp.headers.get("Content-Length") or 0) > max_bytes:
                    raise SecTooLarge(f"Content-Length above {max_bytes} bytes")
            except ValueError:
                pass
        chunks, size = [], 0
        for chunk in resp.iter_content(chunk_size=1 << 20):
            size += len(chunk)
            if max_bytes and size > max_bytes:
                raise SecTooLarge(f"download above {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        resp.close()


def rss_mib() -> float:
    """Resident set size of this process in MiB (0.0 when it cannot be read)."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except OSError:
        pass
    try:
        import resource
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return r / (1024.0 * 1024.0) if sys.platform == "darwin" else r / 1024.0
    except Exception:  # noqa: BLE001
        return 0.0


def rss_limit_mib() -> float:
    try:
        return float(os.getenv("STATEMENT_REFRESH_MAX_RSS_MIB", "1000"))
    except ValueError:
        return 1000.0
