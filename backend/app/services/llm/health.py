"""In-process outcome stats for the LLM provider layer and the health
snapshot the status page shows.  Never makes a model call; holds no prompt
text or user data (model ids, outcome kinds, latencies, token counts only)."""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

_lock = threading.Lock()
_recent: Deque[Tuple[float, str, str, str]] = deque(maxlen=50)   # (ts, provider, model, outcome)
_per_model: Dict[str, Dict[str, Any]] = {}


def record(provider: str, model: str, outcome: str, latency_ms: Optional[int] = None) -> None:
    now = time.time()
    with _lock:
        _recent.append((now, provider, model, outcome))
        m = _per_model.setdefault(model, {"provider": provider, "counts": {}, "last_outcome": None,
                                          "last_at": None, "last_ok_at": None, "last_latency_ms": None})
        m["counts"][outcome] = m["counts"].get(outcome, 0) + 1
        m["last_outcome"], m["last_at"] = outcome, now
        if outcome == "ok":
            m["last_ok_at"] = now
            m["last_latency_ms"] = latency_ms


def reset() -> None:
    with _lock:
        _recent.clear()
        _per_model.clear()


def recent(provider: Optional[str] = None) -> List[Tuple[float, str, str, str]]:
    with _lock:
        return [r for r in _recent if provider is None or r[1] == provider]


def snapshot() -> Dict[str, Any]:
    """Configuration + breaker + outcome view for the status page / admin."""
    from app.config import llm_settings
    from app.services.llm import bedrock, anthropic_direct
    from app.services.llm.breaker import breaker
    s = llm_settings()
    try:
        creds = bedrock.credentials_available() if s.bedrock_enabled else False
    except Exception:  # noqa: BLE001
        creds = False
    tiers = {}
    for tier, models in s.tier_models.items():
        rows = []
        for mid in models:
            for m in (mid, bedrock.global_variant(mid) if s.global_fallback else None):
                if m:
                    rows.append({"model": m, "breaker": breaker.state(m)})
        tiers[tier] = rows
    with _lock:
        per_model = {k: {**v, "counts": dict(v["counts"])} for k, v in _per_model.items()}
        rec = list(_recent)
    bed = [r for r in rec if r[1] == "bedrock"]
    return {
        "bedrock_enabled": s.bedrock_enabled,
        "aws_credentials": creds,
        "region": s.region,
        "anthropic_fallback": s.anthropic_fallback and anthropic_direct.configured(),
        "tiers": tiers,
        "breakers": breaker.snapshot(),
        "models": per_model,
        "recent_bedrock_outcomes": [r[3] for r in bed[-10:]],
        "disabled_features": list(s.disabled_features),
    }


def _off_reason() -> str:
    """Which single flag turned Bedrock off (see config.llm_settings: enabled and not PREFER_OPENAI)."""
    from app.config import _llm_flag
    if _llm_flag("PREFER_OPENAI", False):
        enabled = _llm_flag("LLM_BEDROCK_ENABLED", False)
        return ("Bedrock is switched off: PREFER_OPENAI=1 is set (emergency switch), which overrides "
                f"LLM_BEDROCK_ENABLED={'1' if enabled else '0'}")
    return "Bedrock is switched off: LLM_BEDROCK_ENABLED is off"


def status() -> Tuple[str, str, Dict[str, Any]]:
    """(status, detail, meta) with status in ok | degraded | down | not_configured."""
    snap = snapshot()
    if not snap["bedrock_enabled"]:
        return "not_configured", _off_reason(), snap
    if not snap["aws_credentials"]:
        return "not_configured", "No AWS credentials resolvable for Bedrock", snap
    rows = [r for t in snap["tiers"].values() for r in t]
    open_ = sorted({r["model"] for r in rows if r["breaker"] == "open"})
    outcomes = snap["recent_bedrock_outcomes"]
    if rows and len(open_) == len({r["model"] for r in rows}):
        return "down", "Every configured Bedrock model is skipped by the circuit breaker", snap
    if len(outcomes) >= 3 and not any(o == "ok" for o in outcomes[-3:]):
        return "down", f"The last 3 Bedrock calls failed ({outcomes[-1]})", snap
    if open_:
        return "degraded", f"{len(open_)} model(s) skipped by the circuit breaker", snap
    if any(o in ("throttled", "quota_day") for o in outcomes):
        return "degraded", "Recent Bedrock throttling", snap
    if not outcomes:
        return "ok", "No Bedrock calls yet in this process", snap
    return "ok", "Bedrock calls succeeding", snap
