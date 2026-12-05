"""Rate limits that are global to the backfill job, not per call.

No new limiter is implemented here. The job reuses what the pipeline has:

* Alpaca: one ``data.providers.http_retry.SlidingWindowLimiter`` for the whole
  job, sized from the plan's documented per-minute limit times a safety margin
  (Basic plan: 200 calls/min, default margin 0.9 -> 180). ``ThrottledGet``
  wraps the transport that ``AlpacaMarketDataHttp`` sends through, so EVERY
  HTTP request counts against it: first tries, retries, every page of a paged
  answer, bars and corporate actions alike. The limiter also obeys the
  server: a 429 blocks it for ``Retry-After`` (seconds) or until
  ``X-RateLimit-Reset`` (UNIX epoch), and a response with
  ``X-RateLimit-Remaining: 0`` blocks it until the reset, so the next request
  waits instead of drawing a 429.
* OpenFIGI: the provider's own ``SlidingWindowLimiter`` (25 requests/min
  without a key, 250 with one, at 80%) and ``request_with_retry``, which honours
  ``Retry-After``. The job builds ONE provider and uses it for every unit, so
  that limiter is global to the job.
* SEC: ``app.services.sec_http`` (7 requests/s process-wide, below SEC's
  fair-access limit of 10, and a circuit breaker that stops all SEC work on
  403/429). It is process-wide already.

The job is one process with one thread, so "global to the job" means "one
limiter object per vendor". Two jobs started at once would each have their
own; the work plan's leases stop them doing the same unit twice, but nothing
here shares a quota across processes. Run one worker.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

from data.providers.http_retry import SlidingWindowLimiter

from data.backfill.config import BackfillConfig

WINDOW_S = 60.0
RESET_EDGE_S = 0.5      # the quota changes "at" the reset second; do not land on its edge


def alpaca_limiter(cfg: BackfillConfig, *, clock: Callable[[], float] = time.monotonic,
                   sleep: Callable[[float], None] = time.sleep) -> SlidingWindowLimiter:
    return SlidingWindowLimiter(cfg.alpaca_effective_calls_per_minute, WINDOW_S, clock=clock, sleep=sleep)


def server_wait(status: Optional[int], headers: dict, now_epoch: float) -> Optional[float]:
    """Seconds the server asks us to stay away, from one response. None: no instruction.

    ``Retry-After`` (seconds) wins; otherwise ``X-RateLimit-Reset`` when the
    response is a 429 or reports no quota left."""
    h = {str(k).lower(): str(v) for k, v in dict(headers or {}).items()}
    exhausted = status == 429 or h.get("x-ratelimit-remaining", "").strip() == "0"
    raw = h.get("retry-after", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    if not exhausted:
        return None
    raw = h.get("x-ratelimit-reset", "").strip()
    if raw:
        try:
            return max(0.0, float(raw) - now_epoch) + RESET_EDGE_S
        except ValueError:
            pass
    return WINDOW_S if status == 429 else None      # a 429 with no usable header: a full window


class ThrottledGet:
    """An ``http_get`` for ``AlpacaMarketDataHttp`` that takes a slot from the
    job-wide limiter before every request and feeds the server's rate-limit
    headers back into it."""

    def __init__(self, limiter: SlidingWindowLimiter, inner: Optional[Callable[..., Any]] = None, *,
                 wall_clock: Callable[[], float] = time.time) -> None:
        self.limiter = limiter
        self._inner = inner
        self._wall = wall_clock
        self.calls = 0
        self.waited_s = 0.0

    def __call__(self, url: str, **kwargs: Any) -> Any:
        self.waited_s += self.limiter.acquire()
        self.calls += 1
        inner = self._inner
        if inner is None:
            import httpx

            inner = httpx.get
        resp = inner(url, **kwargs)
        wait = server_wait(getattr(resp, "status_code", None), getattr(resp, "headers", None) or {}, self._wall())
        if wait:
            self.limiter.block_for(wait)
        return resp
