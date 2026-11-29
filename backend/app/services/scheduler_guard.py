"""Exactly-once background jobs across processes.

Background jobs (APScheduler) write shared data and call paid / rate-limited
APIs. They may be enabled in more than one process: the API and a dedicated
scheduler container during a switch-over, or several gunicorn workers. Two
Redis locks keep every job single-run:

- Leader: one process holds ``qt:scheduler:leader`` (SET NX PX, renewed every
  ttl/3). Only the leader runs jobs; a dead leader's lock expires and another
  process takes over within one TTL.
- Per-job: ``qt:job:<id>`` is held while a job runs, so a slow run is never
  overlapped by the next tick, even across processes.

Redis unavailable -> jobs run as before (single-process behaviour) and this is
logged once; correctness then relies on running one scheduler, as today.
"""
from __future__ import annotations

import functools
import inspect
import logging
import os
import socket
import threading
import uuid
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

LEADER_KEY = "qt:scheduler:leader"
JOB_KEY = "qt:job:{}"
DEFAULT_LEADER_TTL_MS = 60_000
DEFAULT_JOB_TTL_MS = int(os.getenv("SCHEDULER_JOB_LOCK_TTL_S", "1800")) * 1000  # longest expected job run


class Leader:
    """Redis leader lease. ``is_leader`` is only true while the lease is ours."""

    def __init__(self, redis: Any, ttl_ms: int = DEFAULT_LEADER_TTL_MS, owner: Optional[str] = None):
        self.redis = redis
        self.ttl_ms = ttl_ms
        self.token = owner or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.is_leader = False
        self._stop = threading.Event()

    def try_acquire(self) -> bool:
        try:
            self.is_leader = bool(self.redis.set(LEADER_KEY, self.token, nx=True, px=self.ttl_ms)) or self._owns()
            if self.is_leader:
                self.redis.pexpire(LEADER_KEY, self.ttl_ms)
        except Exception as e:  # noqa: BLE001
            logger.warning("scheduler leader acquire failed: %s", e)
            self.is_leader = False
        return self.is_leader

    def _owns(self) -> bool:
        v = self.redis.get(LEADER_KEY)
        return (v.decode() if isinstance(v, bytes) else v) == self.token

    def renew(self) -> bool:
        """Extend our lease, or try to take a free one. Small GET/PEXPIRE race is
        bounded by the TTL and covered by the per-job lock."""
        try:
            if self._owns():
                self.redis.pexpire(LEADER_KEY, self.ttl_ms)
                self.is_leader = True
            else:
                self.is_leader = bool(self.redis.set(LEADER_KEY, self.token, nx=True, px=self.ttl_ms))
        except Exception as e:  # noqa: BLE001
            logger.warning("scheduler leader renew failed: %s", e)
            self.is_leader = False
        return self.is_leader

    def start(self) -> None:
        self.try_acquire()
        logger.info("scheduler leader: %s (%s)", "acquired" if self.is_leader else "standby", self.token)

        def loop() -> None:
            while not self._stop.wait(self.ttl_ms / 3000):
                was = self.is_leader
                if self.renew() != was:
                    logger.info("scheduler leader: %s (%s)", "acquired" if self.is_leader else "lost", self.token)

        threading.Thread(target=loop, name="scheduler-leader", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        try:
            if self._owns():
                self.redis.delete(LEADER_KEY)
        except Exception:  # noqa: BLE001
            pass
        self.is_leader = False


_warned_no_redis = False


def guard(job_id: str, fn: Callable[..., Any], *, redis: Any, leader: Optional[Leader],
          ttl_ms: int = DEFAULT_JOB_TTL_MS) -> Callable[..., Any]:
    """Wrap a sync job: run only on the leader and never overlapping itself."""

    @functools.wraps(fn)
    def run(*a: Any, **kw: Any) -> Any:
        global _warned_no_redis
        if redis is None or leader is None:
            if not _warned_no_redis:
                logger.warning("scheduler_guard: Redis unavailable; jobs run unguarded (single scheduler assumed)")
                _warned_no_redis = True
            return fn(*a, **kw)
        if not leader.is_leader:
            logger.debug("job %s skipped: not the scheduler leader", job_id)
            return None
        key, token = JOB_KEY.format(job_id), uuid.uuid4().hex
        try:
            if not redis.set(key, token, nx=True, px=ttl_ms):
                logger.info("job %s skipped: previous run still in progress", job_id)
                return None
        except Exception as e:  # noqa: BLE001
            logger.warning("job %s lock failed (%s); running unguarded", job_id, e)
            return fn(*a, **kw)
        try:
            return fn(*a, **kw)
        finally:
            try:
                v = redis.get(key)
                if (v.decode() if isinstance(v, bytes) else v) == token:
                    redis.delete(key)
            except Exception:  # noqa: BLE001
                pass

    run.__qt_guarded__ = True  # type: ignore[attr-defined]
    return run


def guard_scheduler(sched: Any, *, redis: Any, leader: Optional[Leader]) -> Any:
    """Patch ``sched.add_job`` so every job registered from now on is guarded.
    Coroutine functions are left as they are (APScheduler's BackgroundScheduler
    only runs sync callables here)."""
    original = sched.add_job

    def add_job(func: Callable[..., Any], *a: Any, **kw: Any) -> Any:
        if callable(func) and not inspect.iscoroutinefunction(func) and not getattr(func, "__qt_guarded__", False):
            func = guard(kw.get("id") or getattr(func, "__name__", "job"), func, redis=redis, leader=leader)
        return original(func, *a, **kw)

    sched.add_job = add_job
    return sched


def sync_redis_from_env() -> Any:
    """Sync redis client for the guard, or None if REDIS_URL is unset/unreachable."""
    url = os.environ.get("REDIS_URL")
    if not url:
        return None
    try:
        import redis as _redis
        client = _redis.Redis.from_url(url, socket_connect_timeout=5, socket_timeout=5, socket_keepalive=True,
                                       health_check_interval=30)
        client.ping()
        return client
    except Exception as e:  # noqa: BLE001
        logger.warning("scheduler_guard: Redis unreachable (%s)", e)
        return None


# ── process-wide leader (also gates non-APScheduler loops, e.g. forecast warm) ──

_current: Optional[Leader] = None
_decided = threading.Event()


def set_current(leader: Optional[Leader]) -> None:
    """Record this process's leader (None: no Redis, so this process acts alone)."""
    global _current
    _current = leader
    _decided.set()


def leads() -> bool:
    """True if this process should run singleton work right now."""
    return _current is None or _current.is_leader


def wait_decided(timeout_s: float) -> bool:
    return _decided.wait(timeout_s)


def release_current() -> None:
    """Graceful shutdown: hand the lease over now instead of after its TTL, so a
    freshly deployed container starts running jobs immediately."""
    if _current is not None:
        _current.stop()
