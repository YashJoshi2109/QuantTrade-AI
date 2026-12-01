"""Per-ticker single flight for EDGAR statement syncs, shared by the research page
(``app.api.research._sync_once``) and the scheduled refresh job
(``app.services.statement_refresh``). A sync deletes and re-inserts a company's
``financial_statements`` rows, so two at once on one ticker would collide on the
unique constraint; both paths take the same lock."""
from __future__ import annotations

import threading
from typing import Any, Callable, Dict, Optional

SYNC_FRESH_S = 600.0
_guard = threading.Lock()
_locks: Dict[str, threading.Lock] = {}
ok_at: Dict[str, float] = {}      # ticker -> monotonic time of the last successful sync


def sync_lock(ticker: str) -> threading.Lock:
    with _guard:
        return _locks.setdefault(ticker.upper(), threading.Lock())


def run_exclusive(ticker: str, fn: Callable[[], Any], wait: float = 0.0) -> Optional[Any]:
    """Run ``fn`` holding the ticker's lock; None when it could not be taken within ``wait``."""
    lock = sync_lock(ticker)
    acquired = lock.acquire(timeout=wait) if wait > 0 else lock.acquire(blocking=False)
    if not acquired:
        return None
    try:
        return fn()
    finally:
        lock.release()
