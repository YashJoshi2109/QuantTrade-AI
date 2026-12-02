"""Automatic brake for the cheaper free-user model.

Every answer is recorded per plan bucket (paid | free_model | free_control) with
three facts: was it answered, did the post-check pass, and did it end in a
hard error (an error, a refusal, or the free model failing over to another
model).  Over a rolling window (WINDOW_S) with at least MIN_SAMPLE free-model
requests the brake trips when

  * the free model's post-check failure rate exceeds the control's by more than
    GAP_MARGIN (control = free users still on the normal chain, or the paid
    users when the rollout is 100), or
  * its hard-error rate exceeds ERROR_RATE_MAX.

A trip stops routing NEW free requests to the free model for COOLOFF_S, logs ONE
warning, and is shown by the status probe and the admin table.  Events of the
free model recorded before the trip are dropped, so the next evaluation needs
MIN_SAMPLE fresh answers.

State lives in Redis (the ai_guard store's client) with an in-process fallback.
Nothing here blocks a request: routing reads in-process state only (refreshed
from Redis in the background), and writes / evaluation run on a worker thread.
Every failure is swallowed.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

WINDOW_S = 3600            # rolling window
MIN_SAMPLE = 30            # free-model answers in the window before the brake may trip
GAP_MARGIN = 0.05          # post-check failure rate above the control, absolute (5 percentage points)
ERROR_RATE_MAX = 0.10      # hard-error rate of the free model
COOLOFF_S = 1800           # 30 minutes
REFRESH_S = 10.0           # how often routing re-reads the shared open flag

FREE, CONTROL, PAID = "free_model", "free_control", "paid"
_KEY_OPEN = "copilot:freebrake:open"           # JSON {until, reason, at}
_KEY_RESET = "copilot:freebrake:reset"         # epoch: free-model events before it are ignored
_KEY_EV = "copilot:freebrake:ev:{bucket}"      # zset: member "<uuid>|<flags>", score = epoch

_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="copilot-free-brake")
_lock = threading.Lock()
_events: Dict[str, Deque[Tuple[float, str]]] = {b: deque(maxlen=5000) for b in (FREE, CONTROL, PAID)}
_state: Dict[str, Any] = {"until": 0.0, "reason": None, "at": None, "reset": 0.0, "refreshed": 0.0, "tripped": 0}


def _run(fn: Callable[[], None]) -> None:
    """Run off the request path; tests replace this with a direct call."""
    try:
        _pool.submit(fn)
    except Exception:  # noqa: BLE001
        pass


def _client():
    try:
        from app.services import ai_guard
        return ai_guard._redis_client()
    except Exception:  # noqa: BLE001
        return None


def reset_for_tests() -> None:
    with _lock:
        for d in _events.values():
            d.clear()
        _state.update(until=0.0, reason=None, at=None, reset=0.0, refreshed=0.0, tripped=0)


# ── flags: "a" answered, "p" post-check passed, "e" hard error ───────────────
def _flags(answered: bool, postcheck_ok: Optional[bool], error: bool) -> str:
    return ("a" if answered else "") + ("p" if postcheck_ok else "") + ("e" if error else "")


def record(bucket: Optional[str], *, answered: bool, postcheck_ok: Optional[bool], error: bool) -> None:
    """Record one finished request.  Never raises, never blocks."""
    if bucket not in (FREE, CONTROL, PAID):
        return
    now = time.time()
    flags = _flags(answered, postcheck_ok, error)

    def _write() -> None:
        if bucket == FREE and _open_until() > now:
            return                      # in flight when the brake tripped: not evidence about the next window
        try:
            with _lock:
                _events[bucket].append((now, flags))
        except Exception as exc:  # noqa: BLE001
            logger.debug("free brake record skipped: %s", exc)
            return
        try:                            # Redis is shared state: best effort, in-process stays the fallback
            c = _client()
            if c is not None:
                key = _KEY_EV.format(bucket=bucket)
                c.zadd(key, {f"{uuid.uuid4().hex[:12]}|{flags}": now})
                c.zremrangebyscore(key, 0, now - WINDOW_S)
                c.expire(key, WINDOW_S * 2)
        except Exception as exc:  # noqa: BLE001
            logger.debug("free brake redis write skipped: %s", exc)
        if bucket == FREE:
            try:
                evaluate(now)
            except Exception as exc:  # noqa: BLE001
                logger.debug("free brake evaluation skipped: %s", exc)

    _run(_write)


def _read_events(bucket: str, now: float, since: float) -> List[str]:
    """Flags of the events of one bucket in [max(now-WINDOW_S, since), now]."""
    lo = max(now - WINDOW_S, since)
    try:
        c = _client()
        if c is not None:
            rows = c.zrangebyscore(_KEY_EV.format(bucket=bucket), lo, "+inf")
            return [(r.decode() if isinstance(r, bytes) else r).split("|", 1)[-1] for r in rows]
    except Exception:  # noqa: BLE001
        pass
    with _lock:
        return [f for ts, f in _events[bucket] if ts >= lo]


def _rates(flag_list: List[str]) -> Dict[str, Any]:
    n = len(flag_list)
    answered = [f for f in flag_list if "a" in f]
    failed = [f for f in answered if "p" not in f]
    errors = [f for f in flag_list if "e" in f]
    return {"requests": n, "answered": len(answered),
            "postcheck_fail_rate": (len(failed) / len(answered)) if answered else None,
            "error_rate": (len(errors) / n) if n else None}


def stats(now: Optional[float] = None) -> Dict[str, Any]:
    """Window stats per bucket (for the status probe / admin)."""
    now = time.time() if now is None else now
    reset = float(_state.get("reset") or 0.0)
    out = {FREE: _rates(_read_events(FREE, now, reset)),
           CONTROL: _rates(_read_events(CONTROL, now, 0.0)),
           PAID: _rates(_read_events(PAID, now, 0.0))}
    return out


def evaluate(now: Optional[float] = None, rollout_pct: Optional[int] = None) -> Optional[str]:
    """Trip the brake when the window says so.  Returns the reason when it trips."""
    now = time.time() if now is None else now
    if _open_until() > now:
        return None
    if rollout_pct is None:
        try:
            from app.services.copilot import plan_routing
            rollout_pct = plan_routing.rollout_pct()
        except Exception:  # noqa: BLE001
            rollout_pct = 0
    free = _rates(_read_events(FREE, now, float(_state.get("reset") or 0.0)))
    if free["requests"] < MIN_SAMPLE:
        return None
    reason = None
    if free["error_rate"] is not None and free["error_rate"] > ERROR_RATE_MAX:
        reason = f"free-model hard-error rate {free['error_rate']:.1%} > {ERROR_RATE_MAX:.0%} over {free['requests']} requests"
    else:
        control = _rates(_read_events(PAID if rollout_pct >= 100 else CONTROL, now, 0.0))
        if (free["postcheck_fail_rate"] is not None and control["postcheck_fail_rate"] is not None
                and control["answered"] >= MIN_SAMPLE
                and free["postcheck_fail_rate"] - control["postcheck_fail_rate"] > GAP_MARGIN):
            reason = (f"free-model post-check failure rate {free['postcheck_fail_rate']:.1%} vs control "
                      f"{control['postcheck_fail_rate']:.1%} (margin {GAP_MARGIN:.0%}) over {free['requests']} requests")
    if reason:
        trip(reason, now)
    return reason


def trip(reason: str, now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    until = now + COOLOFF_S
    first = True
    try:
        c = _client()
        if c is not None:
            import json
            first = bool(c.set(_KEY_OPEN, json.dumps({"until": until, "reason": reason, "at": now}),
                               nx=True, ex=COOLOFF_S))
            if first:
                c.set(_KEY_RESET, str(now), ex=WINDOW_S * 2)
                c.delete(_KEY_EV.format(bucket=FREE))
    except Exception:  # noqa: BLE001
        first = True
    with _lock:
        if _state["until"] > now:
            first = False
        _state.update(until=until, reason=reason, at=now, reset=now, refreshed=now,
                      tripped=_state["tripped"] + (1 if first else 0))
        _events[FREE].clear()
    if first:
        logger.warning("copilot free-model brake OPEN for %d min: %s", COOLOFF_S // 60, reason)


def _open_until() -> float:
    with _lock:
        return float(_state["until"])


def _refresh_from_shared() -> None:
    try:
        c = _client()
        if c is None:
            return
        import json
        raw = c.get(_KEY_OPEN)
        reset = c.get(_KEY_RESET)
        with _lock:
            if raw:
                d = json.loads(raw)
                _state.update(until=float(d.get("until") or 0), reason=d.get("reason"), at=d.get("at"))
            elif _state["until"] > time.time() and _state.get("shared"):
                _state["until"] = 0.0
            if reset:
                _state["reset"] = max(float(_state.get("reset") or 0), float(reset))
            _state["shared"] = bool(raw)
    except Exception:  # noqa: BLE001
        pass


def is_open() -> bool:
    """True while the cool-off runs.  In-process read; a background refresh pulls
    the shared flag every REFRESH_S so every worker follows the first trip."""
    now = time.time()
    with _lock:
        stale = now - float(_state["refreshed"]) > REFRESH_S
        if stale:
            _state["refreshed"] = now
        until = float(_state["until"])
    if stale:
        _run(_refresh_from_shared)
    return until > now


def state() -> Dict[str, Any]:
    """Brake state for the status probe and the admin table (cheap: in-process
    plus one window read; callers run it off the event loop)."""
    now = time.time()
    with _lock:
        until, reason, at, tripped = float(_state["until"]), _state["reason"], _state["at"], _state["tripped"]
    open_ = until > now
    return {"open": open_, "until": until if open_ else None,
            "seconds_left": int(until - now) if open_ else 0, "reason": reason if open_ else None,
            "last_tripped_at": at, "trips_in_process": tripped,
            "window_s": WINDOW_S, "min_sample": MIN_SAMPLE, "gap_margin": GAP_MARGIN,
            "error_rate_max": ERROR_RATE_MAX, "cooloff_s": COOLOFF_S}
