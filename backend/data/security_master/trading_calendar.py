"""The trading calendar of the offline pipeline, with a recorded source for every special day.

One calendar for the pipeline: coverage checks, rename reconciliation,
corporate-action reconciliation, snapshots and (through
``research_bridge.exchange_calendar``) the research backtest all take their
sessions from ``TradingCalendar``. The web app keeps its own
``app.services.market_calendar``, which is not changed; this module reads its
holiday rules (it imports only the standard library) and adds what follows no
rule.

What is verified, and against what (all read 2026-12-03)
-------------------------------------------------------
* ``NYSE_RULE_7_2``: the holiday list and the weekend rule (a Saturday holiday
  closes the preceding Friday, a Sunday holiday the following Monday, "unless
  unusual business conditions exist, such as the ending of a monthly or yearly
  accounting period"). SEC Release No. 34-93183, File No. SR-NYSE-2021-56,
  which also added Juneteenth and was operative on filing in October 2021, so
  the first Juneteenth closure is 2022.
* ``NYSE_HOURS_2026_2028``: the exchange's published holiday and early-close
  schedule for 2026, 2027 and 2028. Every holiday and early close of those
  three years is listed in ``PUBLISHED_HOLIDAYS`` / ``PUBLISHED_EARLY_CLOSES``
  and a test proves the rules reproduce them exactly.
* ``ICE_2018_12_01`` and ``ICE_2024_12_30``: the two unscheduled full-day
  closures, each from the exchange operator's own press release.

What is NOT verified
--------------------
* Holidays and early closes of years without a published schedule in
  ``PUBLISHED_HOLIDAYS`` (2016-2025, 2029 on) come from the rules. The rule
  text was read; the individual dates were not checked against a notice.
  ``provenance(d).verified`` is False for them.
* The 13:00 early-close rule (day after Thanksgiving, Christmas Eve, July 3)
  is not in Rule 7.2; it is confirmed only for 2026-2028.
* That ``SPECIAL_DAYS`` is complete. No official list of every unscheduled
  closure since 2016-01-04 was read (``SPECIAL_DAY_LIST_COMPLETE`` is False).
  A closure missing from it shows up as a "missing session" in a coverage
  check, never as silently accepted data.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, time, timedelta
from enum import Enum
from bisect import bisect_left, bisect_right
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

from app.services import market_calendar as _mc

CALENDAR_EPOCH = date(2016, 1, 4)          # first raw bar the vendor serves
RULESET = "nyse-rule-7.2+special-days:v1"
SPECIAL_DAY_LIST_COMPLETE = False


@dataclass(frozen=True)
class CalendarSource:
    key: str
    publisher: str
    title: str
    url: str
    read_on: date


_READ = date(2026, 12, 3)
SOURCES: Dict[str, CalendarSource] = {s.key: s for s in (
    CalendarSource(
        "NYSE_RULE_7_2", "U.S. Securities and Exchange Commission (Federal Register, 2021-10-05)",
        "Release No. 34-93183; File No. SR-NYSE-2021-56: NYSE Rule 7.2 (Holidays), adding Juneteenth",
        "https://www.govinfo.gov/content/pkg/FR-2021-10-05/html/2021-21742.htm", _READ),
    CalendarSource(
        "NYSE_HOURS_2026_2028", "New York Stock Exchange",
        "Holidays and Trading Hours: 2026, 2027 and 2028 holidays and early closes",
        "https://www.nyse.com/markets/hours-calendars", _READ),
    CalendarSource(
        "ICE_2018_12_01", "Intercontinental Exchange (press release, 2018-12-01)",
        "New York Stock Exchange to Honor President George H. W. Bush",
        "https://ir.theice.com/press/news-details/2018/"
        "New-York-Stock-Exchange-to-Honor-President-George-H-W-Bush/default.aspx", _READ),
    CalendarSource(
        "ICE_2024_12_30", "Intercontinental Exchange (press release, 2024-12-30)",
        "The New York Stock Exchange Will Close Markets on January 9 to Honor the Passing of Former "
        "President Jimmy Carter on National Day of Mourning",
        "https://ir.theice.com/press/news-details/2024/The-New-York-Stock-Exchange-Will-Close-Markets-on-"
        "January-9-to-Honor-the-Passing-of-Former-President-Jimmy-Carter-on-National-Day-of-Mourning/"
        "default.aspx", _READ),
)}


class DayKind(str, Enum):
    SESSION = "session"
    WEEKEND = "weekend"
    HOLIDAY = "holiday"
    SPECIAL_CLOSURE = "special_closure"


class Basis(str, Enum):
    EXCHANGE_NOTICE = "exchange_notice"            # a notice about this very date was read
    PUBLISHED_SCHEDULE = "published_schedule"      # the exchange's schedule for the year was read
    RULE = "rule"                                  # derived from the rules; this date was not checked
    WEEKDAY = "weekday"                            # Saturday / Sunday


@dataclass(frozen=True)
class SpecialDay:
    day: date
    kind: str                       # "closure" (full day) | "early_close"
    description: str
    source_key: Optional[str]       # key into SOURCES; None = no source was read
    close_time: Optional[time] = None

    @property
    def verified(self) -> bool:
        return self.source_key is not None


SPECIAL_DAYS: Tuple[SpecialDay, ...] = (
    SpecialDay(date(2018, 12, 5), "closure", "National day of mourning (George H. W. Bush)", "ICE_2018_12_01"),
    SpecialDay(date(2025, 1, 9), "closure", "National day of mourning (Jimmy Carter)", "ICE_2024_12_30"),
)
# Kept under its old name and shape for existing callers.
SPECIAL_CLOSURES: Dict[date, str] = {s.day: s.description for s in SPECIAL_DAYS if s.kind == "closure"}


def pinned_cache_securities() -> int:
    """How many securities a pinned snapshot keeps in memory (``PIT_SNAPSHOT_CACHE_SECURITIES``,
    default 512). The dataset builder walks every member on every signal date, so a universe
    larger than this re-reads each security from the database on every date: set it to at
    least the universe size when memory allows (roughly 1 MB per security over ten years)."""
    import os

    raw = (os.environ.get("PIT_SNAPSHOT_CACHE_SECURITIES") or "").strip()
    try:
        return max(1, int(raw)) if raw else 512
    except ValueError:
        raise ValueError("PIT_SNAPSHOT_CACHE_SECURITIES must be a whole number") from None


@lru_cache(maxsize=None)
def _rule_is_session(d: date) -> bool:
    """The base calendar rule for one day. Pure (holiday rules plus a fixed list), so it is
    computed once per day: the dataset builder asks it tens of millions of times."""
    return _mc.is_trading_day(d) and d not in SPECIAL_CLOSURES


@lru_cache(maxsize=None)
def _rule_sessions_of_year(year: int) -> Tuple[date, ...]:
    d, out = date(year, 1, 1), []
    while d.year == year:
        if _rule_is_session(d):
            out.append(d)
        d += timedelta(days=1)
    return tuple(out)
_SPECIAL_BY_DAY: Dict[date, SpecialDay] = {s.day: s for s in SPECIAL_DAYS}

# The exchange's published schedule, transcribed from NYSE_HOURS_2026_2028.
PUBLISHED_HOLIDAYS: Dict[int, Tuple[date, ...]] = {
    2026: (date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25),
           date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25)),
    2027: (date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26), date(2027, 5, 31),
           date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25), date(2027, 12, 24)),
    # New Year's Day 2028 is a Saturday: the schedule lists no closure for it.
    2028: (date(2028, 1, 17), date(2028, 2, 21), date(2028, 4, 14), date(2028, 5, 29), date(2028, 6, 19),
           date(2028, 7, 4), date(2028, 9, 4), date(2028, 11, 23), date(2028, 12, 25)),
}
PUBLISHED_EARLY_CLOSES: Dict[int, Tuple[date, ...]] = {
    2026: (date(2026, 11, 27), date(2026, 12, 24)),
    2027: (date(2027, 11, 26),),
    2028: (date(2028, 7, 3), date(2028, 11, 24)),
}


@dataclass(frozen=True)
class DayProvenance:
    """Why a calendar day is (not) a session, and what that rests on."""
    day: date
    kind: DayKind
    name: Optional[str]              # holiday / closure name
    early_close: bool
    close_time: Optional[time]       # None when the day is not a session
    basis: Basis
    verified: bool                   # the date itself was checked against a source that was read
    source: Optional[CalendarSource]
    early_close_verified: Optional[bool] = None    # None when the day is not an early close

    @property
    def is_session(self) -> bool:
        return self.kind is DayKind.SESSION


class TradingCalendar:
    """Full trading sessions. A subclass or a stand-in with the same methods can be injected."""

    def is_session(self, d: date) -> bool:
        return _rule_is_session(d)

    def _uses_rule(self) -> bool:
        """True when ``is_session`` is this class's rule (not a subclass's or a stand-in's),
        so the precomputed session lists may answer range questions."""
        return type(self).is_session is TradingCalendar.is_session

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
        if self._uses_rule() and start <= end:
            out: List[date] = []
            for year in range(start.year, end.year + 1):
                days = _rule_sessions_of_year(year)
                out.extend(days[bisect_left(days, start):bisect_right(days, end)])
            return out
        out, d = [], start
        while d <= end:
            if self.is_session(d):
                out.append(d)
            d += timedelta(days=1)
        return out

    def on_or_after(self, d: date) -> date:
        return d if self.is_session(d) else self.next_session(d)

    def on_or_before(self, d: date) -> date:
        return d if self.is_session(d) else self.prev_session(d)

    def shift(self, d: date, n: int) -> date:
        """The session ``n`` sessions after (n > 0) or before (n < 0) session-or-date ``d``."""
        for _ in range(abs(n)):
            d = self.next_session(d) if n > 0 else self.prev_session(d)
        return d

    # ------------------------------------------------------------ early closes

    def is_early_close(self, d: date) -> bool:
        special = _SPECIAL_BY_DAY.get(d)
        if special is not None and special.kind == "early_close":
            return self.is_session(d)
        return self.is_session(d) and d in _mc.early_closes(d.year)

    def close_time(self, d: date) -> Optional[time]:
        """Regular-session close (Eastern) of session ``d``; None when ``d`` is not a session."""
        if not self.is_session(d):
            return None
        special = _SPECIAL_BY_DAY.get(d)
        if special is not None and special.kind == "early_close" and special.close_time is not None:
            return special.close_time
        return _mc.EARLY_CLOSE if self.is_early_close(d) else _mc.CLOSE

    # -------------------------------------------------------------- provenance

    def provenance(self, d: date) -> DayProvenance:
        special = _SPECIAL_BY_DAY.get(d)
        published = d.year in PUBLISHED_HOLIDAYS
        schedule = SOURCES["NYSE_HOURS_2026_2028"] if published else SOURCES["NYSE_RULE_7_2"]
        year_basis = Basis.PUBLISHED_SCHEDULE if published else Basis.RULE

        if special is not None and special.kind == "closure":
            return DayProvenance(d, DayKind.SPECIAL_CLOSURE, special.description, False, None,
                                 Basis.EXCHANGE_NOTICE if special.verified else Basis.RULE, special.verified,
                                 SOURCES.get(special.source_key or ""))
        if d.weekday() >= 5:
            return DayProvenance(d, DayKind.WEEKEND, None, False, None, Basis.WEEKDAY, True, None)
        holiday = _mc.holiday_name(d)
        if holiday is not None:
            return DayProvenance(d, DayKind.HOLIDAY, holiday, False, None, year_basis, published, schedule)

        early = self.is_early_close(d)
        early_verified: Optional[bool] = None
        if early:
            early_verified = (special.verified if special is not None and special.kind == "early_close"
                              else d in PUBLISHED_EARLY_CLOSES.get(d.year, ()))
        # A session is "verified" only in a year whose published schedule was read: in any
        # other year an unscheduled closure could be missing from SPECIAL_DAYS.
        return DayProvenance(d, DayKind.SESSION, None, early, self.close_time(d), year_basis, published, schedule,
                             early_verified)

    def unverified_days(self, start: date, end: date) -> List[DayProvenance]:
        """Weekday closures and early closes in [start, end] that rest on a rule alone."""
        out: List[DayProvenance] = []
        d = start
        while d <= end:
            p = self.provenance(d)
            if (p.kind in (DayKind.HOLIDAY, DayKind.SPECIAL_CLOSURE) and not p.verified) or (
                    p.early_close and not p.early_close_verified):
                out.append(p)
            d += timedelta(days=1)
        return out

    # ----------------------------------------------------------------- version

    def version(self, start: date = CALENDAR_EPOCH, end: Optional[date] = None) -> str:
        """SHA-256 over the rule set name, every session of [start, end] and its
        close time. Two calendars with the same version answer every question
        about that range the same way; a new special day, or a change to the
        web calendar's holiday rules, changes it."""
        end = end or start
        h = hashlib.sha256(f"{RULESET}|{start.isoformat()}|{end.isoformat()}".encode())
        for d in self.sessions(start, end):
            h.update(f"|{d.isoformat()}@{self.close_time(d).isoformat()}".encode())
        return h.hexdigest()


__all__ = ["Basis", "CALENDAR_EPOCH", "CalendarSource", "DayKind", "DayProvenance", "PUBLISHED_EARLY_CLOSES",
           "PUBLISHED_HOLIDAYS", "RULESET", "SOURCES", "SPECIAL_CLOSURES", "SPECIAL_DAYS",
           "SPECIAL_DAY_LIST_COMPLETE", "SpecialDay", "TradingCalendar"]
