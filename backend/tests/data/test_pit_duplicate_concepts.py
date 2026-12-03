"""Concepts that two of the merged pull requests each defined on their own.

Nothing is consolidated here. Each test proves the two definitions agree on a
shared set of cases, and states where they knowingly differ, so that a later
consolidation (or a drift before it) is caught.

    CUSIP check digit        data/providers/identifiers/cusip.py        data/security_master/identifiers.py
    history status names     ml/research_backtest/terminal.py           data/security_master/status.py
                             ml/governance/adapters.py (ENDED_STATUSES / UNPROVEN_STATUSES)
    terminal basis priority  ml/research_backtest/terminal.py           data/security_master/status.py
    confirmed failure        ml/research_backtest/terminal.py           data/security_master/status.py
    execution and cost       ml/research_backtest/config.py             configs/promotion_gates.yaml (G07)
    HTTP retry and backoff   data/providers/http_retry.py               data/providers/alpaca_http.py
    raw price basis name     data/providers/ohlcv/alpaca.py             data/security_master/raw_prices.py
    trading calendar         ml/research_backtest/data.py               data/security_master/trading_calendar.py
"""
from __future__ import annotations

import itertools
import random
from datetime import date, datetime, timedelta

import pytest

from alpaca_fake import FakeAlpaca, FakeResponse, make_http
from data.providers import alpaca_http
from data.providers import http_retry
from data.providers.identifiers import cusip as discovery_cusip
from data.providers.ohlcv import alpaca as alpaca_provider
from data.security_master import identifiers as master_ids
from data.security_master import raw_prices
from data.security_master import status as master
from data.security_master import trading_calendar as master_calendar
from data.security_master.research_bridge import history_status_name_map
from ml.governance import adapters as gov
from ml.governance.config import load_config
from ml.research_backtest import BacktestConfig
from ml.research_backtest import TradingCalendar as BacktestCalendar
from ml.research_backtest import terminal as bt

# ---------------------------------------------------------------------------
# CUSIP check digit
# ---------------------------------------------------------------------------

BASES = ["99000110", "99000210", "0010AB10", "G0500E10", "00400DAA", "9900*110", "9900@110", "9900#110",
         "ZZZZZZZZ", "00000000", "99999999", "A1B2C3D4"]


@pytest.mark.parametrize("base8", BASES)
def test_both_check_digit_functions_give_the_same_digit(base8):
    assert discovery_cusip.cusip_check_digit(base8) == master_ids.cusip_check_digit(base8)


def test_both_accept_and_reject_the_same_nine_character_cusips():
    for base8 in BASES:
        good = base8 + str(discovery_cusip.cusip_check_digit(base8))
        assert discovery_cusip.validate_cusip(good) == discovery_cusip.CUSIP_OK
        assert master_ids.normalise_identifier(master_ids.IdentifierType.CUSIP, good) == good
        for wrong in "0123456789":
            if wrong == good[8]:
                continue
            bad = base8 + wrong
            assert discovery_cusip.validate_cusip(bad) == discovery_cusip.CUSIP_BAD_CHECK_DIGIT
            with pytest.raises(ValueError):
                master_ids.normalise_identifier(master_ids.IdentifierType.CUSIP, bad)
    for malformed in ("", "9900011", "99000110999", "99000110X", "9900 0110"):
        assert discovery_cusip.validate_cusip(malformed) != discovery_cusip.CUSIP_OK
        with pytest.raises(ValueError):
            master_ids.normalise_identifier(master_ids.IdentifierType.CUSIP, malformed)


def test_where_the_two_cusip_normalisers_differ():
    """Both upper-case. Only the discovery side removes inner spaces and dashes
    (the 13(f) list prints 'B38564 10 8'); the security master takes the nine
    characters as given. The adapter passes discovery's already-normalised
    value, so the stricter reader never sees the spaced form."""
    spaced = "g0500e 10 7"
    assert discovery_cusip.validate_cusip(spaced) == discovery_cusip.CUSIP_OK
    assert discovery_cusip.normalize_cusip(spaced) == "G0500E107"
    with pytest.raises(ValueError):
        master_ids.normalise_identifier(master_ids.IdentifierType.CUSIP, spaced)
    assert master_ids.normalise_identifier(master_ids.IdentifierType.CUSIP, " g0500e107 ") == "G0500E107"
    # An invalid character: None on one side, an exception on the other.
    assert discovery_cusip.cusip_check_digit("9900_110") is None
    with pytest.raises(ValueError):
        master_ids.cusip_check_digit("9900_110")


# ---------------------------------------------------------------------------
# History status, terminal basis, confirmed failure
# ---------------------------------------------------------------------------

def test_history_status_names_map_one_to_one_between_the_three_packages():
    names = history_status_name_map()
    assert set(names) == {s.value for s in master.HistoryStatus}
    assert set(names.values()) == {s.value for s in bt.HistoryStatus}             # onto, nothing left over
    assert {k for k, v in names.items() if k != v} == {"acquired_merged"}          # the one renamed class
    assert {names[s.value] for s in master.TERMINAL_STATUSES} == {s.value for s in bt.TERMINAL_STATUSES}
    # The governance adapter spells the security master's names.
    assert set(gov.ENDED_STATUSES) == {s.value for s in master.TERMINAL_STATUSES}
    assert set(gov.ENDED_STATUSES) | set(gov.UNPROVEN_STATUSES) | {"active"} == {s.value for s in master.HistoryStatus}


def test_terminal_basis_names_and_priority_order_agree():
    master_order = [b.value for b in master.TERMINAL_BASIS_PRIORITY]
    assert master_order == [b.value for b in bt.PRIORITY] + [bt.TerminalBasis.UNAVAILABLE.value]
    assert {b.value for b in master.TerminalReturnBasis} - {b.value for b in bt.TerminalBasis} == {"not_applicable"}


@pytest.mark.parametrize("status, flag", list(itertools.product(master.HistoryStatus, (False, True))))
def test_confirmed_failure_means_the_same_on_both_sides(status, flag):
    if flag and status not in (master.HistoryStatus.DELISTED, master.HistoryStatus.BANKRUPT):
        with pytest.raises(ValueError):                              # the master refuses the combination outright
            master.StatusEvidence(status, "src", date(2024, 1, 2), failure_confirmed=True)
        return
    theirs = master.SecurityHistoryStatus("QS000000001", status, "src", date(2024, 1, 2), None,
                                          master.TerminalReturn(master.TerminalReturnBasis.NOT_APPLICABLE),
                                          failure_confirmed=flag)
    ours = bt.SecurityStatus("QS000000001", bt.HistoryStatus(history_status_name_map()[status.value]),
                             failure_confirmed=flag)
    assert theirs.confirmed_failure is ours.is_confirmed_failure
    assert theirs.is_terminal is (ours.status in bt.TERMINAL_STATUSES)


# ---------------------------------------------------------------------------
# Execution timing and cost levels: backtest config vs gate thresholds
# ---------------------------------------------------------------------------

def test_the_backtest_defaults_are_what_the_cost_gate_requires():
    th = load_config().gate("G07_cost_adjusted_performance").thresholds
    cfg = BacktestConfig()
    assert cfg.base_mode.value == th["required_execution"] == "next_close"
    assert cfg.base_cost_bps_per_side >= th["min_base_cost_bps_per_side"]
    assert sorted(cfg.sensitivity_cost_bps_per_side) == sorted(float(b) for b in th["required_sensitivity_bps"])


# ---------------------------------------------------------------------------
# HTTP retry
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("header", ["0", "1", "2.5", "30", "65"])
def test_both_retry_helpers_read_a_numeric_retry_after_the_same_way(header):
    http = make_http(FakeAlpaca())
    assert http_retry.parse_retry_after(header) == http.rate_limit_wait({"retry-after": header}) == float(header)


def test_both_retry_the_same_statuses_and_back_off_on_the_same_curve():
    assert set(http_retry.RetryPolicy().retry_statuses) == set(alpaca_http.RETRYABLE_HTTP) | {429}
    # Exponential doubling from a one-second base on both sides (jitter off, below either cap).
    policy = http_retry.RetryPolicy(jitter=0.0)
    fake = FakeAlpaca()
    fake.queue.extend(FakeResponse(503, {"message": "unavailable"}) for _ in range(4))
    http = make_http(fake)
    http.get(alpaca_http.BARS_PATH, {})
    assert http.sleeps == [http_retry.backoff_delay(a, policy, random.Random(0)) for a in range(3)] == [1.0, 2.0, 4.0]


def test_where_the_two_retry_helpers_differ():
    """Listed for consolidation, not changed here:

    * an HTTP-date ``Retry-After`` is understood by the shared helper only
    * the Alpaca layer also reads ``X-RateLimit-Reset`` and adds half a second
    * the shared helper raises ``RetryExhausted``; the Alpaca layer returns the
      last response (its callers turn the status into a fetch outcome)
    * attempts: 5 tries by default against 1 try + 3 retries
    """
    http = make_http(FakeAlpaca())
    http_date = "Wed, 02 Dec 2026 12:00:30 GMT"
    assert http_retry.parse_retry_after(http_date) is not None
    assert http.rate_limit_wait({"retry-after": http_date}) is None
    assert http.rate_limit_wait({"x-ratelimit-reset": "1796300000"}) == 30.0     # the fake clock is 30 s before it
    assert http_retry.parse_retry_after(None) is None and http.rate_limit_wait({}) is None
    assert (http_retry.RetryPolicy().max_attempts, http.max_retries + 1) == (5, 4)

    fake = FakeAlpaca()
    fake.queue.extend(FakeResponse(503, {"message": "unavailable"}) for _ in range(4))
    last = make_http(fake).get(alpaca_http.BARS_PATH, {})
    assert last.status == 503                                        # returned, not raised
    with pytest.raises(http_retry.RetryExhausted):
        http_retry.request_with_retry(lambda: FakeResponse(503, {}), policy=http_retry.RetryPolicy(max_attempts=2),
                                      sleep=lambda s: None)


# ---------------------------------------------------------------------------
# Raw price basis
# ---------------------------------------------------------------------------

def test_the_provider_and_the_store_name_the_raw_basis_the_same():
    assert alpaca_provider.PRICE_BASIS_RAW == raw_prices.PRICE_BASIS_RAW == "raw"
    assert alpaca_provider.AlpacaRawProvider.price_basis == raw_prices.PRICE_BASIS_RAW


# ---------------------------------------------------------------------------
# Trading calendar
# ---------------------------------------------------------------------------

CAL_START, CAL_END = date(2024, 1, 1), date(2025, 1, 31)


def _every_day(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def test_the_two_trading_calendars_agree_on_every_day_of_a_shared_range():
    """The backtest calendar holds no rule: it is an explicit session list. Fed
    the security master's sessions, it must answer every question the same way
    on every calendar day, weekends, holidays and the 2025-01-09 closure included."""
    rules = master_calendar.TradingCalendar()
    listed = BacktestCalendar(rules.sessions(CAL_START, CAL_END))
    assert list(listed.sessions) == rules.sessions(CAL_START, CAL_END)
    last = listed.sessions[-1]
    for d in _every_day(CAL_START, CAL_END):
        assert listed.is_session(d) is rules.is_session(d), d
        if d < last:
            assert listed.next_session(d) == rules.next_session(d), d       # both: strictly after d
        if d.day == 15:
            assert list(listed.sessions_through(d)) == rules.sessions(CAL_START, d), d
    for closed in (date(2024, 1, 15), date(2024, 3, 29), date(2024, 7, 4), date(2024, 12, 25), date(2025, 1, 9),
                   date(2024, 6, 1), date(2024, 6, 2)):
        assert not listed.is_session(closed) and not rules.is_session(closed), closed


def test_a_calendar_built_from_stored_bars_matches_the_rule_based_one(sm_session):
    """What the research bridge derives from bar dates (through the real provider
    and the raw store) is the security master's session list for the same range."""
    import pit_chain_fixture as fx
    from data.security_master.raw_prices import RawPriceStore, bars_from_frame
    from data.security_master.registry import SecurityRegistry
    from data.security_master.research_bridge import TotalReturnBarSource

    sid = SecurityRegistry(sm_session).create_security("test")
    res = fx.raw_provider(fx.alpaca_world()).fetch_raw("NEWN", "2024-01-02", "2024-06-28", asof="2024-06-28").result
    RawPriceStore(sm_session).append_bars(sid, fx.SOURCE, bars_from_frame(res.bars)[0], price_basis=res.price_basis,
                                          recorded_at=datetime(2024, 7, 1))
    derived = TotalReturnBarSource(sm_session, fx.SOURCE, fx.LAST_DAY).calendar([sid])
    rules = master_calendar.TradingCalendar()
    assert list(derived.sessions) == rules.sessions(fx.FIRST_DAY, fx.LAST_DAY)
    assert derived.next_session(date(2024, 3, 28)) == rules.next_session(date(2024, 3, 28)) == date(2024, 4, 1)


def test_where_the_two_calendars_differ():
    """Listed for consolidation, not changed here:

    * the backtest calendar is bounded by its list: past the end ``next_session``
      is None, where the rule-based one always has a next session
    * only the rule-based one has ``prev_session``, ``on_or_after`` and ``shift``
    * the backtest calendar accepts any list, so a list with a holiday in it is
      a different calendar: nothing ties the two together except the caller
    """
    rules = master_calendar.TradingCalendar()
    listed = BacktestCalendar(rules.sessions(CAL_START, CAL_END))
    last = listed.sessions[-1]
    assert listed.next_session(last) is None and rules.next_session(last) == date(2025, 2, 3)
    assert not hasattr(listed, "prev_session") and not hasattr(listed, "shift")
    assert not hasattr(rules, "sessions_through")
    with_holiday = BacktestCalendar(rules.sessions(CAL_START, CAL_END) + [date(2024, 7, 4)])
    assert with_holiday.is_session(date(2024, 7, 4)) and not rules.is_session(date(2024, 7, 4))
