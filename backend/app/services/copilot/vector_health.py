"""Cached health of the Qdrant filing index, so requests never wait on a dead cluster.

The copilot's filing retrieval has two paths:

  * vector   Qdrant hybrid index (dense + BM25 sparse), built by the news-worker
             (copilot.sec_refresh).  Fast, but external: a suspended or deleted
             Qdrant Cloud cluster fails every call (prod 2026-11: TLS reset on
             every port, ``ResponseHandlingException``).
  * live     filings_rag: download the latest 10-K / 10-Q from EDGAR, parse
             sections, BM25 over section-bounded chunks.  No external index.

``available()`` answers from a process-local state that is refreshed by at
most one short probe (PROBE_TIMEOUT_S) every OK_TTL_S / DOWN_TTL_S.  Failed
searches call ``mark_down()`` so the next request skips Qdrant immediately and
goes straight to the live BM25 path.  ``state()`` is what /copilot/health and
the system status probe report.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_S = float(os.getenv("COPILOT_QDRANT_PROBE_TIMEOUT_S", "2"))
OK_TTL_S = float(os.getenv("COPILOT_QDRANT_OK_TTL_S", "60"))
DOWN_TTL_S = float(os.getenv("COPILOT_QDRANT_DOWN_TTL_S", "120"))

OK, DOWN, UNCONFIGURED, UNKNOWN = "ok", "down", "unconfigured", "unknown"
FALLBACK = "filings_rag BM25 over live EDGAR filings"

_lock = threading.Lock()
_state: Dict[str, Any] = {"status": UNKNOWN, "detail": None, "checked_at": 0.0, "chunks": None,
                          "down_since": None}


def configured() -> bool:
    """Qdrant is only used when an API key is set (Qdrant Cloud) or the vector
    path is forced on; a bare default localhost URL does not count."""
    v = os.getenv("COPILOT_FILINGS_VECTOR", "auto").lower()
    if v in ("0", "false", "off"):
        return False
    if v in ("1", "true", "on"):
        return True
    try:
        from app.config import settings
        return bool(settings.QDRANT_API_KEY)
    except Exception:
        return False


def _probe_client():
    from qdrant_client import QdrantClient
    from app.config import settings
    kw: Dict[str, Any] = {"url": settings.QDRANT_URL, "timeout": max(1, int(round(PROBE_TIMEOUT_S)))}
    if settings.QDRANT_API_KEY:
        kw["api_key"] = settings.QDRANT_API_KEY
    return QdrantClient(**kw)


def _probe() -> Dict[str, Any]:
    from app.services.copilot.sec_index import CHUNKS_COLLECTION
    t0 = time.perf_counter()
    try:
        n = _probe_client().count(CHUNKS_COLLECTION, exact=False).count
        return {"status": OK, "detail": f"{n} chunks", "chunks": n,
                "latency_ms": int((time.perf_counter() - t0) * 1000)}
    except Exception as e:  # noqa: BLE001 — any failure means "do not use the index"
        return {"status": DOWN, "detail": _describe(e), "chunks": None,
                "latency_ms": int((time.perf_counter() - t0) * 1000)}


def _describe(e: BaseException) -> str:
    """Exception class + a short, secret-free reason (no URL / key)."""
    msg = str(e)
    for marker in ("Connection reset by peer", "timed out", "Name or service not known", "Unauthorized",
                   "Forbidden", "Not found", "doesn't exist", "certificate verify failed"):
        if marker.lower() in msg.lower():
            return f"{type(e).__name__}: {marker}"
    return type(e).__name__


def _apply(res: Dict[str, Any], now: float) -> None:
    prev = _state["status"]
    _state.update(res, checked_at=now)
    if res["status"] == DOWN:
        _state["down_since"] = _state.get("down_since") or now
        if prev != DOWN:
            logger.error("copilot: Qdrant filing index unavailable (%s); filing retrieval uses %s",
                         res.get("detail"), FALLBACK)
    else:
        if prev == DOWN:
            logger.warning("copilot: Qdrant filing index recovered (%s)", res.get("detail"))
        _state["down_since"] = None


def refresh(force: bool = False) -> Dict[str, Any]:
    """Re-probe when the cached state is stale (or ``force``).  Blocking, bounded
    by PROBE_TIMEOUT_S; concurrent callers share one probe."""
    now = time.time()
    if not configured():
        with _lock:
            _state.update(status=UNCONFIGURED, detail="QDRANT_API_KEY not set", checked_at=now, chunks=None)
        return dict(_state)
    ttl = OK_TTL_S if _state["status"] == OK else DOWN_TTL_S
    if not force and _state["status"] not in (UNKNOWN, UNCONFIGURED) and now - _state["checked_at"] < ttl:
        return dict(_state)
    if not _lock.acquire(blocking=False):
        return dict(_state)              # another thread is probing: answer from the last state
    try:
        _apply(_probe(), time.time())
    finally:
        _lock.release()
    return dict(_state)


def available() -> bool:
    """True when the Qdrant leg should be tried for this request."""
    return refresh()["status"] == OK


def cached_available() -> Optional[bool]:
    """Last known state without probing (None = never checked)."""
    st = _state["status"]
    if st == UNCONFIGURED:
        return False
    return None if st == UNKNOWN else st == OK


def mark_down(exc: BaseException) -> None:
    with _lock:
        _apply({"status": DOWN, "detail": _describe(exc), "chunks": None}, time.time())


def mark_ok() -> None:
    if _state["status"] != OK:
        with _lock:
            _apply({"status": OK, "detail": _state.get("detail") if _state["status"] == OK else "search ok",
                    "chunks": _state.get("chunks")}, time.time())


def state() -> Dict[str, Any]:
    """Public, secret-free state for health endpoints."""
    st = dict(_state)
    return {"status": st["status"], "detail": st.get("detail"), "chunks": st.get("chunks"),
            "checked_at": st.get("checked_at") or None, "down_since": st.get("down_since"),
            "retrieval": "qdrant_hybrid" if st["status"] == OK else "bm25_live_edgar",
            "fallback": FALLBACK}


def reset() -> None:
    """Tests only."""
    with _lock:
        _state.update(status=UNKNOWN, detail=None, checked_at=0.0, chunks=None, down_since=None)
