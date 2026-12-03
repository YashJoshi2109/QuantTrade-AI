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
          "input_tokens", "output_tokens", "cost_usd", "postcheck_ok", "cache_status", "refusal", "error")
# Written only while plan-aware routing is on (COPILOT_FREE_MODEL set); absent otherwise, so the event is
# exactly what main writes.  The sink drops them and retries once if the table does not have the columns yet.
PLAN_FIELDS = ("plan_bucket", "fallback_used", "truncated")
_warned_missing_columns = False


def _missing_plan_column(exc: BaseException) -> bool:
    """Is this "the plan columns do not exist (yet)"?  PostgreSQL first, by exception class / SQLSTATE 42703
    (psycopg UndefinedColumn, wrapped by SQLAlchemy in ProgrammingError.orig); the message is only the fallback
    (SQLite: "no such column" / "has no column named")."""
    orig = getattr(exc, "orig", None) or exc
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if code == "42703" or type(orig).__name__ == "UndefinedColumn":
        return True
    m = str(exc).lower()
    return any(k in m for k in PLAN_FIELDS) and any(
        t in m for t in ("no such column", "does not exist", "undefined", "unknown column", "has no column"))


def _default_sink(event: Dict[str, Any]) -> None:
    if os.getenv("COPILOT_ROUTE_LOG", "1").lower() in ("0", "false", "no"):
        return

    def _write():
        global _warned_missing_columns
        try:
            from app.db.database import SessionLocal
            from app.models.copilot_route_event import CopilotRouteEvent
            if SessionLocal is None:
                return
            ev = dict(event)
            for attempt in (1, 2):
                db = SessionLocal()
                try:
                    # Core insert of exactly these keys (an ORM object would also INSERT the columns that may not exist)
                    db.execute(CopilotRouteEvent.__table__.insert().values(**ev))
                    db.commit()
                    return
                except Exception as exc:  # noqa: BLE001
                    db.rollback()
                    if attempt == 1 and _missing_plan_column(exc) and any(k in ev for k in PLAN_FIELDS):
                        if not _warned_missing_columns:
                            _warned_missing_columns = True
                            logger.warning("copilot_route_events has no %s columns yet (startup hook pending or "
                                           "failed); writing route events without them", "/".join(PLAN_FIELDS))
                        ev = {k: v for k, v in ev.items() if k not in PLAN_FIELDS}
                        continue
                    raise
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
    }
    out = {k: ev[k] for k in FIELDS}
    if trace.get("plan_bucket"):
        out.update(plan_bucket=trace["plan_bucket"], fallback_used=bool(trace.get("fallback")),
                   truncated=bool(trace.get("truncated")))
    return out


def record(route, trace: Dict[str, Any], **kw: Any) -> Optional[Dict[str, Any]]:
    try:
        ev = build_event(route, trace, **kw)
        _sink(ev)
        return ev
    except Exception as exc:  # noqa: BLE001
        logger.debug("copilot route log skipped: %s", exc)
        return None
