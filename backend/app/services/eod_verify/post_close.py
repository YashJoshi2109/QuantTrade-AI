"""Post-close pipeline: ingest held tickers' session bars, then snapshot.

Scheduler (app.main), all UTC, Mon-Fri, ticking every 5 minutes 17:00-23:55:

  eod_bar_ingest             once ``close + 5 min`` has passed (16:00 ET, 13:00
                             ET on early-close days, so 20:05 / 21:05 UTC in
                             summer / winter and 18:05 UTC on 2026-11-27):
                             fetch today's bar for every HELD ticker that has
                             none (existing DataFetcher, same budget/delay
                             knobs as the verification), then run the daily
                             portfolio snapshot straight away, so it marks
                             holdings at the stored session close.
  portfolio_daily_snapshots  fallback: once ``close + 30 min`` has passed, run
                             the snapshot if the ingest chain has not (ingest
                             crashed or is still running past the deadline).
  eod_verification           22:15 UTC (runner.py) also covers the universe.

Ticks no-op on NYSE holidays/weekends, before the due time, after the UTC day
rolls over, and once the step is done for the session (per process; a restart
repeats a step, which is safe: ingest skips stored bars, the snapshot replaces
today's row).
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional, Set

from app.services import market_calendar as mc
from app.services.eod_verify.common import env_float, env_int

logger = logging.getLogger(__name__)

INGEST_DELAY = timedelta(minutes=5)
SNAPSHOT_DEADLINE = timedelta(minutes=30)


def close_utc(d: date) -> datetime:
    """The session's close (DST- and early-close-aware) in UTC."""
    return datetime.combine(d, mc.close_time(d), tzinfo=mc.ET).astimezone(timezone.utc)


def due_session(now: datetime, delay: timedelta) -> Optional[date]:
    """Today's session when ``close + delay`` has passed (and the UTC day has not
    rolled past it), else None. None on holidays and weekends."""
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    d = mc._to_et(now).date()
    if not mc.is_trading_day(d):
        return None
    if now < close_utc(d) + delay:
        return None
    if now.astimezone(timezone.utc).date() != d:
        return None  # snapshots are keyed by UTC date: never write tomorrow's row
    return d


@dataclass
class PostCloseState:
    ingested: Set[date] = field(default_factory=set)
    snapshotted: Set[date] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)


STATE = PostCloseState()


def ingest_held_bars(db, session: date, *, fetcher=None, fetch_budget: Optional[int] = None,
                     fetch_delay_s: Optional[float] = None, sleep=time.sleep) -> Dict[str, Any]:
    """Fetch the session bar for every held, non-retired ticker that lacks one."""
    from app.services import ticker_lifecycle as tl
    from app.services.eod_verify.bars import default_fetcher, inactive_in_db, load_window
    from app.services.eod_verify.portfolios import held_tickers, load_portfolios

    fetcher = fetcher or default_fetcher
    fetch_budget = env_int("EOD_VERIFY_FETCH_MAX", 50) if fetch_budget is None else fetch_budget
    fetch_delay_s = env_float("EOD_VERIFY_FETCH_DELAY_S", 1.0) if fetch_delay_s is None else fetch_delay_s
    held = held_tickers(load_portfolios(db))
    dead = inactive_in_db(db, held)
    live = sorted(s for s in held if not tl.is_retired(s) and s not in dead)
    have = load_window(db, live, session, session)
    missing = [s for s in live if session not in have.get(s, {})]
    todo = missing[:max(0, fetch_budget)]
    fetched = 0
    for n, s in enumerate(todo):
        try:
            fetcher(db, s, session - timedelta(days=7), session)
            fetched += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("eod ingest: bar fetch failed for %s: %s", s, e)
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        if n + 1 < len(todo) and fetch_delay_s > 0:
            sleep(fetch_delay_s)
    after = load_window(db, todo, session, session) if todo else {}
    still = [s for s in missing if session not in after.get(s, {})]
    return {"session_date": session.isoformat(), "held": len(held), "missing": len(missing),
            "fetched": fetched, "still_missing": len(still), "not_attempted": len(missing) - len(todo)}


def _default_snapshot(db) -> Dict[str, Any]:
    from app.services.portfolio_history import run_daily_snapshots_sync

    return run_daily_snapshots_sync(db)


def tick_ingest(db, now: Optional[datetime] = None, *, state: PostCloseState = STATE, fetcher=None,
                snapshot_runner: Optional[Callable[[Any], Dict[str, Any]]] = None, **opts) -> Dict[str, Any]:
    """eod_bar_ingest tick: ingest held bars once per session, then snapshot."""
    now = now or datetime.now(timezone.utc)
    session = due_session(now, INGEST_DELAY)
    if session is None:
        return {"skipped": "not due"}
    with state.lock:
        if session in state.ingested:
            return {"skipped": "already ingested"}
        res: Dict[str, Any] = {"ingest": ingest_held_bars(db, session, fetcher=fetcher, **opts)}
        state.ingested.add(session)
        if session not in state.snapshotted:
            res["snapshot"] = (snapshot_runner or _default_snapshot)(db)
            state.snapshotted.add(session)
    return res


def tick_snapshot(db, now: Optional[datetime] = None, *, state: PostCloseState = STATE,
                  snapshot_runner: Optional[Callable[[Any], Dict[str, Any]]] = None) -> Dict[str, Any]:
    """portfolio_daily_snapshots tick: fallback once close + 30 min has passed."""
    now = now or datetime.now(timezone.utc)
    session = due_session(now, SNAPSHOT_DEADLINE)
    if session is None:
        return {"skipped": "not due"}
    # Blocking acquire: if the ingest chain is mid-run, wait for it, then see it is done.
    with state.lock:
        if session in state.snapshotted:
            return {"skipped": "already snapshotted"}
        res = {"snapshot": (snapshot_runner or _default_snapshot)(db),
               "note": "ingest chain had not snapshotted by close + 30 min"}
        state.snapshotted.add(session)
    return res
