"""Shared pieces of the nightly verification: tolerances, the issue record and
the NYSE session helpers (holiday- and early-close-aware via market_calendar)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

from app.models.eod_verification import CRITICAL, INFO, WARNING  # noqa: F401  (re-exported)
from app.services import market_calendar as mc

# Stored close vs the second provider (relative).
CLOSE_TOLERANCE = 0.005
# Money fields (total value, P&L, cash, realized P&L, avg cost).
USD_TOLERANCE = 0.01
# Percent fields are stored in percent: 1 basis point = 0.01 percentage points.
PCT_TOLERANCE = 0.01
# Share quantities.
QTY_TOLERANCE = 1e-6
# Sessions scanned for missing bars / split breaks.
LOOKBACK_SESSIONS = 10
# Per-kind cap on stored issue rows; the rest are summarised in one row.
MAX_ISSUES_PER_KIND = 50


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass
class Issue:
    severity: str
    kind: str
    detail: str
    ticker: Optional[str] = None
    portfolio_id: Optional[int] = None
    expected: Optional[float] = None
    actual: Optional[float] = None


def session_to_verify(now: Optional[datetime] = None) -> Optional[date]:
    """The NYSE session to verify at ``now``: today's (ET) session once it has
    closed (13:00 ET on early-close days, else 16:00 ET). None on weekends,
    holidays and before the close, so the job no-ops there."""
    et = mc._to_et(now or datetime.now(timezone.utc))
    d = et.date()
    if not mc.is_trading_day(d):
        return None
    if et.time() < mc.close_time(d):
        return None
    return d


def skip_reason(now: Optional[datetime] = None) -> str:
    et = mc._to_et(now or datetime.now(timezone.utc))
    d = et.date()
    name = mc.holiday_name(d)
    if name:
        return f"NYSE holiday ({name})"
    if d.weekday() >= 5:
        return "weekend"
    return f"session {d.isoformat()} has not closed yet"


def recent_sessions(session: date, n: int = LOOKBACK_SESSIONS) -> List[date]:
    """The ``n`` trading days ending at ``session`` (inclusive), oldest first."""
    out = [session]
    d = session
    while len(out) < n:
        d = mc.previous_trading_day(d)
        out.append(d)
    return sorted(out)


def next_trading_day(d: date) -> date:
    d += timedelta(days=1)
    while not mc.is_trading_day(d):
        d += timedelta(days=1)
    return d


def day_start(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def as_utc_date(ts) -> Optional[date]:
    if ts is None:
        return None
    if isinstance(ts, datetime):
        return (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).date()
    if isinstance(ts, date):
        return ts
    return None
