"""Bounded HTTP retries with backoff and jitter, shared by the offline data providers.

* ``request_with_retry`` retries network errors and the statuses in
  ``RetryPolicy.retry_statuses`` at most ``max_attempts`` times.  A ``Retry-After``
  header (seconds or an HTTP date) takes precedence over the computed backoff; a
  ``Retry-After`` longer than ``max_retry_after`` ends the attempt at once instead of
  sleeping for it, because the caller's cache makes a later rerun cheap.
* ``SlidingWindowLimiter`` keeps a client under "N requests per window" limits
  (OpenFIGI: 25 or 250 requests per 60 seconds).

Clock, sleep and random source are injectable, so tests run without waiting.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Deque, Optional, Tuple

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 5
    base_delay: float = 1.0          # seconds; doubles on every attempt
    max_delay: float = 60.0
    jitter: float = 0.25             # each delay is multiplied by 1 + U(0, jitter)
    retry_statuses: Tuple[int, ...] = (429, 500, 502, 503, 504)
    max_retry_after: float = 120.0   # a longer Retry-After is not slept, it raises


class RetryExhausted(Exception):
    """All attempts failed.  ``status`` is the last HTTP status (None for a network
    error) and ``retry_after`` the server's last Retry-After in seconds, if any."""

    def __init__(self, message: str, status: Optional[int] = None, retry_after: Optional[float] = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def backoff_delay(attempt: int, policy: RetryPolicy, rng: Optional[random.Random] = None) -> float:
    """Delay before retry number ``attempt`` (0-based): exponential, capped, with jitter."""
    base = min(policy.max_delay, policy.base_delay * (2 ** attempt))
    return base * (1.0 + (rng or random).uniform(0.0, policy.jitter))


def parse_retry_after(value: Any, now: Optional[datetime] = None) -> Optional[float]:
    """``Retry-After`` as seconds: a number of seconds or an HTTP date.  None when absent
    or unreadable; never negative."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        return max(0.0, float(s))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - (now or datetime.now(timezone.utc))).total_seconds())


def request_with_retry(
    send: Callable[[], Any],
    *,
    policy: RetryPolicy = RetryPolicy(),
    sleep: Callable[[float], None] = time.sleep,
    rng: Optional[random.Random] = None,
    label: str = "request",
    retry_exceptions: Tuple[type, ...] = (OSError,),
) -> Any:
    """Call ``send()`` until it returns a response whose status is not retryable.

    ``send`` returns an object with ``status_code`` and ``headers`` (a
    ``requests.Response``).  ``requests`` exceptions derive from ``OSError``, so the
    default ``retry_exceptions`` covers timeouts and connection errors.  ``label`` is
    used in log lines and must not contain credentials.
    """
    last_status: Optional[int] = None
    last_retry_after: Optional[float] = None
    last_error = ""
    for attempt in range(policy.max_attempts):
        try:
            resp = send()
        except retry_exceptions as e:
            last_status, last_retry_after, last_error = None, None, type(e).__name__
            delay = backoff_delay(attempt, policy, rng)
        else:
            status = int(resp.status_code)
            if status not in policy.retry_statuses:
                return resp
            last_status, last_error = status, f"HTTP {status}"
            last_retry_after = parse_retry_after(resp.headers.get("Retry-After"))
            if last_retry_after is not None and last_retry_after > policy.max_retry_after:
                raise RetryExhausted(
                    f"{label}: {last_error}, Retry-After {last_retry_after:.0f} s is above the "
                    f"{policy.max_retry_after:.0f} s this client waits",
                    status=status, retry_after=last_retry_after)
            delay = backoff_delay(attempt, policy, rng)
            if last_retry_after is not None:      # the server's number wins; jitter only adds to it
                delay = last_retry_after * (1.0 + (rng or random).uniform(0.0, policy.jitter))
        if attempt + 1 < policy.max_attempts:
            log.warning("%s: %s, retry %d/%d in %.1f s", label, last_error, attempt + 1,
                        policy.max_attempts - 1, delay)
            sleep(delay)
    raise RetryExhausted(f"{label}: gave up after {policy.max_attempts} attempts ({last_error})",
                         status=last_status, retry_after=last_retry_after)


class SlidingWindowLimiter:
    """At most ``max_calls`` calls in any ``window_s`` seconds (thread-safe)."""

    def __init__(self, max_calls: int, window_s: float = 60.0,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if max_calls < 1:
            raise ValueError("max_calls must be at least 1")
        self.max_calls = max_calls
        self.window_s = window_s
        self._clock = clock
        self._sleep = sleep
        self._calls: Deque[float] = deque()
        self._blocked_until = 0.0
        self._lock = threading.Lock()

    def block_for(self, seconds: float) -> None:
        """No call before ``seconds`` from now (the server said the window is used up)."""
        with self._lock:
            self._blocked_until = max(self._blocked_until, self._clock() + max(0.0, seconds))

    def acquire(self) -> float:
        """Wait until one more call is allowed and record it.  Returns the seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                while self._calls and now - self._calls[0] >= self.window_s:
                    self._calls.popleft()
                wait = self._blocked_until - now
                if wait <= 0 and len(self._calls) >= self.max_calls:
                    wait = self.window_s - (now - self._calls[0])
                if wait <= 0:
                    self._calls.append(now)
                    return waited
            self._sleep(wait)
            waited += wait
