"""Automatic brake for the cheaper free-user model.

Every answer is recorded per plan bucket (paid | free_model | free_control).  An event is a FAILURE when it
ended in a hard error (provider error, refusal by the model, or the free model failing over to the fallback),
when the answer was empty or cut by the token cap, or when the post-check did not pass.  Events whose
post-check does not apply (site help) and that did not fail otherwise are left out of the pass-rate
denominator in every group.  A correct canned / policy refusal never reaches this module.

SAMPLE.  The free-model sample is its most recent FREE_WINDOW_N answers from the last WINDOW_MAX_S (24 h); the
control sample is its most recent CONTROL_WINDOW_N.  A count-based window (not "the last hour") keeps the brake
working at low volume: 20 free answers a day still fill a window in about three days instead of never.

CONDITION (checked after each free-model answer, needs MIN_SAMPLE free-model answers):

  * hard-error rate of the free model above ERROR_RATE_MAX; or
  * relative: one-sided pooled two-proportion z-test that the free model's failure rate is higher than the
    control's at CONFIDENCE_Z, AND an observed gap of at least GAP_MARGIN.  Control = free users still on the
    normal chain (needs MIN_CONTROL_SAMPLE).  At rollout 100 there is no same-model control, so the stored
    PRE-ROLLOUT baseline is used (the last free_control failure rate recorded with at least MIN_CONTROL_SAMPLE
    answers, with its n and date); or
  * absolute floor when the relative check cannot run ("relative check skipped: control n=X" / no baseline):
    pass rate below ABS_PASS_FLOOR.

CONFIRMATION.  The first time the condition holds it only starts a confirmation: the brake needs MIN_SAMPLE
FRESH free-model answers (recorded after that moment, an independent sample) on which the condition holds again
at the lower CONFIRM_Z.  A condition that fails on the fresh sample, or a confirmation not completed within
CONFIRM_TIMEOUT_S, is dropped.  This is what keeps the false-trip rate low over a week of continuous looking
(see docs/copilot-plan-tiers.md for the simulated table).

COOL-OFF grows with repeated trips: COOLOFF_STAGES_S (30 min, 2 h, 6 h); the next trip keeps the model off
until an operator calls reset (admin endpoint) or changes COPILOT_FREE_MODEL / COPILOT_FREE_MODEL_ROLLOUT and
redeploys.  The trip count resets after HEALTHY_RESET_S without a trip.  Trips are counted atomically in Redis
(WATCH / MULTI compare-and-set on the stored state): two workers tripping together advance one stage, not two.

FAIL SAFE.  When the brake state cannot be read (Redis unreachable since start, or not read for SHARED_STALE_S)
free users are routed to today's chain (is_open() is True) and the admin card says "brake state unavailable";
a restart during an outage can therefore never silently re-enable a model that is held off.

Nothing blocks a request: routing reads in-process state only (refreshed from Redis in the background), writes
run on a worker thread, every failure is swallowed.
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

FREE_WINDOW_N = 60                 # most recent free-model answers examined
CONTROL_WINDOW_N = 300             # most recent control answers examined
WINDOW_MAX_S = 604800              # ... and never older than 7 days (20 answers a day still fill a window in 1.5 days)
MIN_SAMPLE = 30                    # free-model answers (counted) before any check may fire
MIN_CONTROL_SAMPLE = 30            # control (or stored baseline) answers before the relative check may run
CONFIDENCE_Z = 2.326               # one-sided 99% on the first look
CONFIRM_Z = 2.054                  # one-sided 98% on the fresh confirmation sample
CONFIRM_TIMEOUT_S = 604800         # a confirmation not completed in 7 days is dropped
GAP_MARGIN = 0.05                  # observed failure-rate gap that matters, absolute (5 percentage points)
ERROR_RATE_MAX = 0.10              # hard-error rate of the free model
ABS_PASS_FLOOR = 0.85              # absolute pass-rate floor when no relative check is possible
COOLOFF_STAGES_S = (1800, 7200, 21600)     # 30 min, 2 h, 6 h; the next trip stays off until an operator re-enables
HEALTHY_RESET_S = 86400            # no trip for this long after a cool-off: the trip count starts again
REFRESH_S = 10.0                   # how often routing re-reads the shared state
SHARED_STALE_S = 1800              # state not read from Redis for this long: treated as unavailable (fail safe)
BASELINE_MAX_AGE_S = 30 * 86400    # a stored pre-rollout baseline older than this is stale: the absolute floor applies
BASELINE_MIN_N = 100               # ... and so is one built from fewer answers
HELD_ACTION = "ai.free_brake_held"         # admin_audit_log marker written when the brake goes permanent
RESET_ACTION = "ai.free_brake_reset"       # written by the operator reset endpoint; a later reset ends the hold
MARKER_ACTOR = 0                           # system actor of the marker rows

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
            "permanent": False, "fingerprint": None, "shared_at": None, "relative_skipped": None,
            "control_events": 0, "pending_at": None, "baseline_stale": False}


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


def reset_for_tests(readable: bool = True) -> None:
    """Clear everything.  ``readable=False`` leaves the brake state "unavailable" (as at a restart with Redis down)."""
    with _lock:
        for d in _events.values():
            d.clear()
        _state.clear()
        _state.update(_fresh_state())
        _baseline.clear()
        if readable:
            _state["shared_at"] = _FOREVER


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
                c.zremrangebyscore(key, 0, now - WINDOW_MAX_S)
                c.expire(key, WINDOW_MAX_S * 2)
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


def _read_events(bucket: str, now: float, since: float = 0.0, last_n: Optional[int] = None) -> List[Tuple[float, str]]:
    """(ts, flags) of one bucket since max(now - WINDOW_MAX_S, since), oldest first, optionally the last N."""
    lo = max(now - WINDOW_MAX_S, since)
    rows: Optional[List[Tuple[float, str]]] = None
    try:
        c = _client()
        if c is not None:
            raw = c.zrangebyscore(_KEY_EV.format(bucket=bucket), lo, "+inf", withscores=True)
            rows = sorted(((float(sc), (m.decode() if isinstance(m, bytes) else m).split("|", 1)[-1]) for m, sc in raw))
    except Exception:  # noqa: BLE001
        rows = None
    if rows is None:
        with _lock:
            rows = []
            for ts, f in reversed(_events[bucket]):        # newest first: stop at the window edge or at N
                if ts < lo or (last_n and len(rows) >= last_n):
                    break
                rows.append((ts, f))
            rows.reverse()
    return rows[-last_n:] if last_n else rows


def _rates(rows: List[Any]) -> Dict[str, Any]:
    flag_list = [r[1] if isinstance(r, tuple) else r for r in rows]
    counted = [f for f in flag_list if "c" in f]
    failed = [f for f in counted if "f" in f]
    return {"requests": len(flag_list), "counted": len(counted), "failures": len(failed),
            "fail_rate": (len(failed) / len(counted)) if counted else None,
            "pass_rate": (1 - len(failed) / len(counted)) if counted else None,
            "errors": sum(1 for f in flag_list if "e" in f),
            "error_rate": (sum(1 for f in flag_list if "e" in f) / len(counted)) if counted else None,
            "truncated": sum(1 for f in flag_list if "t" in f)}


def stats(now: Optional[float] = None) -> Dict[str, Any]:
    """Window stats per bucket (for the status probe / admin)."""
    now = time.time() if now is None else now
    reset = float(_state.get("reset") or 0.0)
    return {FREE: _rates(_read_events(FREE, now, reset, FREE_WINDOW_N)),
            CONTROL: _rates(_read_events(CONTROL, now, 0.0, CONTROL_WINDOW_N)),
            PAID: _rates(_read_events(PAID, now, 0.0, CONTROL_WINDOW_N))}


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


def _update_baseline(now: float) -> None:
    """Remember the free_control failure rate while the rollout is below 100 (the pre-rollout baseline)."""
    from app.services.copilot import plan_routing
    if plan_routing.rollout_pct() >= 100:
        return
    ctl = _rates(_read_events(CONTROL, now, 0.0, CONTROL_WINDOW_N))
    if ctl["counted"] < BASELINE_MIN_N:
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


def baseline_status(b: Optional[Dict[str, Any]], now: float) -> str:
    """"missing" | "stale" (too old or built from too few answers) | "ok"."""
    if not b:
        return "missing"
    if int(b.get("n") or 0) < BASELINE_MIN_N or now - float(b.get("at") or 0) > BASELINE_MAX_AGE_S:
        return "stale"
    return "ok"


def _condition(free: Dict[str, Any], rollout_pct: int, now: float, z_limit: float) -> Tuple[Optional[str], Optional[str]]:
    """(reason the free model should be braked or None, why the relative check was skipped or None).
    Every threshold counts the same answers (``counted``: site-help answers that did not fail are left out)."""
    if free["counted"] < MIN_SAMPLE:
        return None, None
    if free["error_rate"] is not None and free["error_rate"] > ERROR_RATE_MAX:
        return (f"free-model hard-error rate {free['error_rate']:.1%} > {ERROR_RATE_MAX:.0%} "
                f"over {free['requests']} answers"), None
    skipped = None
    ctl_f = ctl_n = None
    with _lock:
        _state["baseline_stale"] = False
    if rollout_pct >= 100:
        b = baseline()
        status = baseline_status(b, now)
        if status == "ok":
            ctl_f, ctl_n = round(b["fail_rate"] * b["n"]), int(b["n"])
        elif status == "stale":
            with _lock:
                _state["baseline_stale"] = True
            skipped = (f"relative check skipped: baseline stale (n={int(b.get('n') or 0)}, "
                       f"{(now - float(b.get('at') or 0)) / 86400:.0f} days old); the absolute floor applies")
        else:
            skipped = "relative check skipped: rollout is 100 and no stored pre-rollout baseline"
    else:
        ctl = _rates(_read_events(CONTROL, now, 0.0, CONTROL_WINDOW_N))
        if ctl["counted"] >= MIN_CONTROL_SAMPLE:
            ctl_f, ctl_n = ctl["failures"], ctl["counted"]
        else:
            skipped = f"relative check skipped: control n={ctl['counted']}"
    if ctl_n:
        z = one_sided_z(free["failures"], free["counted"], ctl_f, ctl_n)
        gap = free["fail_rate"] - ctl_f / ctl_n
        if z is not None and z > z_limit and gap >= GAP_MARGIN:
            return (f"free-model failure rate {free['fail_rate']:.1%} vs control {ctl_f / ctl_n:.1%} "
                    f"(gap {gap:.1%}, z={z:.2f} > {z_limit}, n={free['counted']} vs {ctl_n})"), None
        return None, None
    if free["pass_rate"] < ABS_PASS_FLOOR:
        return (f"free-model pass rate {free['pass_rate']:.1%} below the absolute floor {ABS_PASS_FLOOR:.0%} "
                f"over {free['counted']} answers ({skipped})"), skipped
    return None, skipped


def evaluate(now: Optional[float] = None, rollout_pct: Optional[int] = None) -> Optional[str]:
    """Check the condition (and its confirmation).  Returns the reason when the brake trips."""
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
    reset = float(_state.get("reset") or 0.0)
    pending = _state.get("pending_at")
    if pending is not None and now - float(pending) > CONFIRM_TIMEOUT_S:
        with _lock:
            _state["pending_at"] = None
        pending = None
    if pending is None:
        free = _rates(_read_events(FREE, now, reset, FREE_WINDOW_N))
        if free["counted"] < MIN_SAMPLE:
            return None
        reason, skipped = _condition(free, rollout_pct, now, CONFIDENCE_Z)
        with _lock:
            _state["relative_skipped"] = skipped
            if reason:
                _state["pending_at"] = now            # start a confirmation on fresh answers
        return None
    fresh_rows = [r for r in _read_events(FREE, now, max(reset, float(pending))) if r[0] > float(pending)]
    fresh = _rates(fresh_rows[-FREE_WINDOW_N:])
    if fresh["counted"] < MIN_SAMPLE:
        return None
    reason, skipped = _condition(fresh, rollout_pct, now, CONFIRM_Z)
    with _lock:
        _state["pending_at"] = None
        _state["relative_skipped"] = skipped
    if reason:
        trip("confirmed on a fresh sample: " + reason, now)
        return reason
    return None


# ── trip / cool-off ──────────────────────────────────────────────────────────
def _maybe_reset_trips(now: float) -> None:
    with _lock:
        if (_state["trips"] and not _state["permanent"] and _state["until"] <= now
                and _state["at"] and now - float(_state["at"]) > HEALTHY_RESET_S):
            _state["trips"] = 0


def cooloff_for(trips: int) -> float:
    """Seconds off for the Nth trip (1-based); infinity from the trip after the last stage."""
    return float(COOLOFF_STAGES_S[trips - 1]) if 1 <= trips <= len(COOLOFF_STAGES_S) else _FOREVER


def _encode(st: Dict[str, Any]) -> str:
    d = {k: st.get(k) for k in ("until", "reason", "at", "trips", "permanent", "fingerprint", "reset")}
    if d["until"] == _FOREVER:
        d["until"] = "inf"
    return json.dumps(d)


def _decode(raw: Any) -> Dict[str, Any]:
    d = json.loads(raw) if raw else {}
    until = d.get("until")
    return {"until": _FOREVER if until == "inf" else float(until or 0), "reason": d.get("reason"), "at": d.get("at"),
            "trips": int(d.get("trips") or 0), "permanent": bool(d.get("permanent")),
            "fingerprint": d.get("fingerprint"), "reset": float(d.get("reset") or 0)}


def _advance(prev: Dict[str, Any], reason: str, now: float) -> Dict[str, Any]:
    """The state after one more trip (healthy-day reset applied first)."""
    trips = int(prev.get("trips") or 0)
    if (trips and not prev.get("permanent") and prev.get("at") and float(prev.get("until") or 0) <= now
            and now - float(prev["at"]) > HEALTHY_RESET_S):
        trips = 0
    trips += 1
    off = cooloff_for(trips)
    return {"until": now + off if off != _FOREVER else _FOREVER, "reason": reason, "at": now, "trips": trips,
            "permanent": off == _FOREVER, "fingerprint": _settings_fingerprint(), "reset": now}


def _shared_trip(reason: str, now: float) -> Optional[Tuple[Dict[str, Any], bool]]:
    """Atomic trip in Redis: WATCH the state key, and write the advanced state only if nobody changed it
    meanwhile (a concurrent trip is seen as 'already open': no second stage).  None = Redis unusable."""
    c = _client()
    if c is None:
        return None
    try:
        from redis.exceptions import WatchError
    except Exception:  # noqa: BLE001
        WatchError = ()                                  # type: ignore[assignment]
    for _ in range(6):
        try:
            with c.pipeline() as p:
                p.watch(_KEY_STATE)
                cur = _decode(p.get(_KEY_STATE))
                if cur["until"] > now:                   # another worker already tripped: adopt, do not advance
                    p.unwatch()
                    return cur, False
                new = _advance(cur, reason, now)
                p.multi()
                p.set(_KEY_STATE, _encode(new))
                p.execute()
                return new, True
        except WatchError:
            continue
        except Exception:  # noqa: BLE001
            return None
    return None


def trip(reason: str, now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    with _lock:
        if _effective_until() > now:
            return                                       # already open: one trip, one warning
        prev = {k: _state.get(k) for k in ("until", "reason", "at", "trips", "permanent")}
    shared = _shared_trip(reason, now)
    if shared is not None:
        new, advanced = shared
        with _lock:
            _state.update(new)
            _state.update(refreshed=now, shared_at=now, pending_at=None)
            _events[FREE].clear()
        try:
            c = _client()
            if c is not None and advanced:
                c.delete(_KEY_EV.format(bucket=FREE))
        except Exception:  # noqa: BLE001
            pass
    else:
        new = _advance(prev, reason, now)
        advanced = True
        with _lock:
            _state.update(new)
            _state.update(refreshed=now, pending_at=None)
            _events[FREE].clear()
    if not advanced:
        return
    off = cooloff_for(new["trips"])
    if off == _FOREVER:
        _run(lambda: _write_marker(new, reason))
        logger.warning("copilot free-model brake OPEN until an operator resets it (trip %d): %s", new["trips"], reason)
    else:
        logger.warning("copilot free-model brake OPEN for %d min (trip %d of %d stages): %s",
                       int(off // 60), new["trips"], len(COOLOFF_STAGES_S), reason)


class BrakeStoreError(RuntimeError):
    """The brake's shared store (Redis) could not be written; nothing was changed."""


def operator_reset(now: Optional[float] = None) -> Dict[str, Any]:
    """Operator re-enable (admin endpoint): clears the trip count and any hold, in Redis and in this process.
    Other workers pick it up at their next refresh (REFRESH_S).  If Redis cannot be written nothing is changed
    and BrakeStoreError is raised: a reset that only this process knows about would be lost at the next restart."""
    now = time.time() if now is None else now
    cleared = {"until": 0.0, "reason": None, "at": None, "trips": 0, "permanent": False,
               "fingerprint": _settings_fingerprint(), "reset": now}
    c = _client()
    if c is None:
        raise BrakeStoreError("the brake store (Redis) is not available")
    try:
        c.set(_KEY_STATE, _encode(cleared))
        c.delete(_KEY_EV.format(bucket=FREE))
    except Exception as exc:  # noqa: BLE001
        raise BrakeStoreError(f"the brake store (Redis) could not be written ({type(exc).__name__})") from exc
    with _lock:
        _state.update(cleared)
        _state.update(pending_at=None, refreshed=0.0, shared_at=now)
        _events[FREE].clear()
    logger.warning("copilot free-model brake reset by an operator")
    return state()


def _write_marker(new: Dict[str, Any], reason: str) -> None:
    """Durable second record of a permanent hold: an append-only admin_audit_log row (worker thread only)."""
    try:
        from app.db import database
        from app.models.admin import AdminAuditLog
        if database.SessionLocal is None:
            return
        db = database.SessionLocal()
        try:
            db.add(AdminAuditLog(actor_user_id=MARKER_ACTOR, action=HELD_ACTION, target_type="free_model_brake",
                                 reason=(reason or "")[:2000],
                                 details={"trips": new.get("trips"), "fingerprint": new.get("fingerprint"),
                                          "at": new.get("at")}))
            db.commit()
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("free-model brake: could not write the durable hold marker (%s)", type(exc).__name__)


def _restore_from_marker() -> bool:
    """The Redis state key is absent.  If the audit log says the brake went permanent and no operator reset came
    after it, restore the hold (and write it back to Redis).  Worker thread only, never on the request path."""
    try:
        from app.db import database
        from app.models.admin import AdminAuditLog
        if database.SessionLocal is None:
            return False
        db = database.SessionLocal()
        try:
            row = (db.query(AdminAuditLog).filter(AdminAuditLog.action.in_((HELD_ACTION, RESET_ACTION)))
                   .order_by(AdminAuditLog.id.desc()).first())
            if row is None or row.action != HELD_ACTION:
                return False
            d = row.details or {}
            reason = row.reason
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("free-model brake: could not read the durable hold marker (%s)", type(exc).__name__)
        return False
    with _lock:
        _state.update(until=_FOREVER, reason=reason, at=d.get("at"), trips=int(d.get("trips") or len(COOLOFF_STAGES_S) + 1),
                      permanent=True, fingerprint=d.get("fingerprint"))
        snap = dict(_state)
    try:
        c = _client()
        if c is not None:
            c.set(_KEY_STATE, _encode(snap))
    except Exception:  # noqa: BLE001
        pass
    logger.warning("copilot free-model brake: hold restored from the audit log (state key was missing)")
    return True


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
            _state["shared_at"] = time.time()
            if raw:
                d = _decode(raw)
                _state.update(until=d["until"], reason=d["reason"], at=d["at"], trips=d["trips"],
                              permanent=d["permanent"], fingerprint=d["fingerprint"],
                              reset=max(float(_state.get("reset") or 0), d["reset"]))
        if not raw:                                      # key absent: ask the durable marker before reading "armed"
            if not _restore_from_marker():
                with _lock:
                    _state.update(until=0.0, trips=0, permanent=False)
        braw = c.get(_KEY_BASE)
        if braw:
            with _lock:
                _baseline.update(json.loads(braw))
    except Exception:  # noqa: BLE001
        pass


def _readable(now: float) -> bool:
    sa = _state.get("shared_at")
    return sa is not None and now - float(sa) < SHARED_STALE_S


def is_open() -> bool:
    """True when free users must NOT be routed to the free model: a cool-off runs, OR the brake state cannot be
    read (fail safe).  In-process read; a background refresh pulls the shared state every REFRESH_S."""
    now = time.time()
    with _lock:
        stale = now - float(_state["refreshed"]) > REFRESH_S
        if stale:
            _state["refreshed"] = now
        until = _effective_until()
        readable = _readable(now)
    if stale:
        _run(_refresh_from_shared)
    return until > now or not readable


def state() -> Dict[str, Any]:
    """Brake state for the status probe and the admin card (in-process; no Redis read)."""
    now = time.time()
    with _lock:
        until = _effective_until()
        reason, at, trips = _state["reason"], _state["at"], int(_state["trips"])
        permanent, skipped = bool(_state["permanent"]), _state["relative_skipped"]
        readable, pending = _readable(now), _state.get("pending_at")
    cooling = until > now
    stage = min(trips, len(COOLOFF_STAGES_S) + 1)
    return {"open": cooling or not readable, "cooling_off": cooling, "available": readable,
            "until": until if cooling and until != _FOREVER else None,
            "seconds_left": int(until - now) if cooling and until != _FOREVER else 0,
            "permanent": permanent and cooling,
            "reason": (reason if cooling else None) or (None if readable else "brake state unavailable"),
            "last_tripped_at": at, "trips": trips, "stage": stage,
            "stage_known": readable, "confirming": pending is not None,
            "relative_skipped": skipped, "baseline_stale": bool(_state.get("baseline_stale")),
            "baseline": ({"n": _baseline.get("n"), "at": _baseline.get("at")} if _baseline else None),
            "free_window_n": FREE_WINDOW_N, "min_sample": MIN_SAMPLE, "min_control_sample": MIN_CONTROL_SAMPLE,
            "gap_margin": GAP_MARGIN, "confidence_z": CONFIDENCE_Z, "confirm_z": CONFIRM_Z,
            "abs_pass_floor": ABS_PASS_FLOOR, "error_rate_max": ERROR_RATE_MAX,
            "cooloff_stages_s": list(COOLOFF_STAGES_S)}
