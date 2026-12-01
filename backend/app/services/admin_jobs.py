"""Admin "run now" for a small allowlist of scheduled jobs.

Used to run the nightly verification / post-close bar ingest for a past session
(e.g. after a deploy, or to backfill a missed night) and to submit the AI
summary batch outside its 22:30 UTC slot.

Safety:
- Allowlist only; each job maps to one function.
- Session-dated jobs accept only NYSE trading days, not in the future and at
  most MAX_LOOKBACK_DAYS old.
- The run takes the SAME Redis lock as the scheduled job (``qt:job:<id>``,
  app/services/scheduler_guard.py), so a manual and a scheduled run never
  overlap; if the job is already running the request is refused.
- Runs in a background thread; state (running/done/failed, result or error) is
  kept in Redis for the admin console to poll. Every start is audited by the API.
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, Optional

from app.services import market_calendar as mc
from app.services.scheduler_guard import JOB_KEY, DEFAULT_JOB_TTL_MS, sync_redis_from_env

logger = logging.getLogger(__name__)

MAX_LOOKBACK_DAYS = 14
STATE_KEY = "qt:admin:jobrun:{}"
STATE_TTL_S = 7 * 24 * 3600


class JobError(ValueError):
    """Bad request for a manual job run (message is shown to the admin)."""


def _db():
    from app.db.database import SessionLocal
    return SessionLocal()


def _with_db(fn: Callable[[Any], Dict[str, Any]]) -> Dict[str, Any]:
    db = _db()
    try:
        return fn(db)
    finally:
        db.close()


def _run_verification(session: Optional[date]) -> Dict[str, Any]:
    from app.services.eod_verify.runner import run_verification
    return _with_db(lambda db: run_verification(db, session))


def _run_ingest(session: Optional[date]) -> Dict[str, Any]:
    from app.services.eod_verify.post_close import ingest_held_bars
    return _with_db(lambda db: ingest_held_bars(db, session))


def _run_briefs_submit(_session: Optional[date]) -> Dict[str, Any]:
    from app.services.stock_briefs import job_submit
    return job_submit()


def _run_briefs_collect(_session: Optional[date]) -> Dict[str, Any]:
    from app.services.stock_briefs import job_collect
    return job_collect()


def _run_statement_refresh(_session: Optional[date]) -> Dict[str, Any]:
    # one company at a time, bounded (statement_refresh.ADMIN_MAX_CHECKS / ADMIN_MAX_SYNCS / time budget);
    # press again to continue: the job picks up where its recorded state left off
    from app.services.statement_refresh import job_backfill
    return job_backfill()


#: job id (same as the APScheduler id, so the lock is shared) -> runner(session)
RUNNERS: Dict[str, Callable[[Optional[date]], Dict[str, Any]]] = {
    "eod_bar_ingest": _run_ingest,
    "eod_verification": _run_verification,
    "stock_briefs_submit": _run_briefs_submit,
    "stock_briefs_collect": _run_briefs_collect,
    "statement_refresh": _run_statement_refresh,
}
SESSION_JOBS = {"eod_bar_ingest", "eod_verification"}
LABELS = {
    "eod_bar_ingest": "Ingest end-of-day bars for held tickers",
    "eod_verification": "Verify bars and portfolio P&L",
    "stock_briefs_submit": "Submit the AI summary batch",
    "stock_briefs_collect": "Collect finished AI summaries",
    "statement_refresh": "Refresh SEC financial statements (backfill, stops after 20 minutes)",
}


def _redis():
    return sync_redis_from_env()


def _today_et() -> date:
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York")).date()


def default_session(today: Optional[date] = None) -> date:
    """Most recent completed NYSE session (today counts only if it is a trading day)."""
    today = today or _today_et()
    return today if mc.is_trading_day(today) else mc.previous_trading_day(today)


def validate(job: str, session: Optional[date], today: Optional[date] = None) -> Optional[date]:
    if job not in RUNNERS:
        raise JobError(f"Job '{job}' is not allowed")
    if job not in SESSION_JOBS:
        return None
    today = today or _today_et()
    session = session or default_session(today)
    if session > today:
        raise JobError(f"{session.isoformat()} is in the future")
    if (today - session).days > MAX_LOOKBACK_DAYS:
        raise JobError(f"{session.isoformat()} is older than {MAX_LOOKBACK_DAYS} days")
    if not mc.is_trading_day(session):
        raise JobError(f"{session.isoformat()} is not an NYSE trading day")
    return session


def _write_state(r: Any, job: str, state: Dict[str, Any]) -> None:
    if r is None:
        return
    try:
        r.set(STATE_KEY.format(job), json.dumps(state, default=str), ex=STATE_TTL_S)
    except Exception as e:  # noqa: BLE001
        logger.warning("admin job state write failed: %s", e)


def job_state(job: str) -> Optional[Dict[str, Any]]:
    r = _redis()
    if r is None:
        return None
    try:
        v = r.get(STATE_KEY.format(job))
        return json.loads(v.decode() if isinstance(v, bytes) else v) if v else None
    except Exception:  # noqa: BLE001
        return None


def start(job: str, session: Optional[date], *, today: Optional[date] = None, by: Optional[int] = None) -> Dict[str, Any]:
    """Validate, take the job lock, and run in a background thread."""
    session = validate(job, session, today)
    r = _redis()
    if r is None:
        raise JobError("Redis is unavailable, so the run cannot be locked against the scheduler; try again later")
    key, token = JOB_KEY.format(job), uuid.uuid4().hex
    if not r.set(key, token, nx=True, px=DEFAULT_JOB_TTL_MS):
        raise JobError(f"'{job}' is already running (scheduled or manual); wait for it to finish")

    state = {"job": job, "label": LABELS[job], "state": "running", "session_date": session.isoformat() if session else None,
             "started_at": datetime.now(timezone.utc).isoformat(), "by": by}
    _write_state(r, job, state)

    def run() -> None:
        try:
            result = RUNNERS[job](session)
            state.update(state="done", result=result)
        except Exception as e:  # noqa: BLE001
            logger.exception("admin job %s failed", job)
            state.update(state="failed", error=f"{type(e).__name__}: {e}")
        finally:
            state["finished_at"] = datetime.now(timezone.utc).isoformat()
            _write_state(r, job, state)
            try:
                v = r.get(key)
                if (v.decode() if isinstance(v, bytes) else v) == token:
                    r.delete(key)
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=run, name=f"admin-job-{job}", daemon=True).start()
    return state


def overview(today: Optional[date] = None) -> Dict[str, Any]:
    return {
        "default_session": default_session(today).isoformat(),
        "jobs": [{"id": j, "label": LABELS[j], "needs_session": j in SESSION_JOBS, "last": job_state(j)} for j in RUNNERS],
    }


