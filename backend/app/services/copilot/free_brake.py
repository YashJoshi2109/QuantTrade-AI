"""Automatic brake for the cheaper free-user model.

Every answer is recorded per plan bucket (paid | free_model | free_control).  An event is a FAILURE when it
ended in a hard error (provider error, refusal by the model, or the free model failing over to the fallback),
when the answer was empty or cut by the token cap, or when the post-check did not pass.  Events whose
post-check does not apply (site help) and that did not fail otherwise are left out of the pass-rate
denominator in every group.  A correct canned / policy refusal never reaches this module.

Decision (over a rolling WINDOW_S, evaluated after each free-model event):

  * hard-error rate of the free model above ERROR_RATE_MAX                       -> trip
  * relative check: one-sided two-proportion z-test (pooled) that the free model's failure rate is higher
    than the control's, at CONFIDENCE_Z (one-sided 99.5%), AND the observed gap is at least GAP_MARGIN
    (a gap too small to matter never trips).  Needs MIN_SAMPLE free-model and MIN_CONTROL_SAMPLE control events.
      - rollout below 100: control = free users still on the normal chain (free_control)
      - rollout 100: no same-model control exists, so the stored PRE-ROLLOUT baseline is used (the last
        free_control failure rate recorded with at least MIN_CONTROL_SAMPLE events, with its n and date)
  * when the relative check cannot run (control too small, or no stored baseline) it is reported as skipped
    ("relative check skipped: control n=X") and the ABSOLUTE floor applies instead: trip when the free model's
    pass rate is below ABS_PASS_FLOOR with at least MIN_SAMPLE events.

Cool-off grows with repeated trips: COOLOFF_STAGES_S (30 min, 2 h, 6 h); a fourth trip keeps the model off
until an operator changes COPILOT_FREE_MODEL or COPILOT_FREE_MODEL_ROLLOUT and redeploys.  The trip count
resets after HEALTHY_RESET_S without a trip.  The trip state survives restarts in Redis; with Redis down at
start the brake starts closed and the stage is reported unknown.  Free-model events recorded before a trip are
dropped, so the next evaluation needs MIN_SAMPLE fresh answers.

Redis (the ai_guard store's client) with an in-process fallback.  Nothing blocks a request: routing reads
in-process state only (refreshed from Redis in the background), writes run on a worker thread, every failure is
swallowed.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

WINDOW_S = 3600                    # rolling window
MIN_SAMPLE = 30                    # free-model events (counted) before any check may trip
MIN_CONTROL_SAMPLE = 30            # control (or stored baseline) events before the relative check may run
CONFIDENCE_Z = 2.576               # one-sided 99.5% (many looks at one stream: stricter than a single-look 95%)
GAP_MARGIN = 0.05                  # observed failure-rate gap that matters, absolute (5 percentage points)
ERROR_RATE_MAX = 0.10              # hard-error rate of the free model
ABS_PASS_FLOOR = 0.85              # absolute floor on the free model's pass rate when no relative check is possible
COOLOFF_STAGES_S = (1800, 7200, 21600)     # 30 min, 2 h, 6 h; the next trip stays off until an operator re-enables
HEALTHY_RESET_S = 86400            # no trip for this long after a cool-off: the trip count starts again
REFRESH_S = 10.0                   # how often routing re-reads the shared state

FREE, CONTROL, PAID = "free_model", "free_control", "paid"
_KEY_STATE = "copilot:freebrake:state"         # JSON {until, reason, at, trips, permanent, fingerprint, reset}
_KEY_BASE = "copilot:freebrake:baseline"       # JSON {fail_rate, n, at}
_KEY_EV = "copilot:freebrake:ev:{bucket}"      # zset: member "<uuid>|<flags>", score = epoch
_FOREVER = float("inf")

_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="copilot-free-brake")
_lock = threading.Lock()
_events: Dict[str, Deque[Tuple[float, str]]] = {b: deque(maxlen=5000) for b in (FREE, CONTROL, PAID)}
_state: Dict[str, Any] = {}
_baseline: Dict[str, Any] = {}


def _fresh_state() -> Dict[str, Any]:
    return {"until": 0.0, "reason": None, "at": None, "reset": 0.0, "refreshed": 0.0, "trips": 0,
            "permanent": False, "fingerprint": None, "shared_ok": False, "relative_skipped": None,
            "control_events": 0}


_state.update(_fresh_state())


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
        _state.clear()
        _state.update(_fresh_state())
        _baseline.clear()


def _settings_fingerprint() -> str:
    return f"{os.getenv('COPILOT_FREE_MODEL', '').strip()}|{os.getenv('COPILOT_FREE_MODEL_ROLLOUT', '').strip()}"


# ── events ───────────────────────────────────────────────────────────────────
def _flags(answered: bool, postcheck_ok: Optional[bool], error: bool, truncated: bool, applicable: bool) -> str:
    failure = error or truncated or (applicable and postcheck_ok is False)
    counted = applicable or error or truncated
    return ("c" if counted else "") + ("f" if failure else "") + ("e" if error else "") + ("t" if truncated else "")


def record(bucket: Optional[str], *, answered: bool, postcheck_ok: Optional[bool], error: bool,
           truncated: bool = False, applicable: bool = True) -> None:
    """Record one finished request.  Never raises, never blocks."""
    if bucket not in (FREE, CONTROL, PAID):
        return
    now = time.time()
    flags = _flags(answered, postcheck_ok, error, truncated, applicable)

    def _write() -> None:
        if bucket == FREE and _open_until() > now:
            return                      # in flight when the brake tripped: not evidence about the next window
        try:
            with _lock:
                _events[bucket].append((now, flags))
                if bucket == CONTROL:
                    _state["control_events"] += 1
                    refresh_baseline = _state["control_events"] % 10 == 0
                else:
                    refresh_baseline = False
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
        try:
            if refresh_baseline:
                _update_baseline(now)
            if bucket == FREE:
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
    counted = [f for f in flag_list if "c" in f]
    failed = [f for f in counted if "f" in f]
    return {"requests": len(flag_list), "counted": len(counted), "failures": len(failed),
            "fail_rate": (len(failed) / len(counted)) if counted else None,
            "pass_rate": (1 - len(failed) / len(counted)) if counted else None,
            "errors": sum(1 for f in flag_list if "e" in f),
            "error_rate": (sum(1 for f in flag_list if "e" in f) / len(flag_list)) if flag_list else None,
            "truncated": sum(1 for f in flag_list if "t" in f)}


def stats(now: Optional[float] = None) -> Dict[str, Any]:
    """Window stats per bucket (for the status probe / admin)."""
    now = time.time() if now is None else now
    reset = float(_state.get("reset") or 0.0)
    return {FREE: _rates(_read_events(FREE, now, reset)), CONTROL: _rates(_read_events(CONTROL, now, 0.0)),
            PAID: _rates(_read_events(PAID, now, 0.0))}


# ── statistics ───────────────────────────────────────────────────────────────
def one_sided_z(f1: int, n1: int, f2: int, n2: int) -> Optional[float]:
    """z of H1: failure rate 1 > failure rate 2 (pooled two-proportion test); None when undefined."""
    if n1 <= 0 or n2 <= 0:
        return None
    p = (f1 + f2) / (n1 + n2)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2))
    if se == 0:
        return 0.0 if f1 / n1 == f2 / n2 else (math.inf if f1 / n1 > f2 / n2 else -math.inf)
    return (f1 / n1 - f2 / n2) / se


def _relative_trips(free: Dict[str, Any], base_fail: int, base_n: int) -> Tuple[bool, str]:
    z = one_sided_z(free["failures"], free["counted"], base_fail, base_n)
    gap = free["fail_rate"] - base_fail / base_n
    if z is not None and z > CONFIDENCE_Z and gap >= GAP_MARGIN:
        return True, (f"free-model failure rate {free['fail_rate']:.1%} vs control {base_fail / base_n:.1%} "
                      f"(gap {gap:.1%}, z={z:.2f} > {CONFIDENCE_Z}, n={free['counted']} vs {base_n})")
    return False, ""


def _update_baseline(now: float) -> None:
    """Remember the free_control failure rate while the rollout is below 100 (the pre-rollout baseline)."""
    from app.services.copilot import plan_routing
    if plan_routing.rollout_pct() >= 100:
        return
    ctl = _rates(_read_events(CONTROL, now, 0.0))
    if ctl["counted"] < MIN_CONTROL_SAMPLE:
        return
    b = {"fail_rate": ctl["fail_rate"], "n": ctl["counted"], "at": now}
    with _lock:
        _baseline.update(b)
    try:
        c = _client()
        if c is not None:
            c.set(_KEY_BASE, json.dumps(b))
    except Exception:  # noqa: BLE001
        pass


def baseline() -> Optional[Dict[str, Any]]:
    try:
        c = _client()
        if c is not None:
            raw = c.get(_KEY_BASE)
            if raw:
                return json.loads(raw)
    except Exception:  # noqa: BLE001
        pass
    with _lock:
        return dict(_baseline) if _baseline else None


def evaluate(now: Optional[float] = None, rollout_pct: Optional[int] = None) -> Optional[str]:
    """Trip the brake when the window says so.  Returns the reason when it trips."""
    now = time.time() if now is None else now
    if _open_until() > now:
        return None
    _maybe_reset_trips(now)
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
        reason = (f"free-model hard-error rate {free['error_rate']:.1%} > {ERROR_RATE_MAX:.0%} "
                  f"over {free['requests']} requests")
    elif free["counted"] >= MIN_SAMPLE:
        skipped = None
        if rollout_pct >= 100:
            b = baseline()
            if b and b.get("n", 0) >= MIN_CONTROL_SAMPLE:
                trips, why = _relative_trips(free, round(b["fail_rate"] * b["n"]), int(b["n"]))
                reason = why if trips else None
            else:
                skipped = "relative check skipped: rollout is 100 and no stored pre-rollout baseline"
        else:
            ctl = _rates(_read_events(CONTROL, now, 0.0))
            if ctl["counted"] >= MIN_CONTROL_SAMPLE:
                trips, why = _relative_trips(free, ctl["failures"], ctl["counted"])
                reason = why if trips else None
            else:
                skipped = f"relative check skipped: control n={ctl['counted']}"
        with _lock:
            _state["relative_skipped"] = skipped
        if skipped and not reason and free["pass_rate"] < ABS_PASS_FLOOR:
            reason = (f"free-model pass rate {free['pass_rate']:.1%} below the absolute floor {ABS_PASS_FLOOR:.0%} "
                      f"over {free['counted']} answers ({skipped})")
    if reason:
        trip(reason, now)
    return reason


# ── trip / cool-off ──────────────────────────────────────────────────────────
def _maybe_reset_trips(now: float) -> None:
    with _lock:
        if (_state["trips"] and not _state["permanent"] and _state["until"] <= now
                and _state["at"] and now - float(_state["at"]) > HEALTHY_RESET_S):
            _state["trips"] = 0


def _persist_state() -> None:
    try:
        c = _client()
        if c is not None:
            with _lock:
                d = {k: (None if _state[k] == _FOREVER else _state[k]) for k in
                     ("until", "reason", "at", "trips", "permanent", "fingerprint", "reset")}
                if _state["until"] == _FOREVER:
                    d["until"] = "inf"
            c.set(_KEY_STATE, json.dumps(d))
    except Exception:  # noqa: BLE001
        pass


def cooloff_for(trips: int) -> float:
    """Seconds off for the Nth trip (1-based); infinity from the trip after the last stage."""
    return float(COOLOFF_STAGES_S[trips - 1]) if 1 <= trips <= len(COOLOFF_STAGES_S) else _FOREVER


def trip(reason: str, now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    with _lock:
        if _state["until"] > now:
            return                                   # already open: one trip, one warning
        trips = int(_state["trips"]) + 1
        off = cooloff_for(trips)
        until = now + off if off != _FOREVER else _FOREVER
        _state.update(until=until, reason=reason, at=now, reset=now, refreshed=now, trips=trips,
                      permanent=off == _FOREVER, fingerprint=_settings_fingerprint())
        _events[FREE].clear()
    try:
        c = _client()
        if c is not None:
            c.delete(_KEY_EV.format(bucket=FREE))
    except Exception:  # noqa: BLE001
        pass
    _persist_state()
    if off == _FOREVER:
        logger.warning("copilot free-model brake OPEN until an operator re-enables it (trip %d): %s", trips, reason)
    else:
        logger.warning("copilot free-model brake OPEN for %d min (trip %d of %d stages): %s",
                       int(off // 60), trips, len(COOLOFF_STAGES_S), reason)


def _open_until() -> float:
    with _lock:
        return _effective_until()


def _effective_until() -> float:
    """Caller holds _lock.  A permanent hold lifts when the operator changed the free-model settings."""
    if _state["permanent"] and _state.get("fingerprint") not in (None, _settings_fingerprint()):
        _state.update(permanent=False, until=0.0, trips=0)
    return float(_state["until"])


def _refresh_from_shared() -> None:
    try:
        c = _client()
        if c is None:
            return
        raw = c.get(_KEY_STATE)
        with _lock:
            _state["shared_ok"] = True
            if raw:
                d = json.loads(raw)
                until = d.get("until")
                _state.update(until=_FOREVER if until == "inf" else float(until or 0), reason=d.get("reason"),
                              at=d.get("at"), trips=int(d.get("trips") or 0), permanent=bool(d.get("permanent")),
                              fingerprint=d.get("fingerprint"),
                              reset=max(float(_state.get("reset") or 0), float(d.get("reset") or 0)))
    except Exception:  # noqa: BLE001
        pass


def is_open() -> bool:
    """True while a cool-off runs.  In-process read; a background refresh pulls the shared state every
    REFRESH_S so every worker (and a restarted process) follows the first trip."""
    now = time.time()
    with _lock:
        stale = now - float(_state["refreshed"]) > REFRESH_S
        if stale:
            _state["refreshed"] = now
        until = _effective_until()
    if stale:
        _run(_refresh_from_shared)
    return until > now


def state() -> Dict[str, Any]:
    """Brake state for the status probe and the admin card (in-process; no Redis read)."""
    now = time.time()
    with _lock:
        until = _effective_until()
        reason, at, trips = _state["reason"], _state["at"], int(_state["trips"])
        permanent, shared_ok, skipped = bool(_state["permanent"]), bool(_state["shared_ok"]), _state["relative_skipped"]
    open_ = until > now
    stage = min(trips, len(COOLOFF_STAGES_S) + 1)
    return {"open": open_, "until": until if open_ and until != _FOREVER else None,
            "seconds_left": int(until - now) if open_ and until != _FOREVER else 0,
            "permanent": permanent and open_, "reason": reason if open_ else None,
            "last_tripped_at": at, "trips": trips, "stage": stage,
            "stage_known": shared_ok,        # False: Redis never answered in this process, trip history unknown
            "relative_skipped": skipped,
            "window_s": WINDOW_S, "min_sample": MIN_SAMPLE, "min_control_sample": MIN_CONTROL_SAMPLE,
            "gap_margin": GAP_MARGIN, "confidence_z": CONFIDENCE_Z, "abs_pass_floor": ABS_PASS_FLOOR,
            "error_rate_max": ERROR_RATE_MAX, "cooloff_stages_s": list(COOLOFF_STAGES_S)}
