"""US equity trading sessions for the offline pipeline.

Built on the rule-based calendar the app already has
(``app.services.market_calendar``: weekends and the regular NYSE holidays; it
imports only the standard library), plus the full-day closures that follow no
rule. The web calendar is not changed.

``SPECIAL_CLOSURES`` covers the period Alpaca serves (bars start 2016-01-04).
The dates are from general knowledge, not from a fetched exchange notice; the
measured SQ bars (37 sessions 2024-11-22..2025-01-17, none on 2025-01-09)
agree with the 2025 entry. A closure missing from this set shows up as a
"missing session" in a coverage check, never as silently accepted data.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Dict, List

from app.services import market_calendar as _mc

SPECIAL_CLOSURES: Dict[date, str] = {
    date(2018, 12, 5): "National day of mourning (George H. W. Bush)",
    date(2025, 1, 9): "National day of mourning (Jimmy Carter)",
}


class TradingCalendar:
    """Full trading sessions. A subclass or a stand-in with the same four methods can be injected."""

    def is_session(self, d: date) -> bool:
        return _mc.is_trading_day(d) and d not in SPECIAL_CLOSURES

    def next_session(self, d: date) -> date:
        """First session strictly after ``d``."""
        d += timedelta(days=1)
        while not self.is_session(d):
            d += timedelta(days=1)
        return d

    def prev_session(self, d: date) -> date:
        """Last session strictly before ``d``."""
        d -= timedelta(days=1)
        while not self.is_session(d):
            d -= timedelta(days=1)
        return d

    def sessions(self, start: date, end: date) -> List[date]:
        """Sessions in [start, end], oldest first."""
        out, d = [], start
        while d <= end:
            if self.is_session(d):
                out.append(d)
            d += timedelta(days=1)
        return out

    def on_or_after(self, d: date) -> date:
        return d if self.is_session(d) else self.next_session(d)

    def shift(self, d: date, n: int) -> date:
        """The session ``n`` sessions after (n > 0) or before (n < 0) session-or-date ``d``."""
        for _ in range(abs(n)):
            d = self.next_session(d) if n > 0 else self.prev_session(d)
        return d
