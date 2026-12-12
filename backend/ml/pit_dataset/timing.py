"""One timestamp format for every "when was this knowable" comparison.

All timing checks in the dataset compare ISO-8601 UTC strings of the form
``YYYY-MM-DDTHH:MM:SS+00:00`` (fixed width, so string order is time order, which
is what ``ml.governance.adapters.timing_audit`` relies on).

* ``session_close(d)``    the regular close of session ``d`` on the pipeline's
                          trading calendar (13:00 ET on an early close)
* ``pre_open(d)``         09:30 ET on ``d``: the cutoff of the SEC-filing features
                          (``ml.pit_features.decision_cutoff``)
* ``date_knowledge(d)``   a fact whose knowledge time is recorded as a DATE only
                          (a corporate action's ``known_at``, an identifier
                          mapping's ``known_at``): the close of ``d`` when it is
                          a session, 16:00 ET otherwise

``date_knowledge`` encodes the convention of the predictive view this package
reads (``known_at <= cutoff`` is visible at the cutoff): a fact dated on the
signal date counts as known by that day's close. A fact that in truth arrived
after the close but carries that day's date is indistinguishable here; the
store's dates are only as fine as a day.
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
PRE_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
ISO_FORMAT = "%Y-%m-%dT%H:%M:%S+00:00"

CUTOFF_SESSION_CLOSE = "session_close"
CUTOFF_PRE_OPEN = "pre_open_0930_et"


def _utc(d: date, t: time) -> datetime:
    return datetime(d.year, d.month, d.day, t.hour, t.minute, t.second, tzinfo=EASTERN).astimezone(timezone.utc)


def session_close(calendar: Any, d: date) -> datetime:
    close = calendar.close_time(d)
    if close is None:
        raise ValueError(f"{d} is not a trading session")
    return _utc(d, close)


def pre_open(d: date) -> datetime:
    return _utc(d, PRE_OPEN)


def date_knowledge(calendar: Any, d: date) -> datetime:
    return _utc(d, calendar.close_time(d) or REGULAR_CLOSE)


def cutoff_time(calendar: Any, signal_date: date, kind: str) -> datetime:
    if kind == CUTOFF_SESSION_CLOSE:
        return session_close(calendar, signal_date)
    if kind == CUTOFF_PRE_OPEN:
        return pre_open(signal_date)
    raise ValueError(f"unknown cutoff kind {kind!r}")


def iso(ts: Optional[datetime]) -> Optional[str]:
    """UTC ISO string in the one fixed format, or None."""
    if ts is None:
        return None
    if ts.tzinfo is None:
        raise ValueError("a knowledge time must be timezone-aware")
    return ts.astimezone(timezone.utc).strftime(ISO_FORMAT)


__all__ = ["CUTOFF_PRE_OPEN", "CUTOFF_SESSION_CLOSE", "EASTERN", "ISO_FORMAT", "cutoff_time", "date_knowledge",
           "iso", "pre_open", "session_close"]
