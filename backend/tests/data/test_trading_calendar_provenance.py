"""The pipeline's one trading calendar: every special day has a recorded source,
what could not be verified says so, and the research backtest takes its sessions from it."""
from __future__ import annotations

from datetime import date, time, timedelta
from urllib.parse import urlparse

import pytest

from app.services import market_calendar as web_calendar
from data.security_master import trading_calendar as tc
from data.security_master.research_bridge import exchange_calendar
from data.security_master.trading_calendar import Basis, DayKind, TradingCalendar
from ml.research_backtest import TradingCalendar as BacktestCalendar

CAL = TradingCalendar()
TODAY = date(2026, 12, 3)


def _days(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

def test_every_source_names_a_publisher_a_url_and_the_day_it_was_read():
    assert set(tc.SOURCES) == {"NYSE_RULE_7_2", "NYSE_HOURS_2026_2028", "ICE_2018_12_01", "ICE_2024_12_30"}
    for s in tc.SOURCES.values():
        assert s.publisher and s.title and s.url.startswith("https://") and s.read_on == date(2026, 12, 3)
    hosts = {key: urlparse(s.url).hostname for key, s in tc.SOURCES.items()}
    assert hosts == {"NYSE_RULE_7_2": "www.govinfo.gov", "NYSE_HOURS_2026_2028": "www.nyse.com",
                     "ICE_2018_12_01": "ir.theice.com", "ICE_2024_12_30": "ir.theice.com"}
    assert "34-93183" in tc.SOURCES["NYSE_RULE_7_2"].title


def test_each_special_closure_is_tied_to_the_exchange_notice_that_announced_it():
    assert {s.day: s.source_key for s in tc.SPECIAL_DAYS} == {
        date(2018, 12, 5): "ICE_2018_12_01", date(2025, 1, 9): "ICE_2024_12_30"}
    assert all(s.verified and s.source_key in tc.SOURCES for s in tc.SPECIAL_DAYS)
    for day, key in ((date(2018, 12, 5), "ICE_2018_12_01"), (date(2025, 1, 9), "ICE_2024_12_30")):
        p = CAL.provenance(day)
        assert (p.kind, p.basis, p.verified, p.source.key) == (DayKind.SPECIAL_CLOSURE, Basis.EXCHANGE_NOTICE, True, key)
        assert not CAL.is_session(day) and CAL.close_time(day) is None
        assert day.weekday() < 5 and web_calendar.holiday_name(day) is None      # a closure no rule produces
    assert tc.SPECIAL_CLOSURES == {s.day: s.description for s in tc.SPECIAL_DAYS}    # the old name still works


def test_the_list_of_special_days_is_not_claimed_to_be_complete():
    assert tc.SPECIAL_DAY_LIST_COMPLETE is False


# ---------------------------------------------------------------------------
# The rules against the schedule the exchange published
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("year", [2026, 2027, 2028])
def test_the_rules_reproduce_the_published_schedule_exactly(year):
    weekday_closures = [d for d in _days(date(year, 1, 1), date(year, 12, 31))
                        if d.weekday() < 5 and not CAL.is_session(d)]
    assert tuple(weekday_closures) == tc.PUBLISHED_HOLIDAYS[year]
    early = [d for d in _days(date(year, 1, 1), date(year, 12, 31)) if CAL.is_early_close(d)]
    assert tuple(early) == tc.PUBLISHED_EARLY_CLOSES[year]
    for d in tc.PUBLISHED_HOLIDAYS[year]:
        p = CAL.provenance(d)
        assert (p.kind, p.basis, p.verified, p.source.key) == (
            DayKind.HOLIDAY, Basis.PUBLISHED_SCHEDULE, True, "NYSE_HOURS_2026_2028")
    for d in tc.PUBLISHED_EARLY_CLOSES[year]:
        p = CAL.provenance(d)
        assert (p.is_session, p.early_close, p.early_close_verified, p.close_time) == (True, True, True, time(13, 0))


def test_published_schedule_cases_that_a_naive_rule_gets_wrong():
    assert CAL.is_session(date(2027, 12, 31))             # Saturday New Year 2028: no Friday closure
    assert not CAL.is_session(date(2026, 7, 3))           # Saturday July 4 2026: observed Friday
    assert not CAL.is_early_close(date(2026, 7, 2))       # and no early close the day before
    assert not CAL.is_session(date(2027, 12, 24))         # Saturday Christmas 2027: observed Friday
    assert not CAL.is_session(date(2027, 6, 18))          # Saturday Juneteenth 2027: observed Friday


# ---------------------------------------------------------------------------
# What stays unverified
# ---------------------------------------------------------------------------

def test_a_holiday_outside_the_published_years_is_flagged_as_resting_on_the_rule():
    p = CAL.provenance(date(2024, 3, 29))                 # Good Friday 2024
    assert (p.kind, p.name, p.basis, p.verified, p.source.key) == (
        DayKind.HOLIDAY, "Good Friday", Basis.RULE, False, "NYSE_RULE_7_2")
    session = CAL.provenance(date(2024, 3, 28))
    assert (session.kind, session.basis, session.verified, session.close_time) == (
        DayKind.SESSION, Basis.RULE, False, time(16, 0))
    early = CAL.provenance(date(2024, 11, 29))            # day after Thanksgiving 2024
    assert (early.early_close, early.early_close_verified, early.close_time) == (True, False, time(13, 0))
    assert CAL.provenance(date(2024, 3, 30)).basis is Basis.WEEKDAY


def test_unverified_days_lists_exactly_the_rule_only_closures_and_early_closes():
    listed = CAL.unverified_days(date(2024, 1, 1), date(2024, 12, 31))
    closures = [p.day for p in listed if not p.is_session]
    early = [p.day for p in listed if p.is_session]
    assert closures == sorted(web_calendar.holidays(2024))
    assert len(closures) == 10 and early == [date(2024, 7, 3), date(2024, 11, 29), date(2024, 12, 24)]
    # Verified years and verified special closures are not listed.
    assert CAL.unverified_days(date(2026, 1, 1), date(2028, 12, 31)) == []
    assert date(2025, 1, 9) not in [p.day for p in CAL.unverified_days(date(2025, 1, 1), date(2025, 1, 31))]
    # Juneteenth: not a closure before 2022 (the rule change was operative in October 2021).
    assert CAL.is_session(date(2021, 6, 18)) and not CAL.is_session(date(2022, 6, 20))


# ---------------------------------------------------------------------------
# Version
# ---------------------------------------------------------------------------

def test_the_version_is_stable_and_changes_when_a_session_or_a_close_time_changes():
    class ExtraClosure(TradingCalendar):
        def is_session(self, d):
            return d != date(2024, 6, 12) and super().is_session(d)

    class ExtraEarlyClose(TradingCalendar):
        def close_time(self, d):
            return time(13, 0) if d == date(2024, 6, 12) else super().close_time(d)

    a = CAL.version(tc.CALENDAR_EPOCH, date(2024, 6, 28))
    assert a == TradingCalendar().version(tc.CALENDAR_EPOCH, date(2024, 6, 28)) and len(a) == 64
    assert ExtraClosure().version(tc.CALENDAR_EPOCH, date(2024, 6, 28)) != a
    assert ExtraEarlyClose().version(tc.CALENDAR_EPOCH, date(2024, 6, 28)) != a
    assert ExtraClosure().version(tc.CALENDAR_EPOCH, date(2024, 6, 11)) == CAL.version(
        tc.CALENDAR_EPOCH, date(2024, 6, 11))                       # a later change does not touch an earlier range
    assert CAL.version(tc.CALENDAR_EPOCH, date(2024, 6, 27)) != a   # the range is part of the version


# ---------------------------------------------------------------------------
# The web calendar is not changed; the backtest takes its sessions from this one
# ---------------------------------------------------------------------------

def test_the_web_calendar_still_knows_no_special_closure():
    assert web_calendar.is_trading_day(date(2025, 1, 9)) and web_calendar.is_trading_day(date(2018, 12, 5))
    assert web_calendar.close_time(date(2025, 1, 9)) == time(16, 0)
    for d in _days(date(2024, 1, 1), date(2024, 12, 31)):
        assert CAL.is_session(d) is web_calendar.is_trading_day(d)        # no special day in 2024: identical
        if CAL.is_session(d):
            assert CAL.close_time(d) == web_calendar.close_time(d)


def test_the_backtest_calendar_built_by_the_adapter_agrees_on_every_day_the_vendor_serves():
    """2016-01-04 (first raw bar) to 2026-12-03: every calendar day, both special closures included."""
    listed = exchange_calendar(tc.CALENDAR_EPOCH, TODAY)
    assert isinstance(listed, BacktestCalendar)
    assert list(listed.sessions) == CAL.sessions(tc.CALENDAR_EPOCH, TODAY)
    last = listed.sessions[-1]
    for d in _days(tc.CALENDAR_EPOCH, TODAY):
        assert listed.is_session(d) is CAL.is_session(d), d
        if d < last:
            assert listed.next_session(d) == CAL.next_session(d), d
    assert not listed.is_session(date(2018, 12, 5)) and not listed.is_session(date(2025, 1, 9))
    assert listed.next_session(date(2025, 1, 8)) == date(2025, 1, 10)
    assert listed.next_session(last) is None                              # still bounded by its list, as before


def test_the_adapter_takes_an_injected_calendar_and_changes_nothing_in_the_backtest_type():
    class NoJune12(TradingCalendar):
        def is_session(self, d):
            return d != date(2024, 6, 12) and super().is_session(d)

    listed = exchange_calendar(date(2024, 6, 10), date(2024, 6, 14), calendar=NoJune12())
    assert list(listed.sessions) == [date(2024, 6, 10), date(2024, 6, 11), date(2024, 6, 13), date(2024, 6, 14)]
    assert list(listed.sessions_through(date(2024, 6, 11))) == [date(2024, 6, 10), date(2024, 6, 11)]
    assert CAL.on_or_before(date(2024, 6, 15)) == date(2024, 6, 14) == CAL.on_or_before(date(2024, 6, 14))
