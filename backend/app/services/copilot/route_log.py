"""Route decision log -> copilot_route_events (one row per request).

Written off the request path (thread pool), never raises.  Tests replace the
sink with set_sink(list.append).  COPILOT_ROUTE_LOG=0 disables writes.
"""
from __future__ import annotations

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="copilot-route-log")
FIELDS = ("user_id", "conversation_id", "request_id", "lane", "tier", "model", "provider", "reason", "latency_ms",
          "input_tokens", "output_tokens", "cost_usd", "postcheck_ok", "cache_status", "refusal", "error",
          "plan_bucket", "fallback_used")


def _default_sink(event: Dict[str, Any]) -> None:
    if os.getenv("COPILOT_ROUTE_LOG", "1").lower() in ("0", "false", "no"):
        return

    def _write():
        try:
            from app.db.database import SessionLocal
            from app.models.copilot_route_event import CopilotRouteEvent
            if SessionLocal is None:
                return
            db = SessionLocal()
            try:
                db.add(CopilotRouteEvent(**event))
                db.commit()
            finally:
                db.close()
        except Exception as exc:  # noqa: BLE001
            logger.debug("copilot route log write failed: %s", exc)

    _pool.submit(_write)


_sink: Callable[[Dict[str, Any]], None] = _default_sink


def set_sink(fn: Optional[Callable[[Dict[str, Any]], None]]) -> None:
    global _sink
    _sink = fn or _default_sink


def build_event(route, trace: Dict[str, Any], *, model: Optional[str] = None, provider: Optional[str] = None,
                postcheck_ok: Optional[bool] = None, refusal: Optional[str] = None,
                error: Optional[str] = None, cache_status: str = "none") -> Dict[str, Any]:
    usage = trace.get("usage") or {}
    tin = int(usage.get("input_tokens") or 0)
    tout = int(usage.get("output_tokens") or 0)
    cost = None
    if model and (tin or tout or usage.get("cache_read_tokens") or usage.get("cache_write_tokens")):
        try:
            from app.services import ai_guard
            cost = round(ai_guard.estimate_cost(model, tin, tout,
                                                cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
                                                cache_write_tokens=int(usage.get("cache_write_tokens") or 0)), 6)
        except Exception:  # noqa: BLE001
            cost = None
    ev = {
        "user_id": trace.get("user_id"), "conversation_id": trace.get("conversation_id"),
        "request_id": trace.get("request_id"), "lane": route.lane, "tier": route.model_tier,
        "model": model, "provider": provider,
        "reason": "; ".join([route.reason, *route.adjustments])[:200],
        "latency_ms": (trace.get("stages_ms") or {}).get("total"),
        "input_tokens": tin, "output_tokens": tout, "cost_usd": cost, "postcheck_ok": postcheck_ok,
        "cache_status": cache_status, "refusal": refusal, "error": (error or None) and str(error)[:64],
        # plan-aware routing (copilot/plan_routing.py): paid | free_model | free_control, None when not routed by plan
        "plan_bucket": trace.get("plan_bucket"),
        "fallback_used": bool(trace["fallback"]) if trace.get("plan_bucket") else None,
    }
    return {k: ev[k] for k in FIELDS}


def record(route, trace: Dict[str, Any], **kw: Any) -> Optional[Dict[str, Any]]:
    try:
        ev = build_event(route, trace, **kw)
        _sink(ev)
        return ev
    except Exception as exc:  # noqa: BLE001
        logger.debug("copilot route log skipped: %s", exc)
        return None
