"""Per-model circuit breaker for the LLM provider layer.

Two ways a model id opens:

* ``not_enabled`` (AccessDenied, "not available for this account", unknown
  model or profile id, on-demand throughput not supported): the model cannot
  work until someone changes the account, so it stays open for
  ``breaker_not_enabled_s`` (BEDROCK_BREAKER_TTL_S, default 600 s).
* ``transient`` (throttling, timeouts, 5xx): it opens after
  ``breaker_failures`` consecutive failures for ``breaker_cooldown_s``
  (default 3 failures, 60 s).  When the cooldown ends the next call is a
  half-open trial: one success closes it, one failure re-opens it.

An open breaker means the chain skips that model without a network call, so a
provider outage costs one failed round trip per model per cooldown, not one
per request.  State is in-process (thread-safe) and mirrored to the ai_guard
cache (Redis) so other workers skip the model too.  The existing
bedrock_client breaker functions delegate here.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Dict, Optional

_REDIS_PREFIX = "bedrock_down:"
_PROBE_S = 30.0   # a half-open probe that never reports back frees the slot after this


@dataclass
class _State:
    failures: int = 0
    open_until: float = 0.0
    reason: str = ""
    half_open: bool = False
    probing_until: float = 0.0   # a half-open probe is in flight until this time
    successes: int = 0
    opened_count: int = 0
    last_change: float = field(default_factory=time.time)


class CircuitBreaker:
    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._states: Dict[str, _State] = {}

    # ── queries ──────────────────────────────────────────────────────────
    def allow(self, model_id: str) -> bool:
        """True when a call to ``model_id`` may be attempted now."""
        now = self._clock()
        with self._lock:
            st = self._states.get(model_id)
            if st is not None and st.open_until:
                if st.open_until > now:
                    return False
                # cooldown over: half-open trial, one probe at a time
                st.open_until = 0.0
                st.half_open = True
                st.probing_until = now + _PROBE_S
                st.last_change = time.time()
                return True
            if st is not None and st.half_open:
                if st.probing_until > now:
                    return False
                st.probing_until = now + _PROBE_S
                return True
        if st is None or not st.open_until:
            shared = _shared_get(model_id)
            if shared:
                with self._lock:
                    s = self._states.setdefault(model_id, _State())
                    s.open_until = now + 60.0   # re-check the shared flag in a minute
                    s.reason = "shared"
                    s.last_change = time.time()
                return False
        return True

    def blocked(self, model_id: str) -> bool:
        """Read-only: would ``allow`` refuse right now?  Never takes a half-open probe slot."""
        now = self._clock()
        with self._lock:
            st = self._states.get(model_id)
            if st is not None and st.open_until > now:
                return True
            if st is not None and st.half_open and st.probing_until > now:
                return True
            if st is not None and (st.open_until or st.half_open):
                return False
        return bool(_shared_get(model_id))

    def state(self, model_id: str) -> str:
        now = self._clock()
        with self._lock:
            st = self._states.get(model_id)
            if st is None:
                return "closed"
            if st.open_until > now:
                return "open"
            return "half_open" if st.half_open else "closed"

    def snapshot(self) -> Dict[str, Dict[str, object]]:
        now = self._clock()
        with self._lock:
            return {
                mid: {
                    "state": ("open" if st.open_until > now else "half_open" if st.half_open else "closed"),
                    "reason": st.reason,
                    "failures": st.failures,
                    "reopens_in_s": max(0, round(st.open_until - now)) if st.open_until > now else 0,
                    "opened_count": st.opened_count,
                }
                for mid, st in self._states.items()
            }

    # ── updates ──────────────────────────────────────────────────────────
    def record_success(self, model_id: str) -> None:
        with self._lock:
            st = self._states.setdefault(model_id, _State())
            st.successes += 1
            st.failures = 0
            st.half_open = False
            st.probing_until = 0.0
            st.open_until = 0.0
            st.reason = ""
            st.last_change = time.time()
        _shared_clear(model_id)

    def record_failure(self, model_id: str, kind: str, *, threshold: int, cooldown_s: float,
                       not_enabled_s: float, escalate: bool = True) -> bool:
        """Count one failure.  ``kind``: not_enabled | transient.  Returns True
        when this failure opened the breaker."""
        now = self._clock()
        opened = False
        ttl = 0.0
        with self._lock:
            st = self._states.setdefault(model_id, _State())
            if kind == "not_enabled":
                ttl = not_enabled_s
            else:
                st.failures += 1
                if escalate and st.successes == 0 and st.failures >= 2:
                    # never worked and fails twice (any wording): treat as a dead quota / access
                    ttl = not_enabled_s
                elif st.half_open or st.failures >= threshold:
                    ttl = cooldown_s
            if ttl:
                opened = not (st.open_until > now)
                st.open_until = now + ttl
                st.reason = kind
                st.half_open = False
                st.probing_until = 0.0
                st.failures = 0
                st.opened_count += int(opened)
                st.last_change = time.time()
        if ttl:
            _shared_set(model_id, kind, int(ttl))
        return opened

    def force_open(self, model_id: str, ttl_s: float, reason: str = "marked") -> None:
        with self._lock:
            st = self._states.setdefault(model_id, _State())
            st.open_until = self._clock() + ttl_s
            st.reason = reason
            st.half_open = False
            st.opened_count += 1
            st.last_change = time.time()
        _shared_set(model_id, reason, int(ttl_s))

    def reset(self) -> None:
        with self._lock:
            known = list(self._states)
            self._states.clear()
        for mid in known:
            _shared_clear(mid)


# ── shared (Redis via ai_guard cache) ───────────────────────────────────────
# The value carries its own expiry ("reason|epoch") because ai_guard.cache_get
# memoizes Redis hits in process memory for up to an hour; without the epoch a
# 60-second throttle cooldown read by another worker would last an hour there.
def _shared_get(model_id: str) -> Optional[str]:
    try:
        from app.services import ai_guard
        raw = ai_guard.cache_get(_REDIS_PREFIX + model_id)
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    reason, _, until = str(raw).rpartition("|")
    try:
        if float(until) <= time.time():
            return None
    except ValueError:
        return None
    return reason or "down"


def _shared_set(model_id: str, reason: str, ttl: int) -> None:
    try:
        from app.services import ai_guard
        ai_guard.cache_set(_REDIS_PREFIX + model_id, f"{reason[:60]}|{time.time() + ttl:.0f}", max(1, ttl))
    except Exception:  # noqa: BLE001
        pass


def _shared_clear(model_id: str) -> None:
    try:
        from app.services import ai_guard
        ai_guard.cache_set(_REDIS_PREFIX + model_id, "", 1)
    except Exception:  # noqa: BLE001
        pass


breaker = CircuitBreaker()
