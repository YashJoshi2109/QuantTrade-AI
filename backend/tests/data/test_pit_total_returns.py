"""Point-in-time total returns: hand-computed cases and no look-ahead."""
from __future__ import annotations

import math
from datetime import date, datetime

import pytest

from app.models.security_master import CorporateAction, RawPriceBar
from data.security_master.corporate_actions import ActionType, CorporateActionRecord, CorporateActionStore
from data.security_master.raw_prices import RawBar, RawPriceStore
from data.security_master.registry import SecurityRegistry
from data.security_master.returns import (FRAME_COLUMNS, compute_total_returns, period_total_return,
                                          total_return_frame)
from data.security_master.status import HistoryStatus, StatusEvidence, StatusStore, TerminalReturnBasis

SRC = "vendor"
D1, D2, D3, D4 = date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)
EARLY = date(2023, 12, 1)


def bar(d: date, close: float, open_: float = None) -> RawBar:
    return RawBar(d, close if open_ is None else open_, close, close, close, 1000.0)


def act(key, kind, ex, known=EARLY, **kw) -> CorporateActionRecord:
    return CorporateActionRecord(action_key=key, action_type=kind, effective_date=ex, known_at=known,
                                 source="test", **kw)


@pytest.fixture
def sid(sm_session):
    return SecurityRegistry(sm_session).create_security("test")


def load(session, sid, bars, recorded_at=datetime(2024, 1, 1)):
    RawPriceStore(session).append_bars(sid, SRC, bars, price_basis="raw", recorded_at=recorded_at)


# ---------------------------------------------------------------------------
# Pure computation, hand-computed
# ---------------------------------------------------------------------------

def test_price_only_series():
    df = compute_total_returns([bar(D1, 100.0), bar(D2, 110.0), bar(D3, 99.0)], [])
    assert list(df.columns) == FRAME_COLUMNS
    assert math.isnan(df["total_return"][0]) and df["tri"][0] == 1.0
    assert df["total_return"][1] == pytest.approx(0.10)
    assert df["total_return"][2] == pytest.approx(-0.10)
    assert df["tri"][2] == pytest.approx(0.99)


def test_dividend_then_split_hand_computed():
    """100 -> 102 with a 1.00 dividend ex D2 -> 51.5 after a 2-for-1 split on D3 -> 52.

    D2: (102 + 1) / 100 - 1          = 0.03
    D3: 2 * 51.5 / 102 - 1           = 0.00980392...
    D4: 52 / 51.5 - 1                = 0.00970873...
    TRI(D4) = 1.03 * (103/102) * (52/51.5) = 1.0501960784...
    """
    bars = [bar(D1, 100.0), bar(D2, 102.0), bar(D3, 51.5), bar(D4, 52.0)]
    actions = [act("div", ActionType.CASH_DIVIDEND, D2, cash_amount=1.0),
               act("split", ActionType.SPLIT, D3, ratio=2.0)]
    df = compute_total_returns(bars, actions)
    assert df["total_return"][1] == pytest.approx(0.03)
    assert df["total_return"][2] == pytest.approx(0.0098039216, abs=1e-9)
    assert df["total_return"][3] == pytest.approx(0.0097087379, abs=1e-9)
    assert df["tri"][3] == pytest.approx(1.0501960784, abs=1e-9)
    assert list(df["split_factor"]) == [1.0, 1.0, 2.0, 1.0]
    assert list(df["cash"]) == [0.0, 1.0, 0.0, 0.0]
    # Back-adjusted total-return price: last close * TRI(t) / TRI(last).
    assert df["adj_close"][3] == pytest.approx(52.0)
    assert df["adj_close"][0] == pytest.approx(52.0 / 1.0501960784, abs=1e-6)
    assert list(df["close"]) == [100.0, 102.0, 51.5, 52.0]          # raw closes are untouched


def test_dividend_and_split_on_the_same_day_use_the_ex_date_share_basis():
    # 100 -> 3-for-1 split and 0.50 per new share on D2, close 34: 3 * (34 + 0.5) / 100 - 1 = 0.035
    df = compute_total_returns([bar(D1, 100.0), bar(D2, 34.0)],
                               [act("s", ActionType.SPLIT, D2, ratio=3.0),
                                act("d", ActionType.CASH_DIVIDEND, D2, cash_amount=0.5)])
    assert df["total_return"][1] == pytest.approx(0.035)


def test_stock_dividend_and_reverse_split():
    # 5% stock dividend: 1.05 * 96 / 100 - 1 = 0.008
    df = compute_total_returns([bar(D1, 100.0), bar(D2, 96.0)], [act("sd", ActionType.STOCK_DIVIDEND, D2, ratio=0.05)])
    assert df["total_return"][1] == pytest.approx(0.008)
    # 1-for-10 reverse split: 0.1 * 21 / 2 - 1 = 0.05
    df = compute_total_returns([bar(D1, 2.0), bar(D2, 21.0)], [act("rs", ActionType.SPLIT, D2, ratio=0.1)])
    assert df["total_return"][1] == pytest.approx(0.05)


def test_spin_off_with_and_without_a_recorded_value():
    bars = [bar(D1, 100.0), bar(D2, 80.0), bar(D3, 88.0)]
    known = compute_total_returns(bars, [act("spin", ActionType.SPIN_OFF, D2, distribution_value=19.0)])
    assert known["total_return"][1] == pytest.approx(-0.01)          # (80 + 19) / 100 - 1
    assert known["tri"][2] == pytest.approx(0.99 * 1.1)

    unknown = compute_total_returns(bars, [act("spin", ActionType.SPIN_OFF, D2)])
    assert math.isnan(unknown["total_return"][1])                    # not silently -20%
    assert math.isnan(unknown["tri"][1]) and math.isnan(unknown["tri"][2])
    assert unknown["total_return"][2] == pytest.approx(0.10)


def test_ex_date_on_a_non_trading_day_rolls_to_the_next_bar():
    fri, sat, mon = date(2024, 1, 5), date(2024, 1, 6), date(2024, 1, 8)
    df = compute_total_returns([bar(fri, 50.0), bar(mon, 49.5)], [act("d", ActionType.CASH_DIVIDEND, sat, cash_amount=0.5)])
    assert df["total_return"][1] == pytest.approx(0.0)
    assert df["cash"][1] == 0.5


def test_symbol_change_and_merger_do_not_move_returns_and_edge_actions_are_ignored():
    bars = [bar(D2, 100.0), bar(D3, 101.0)]
    df = compute_total_returns(bars, [
        act("sym", ActionType.SYMBOL_CHANGE, D3, new_symbol="META", old_symbol="FB"),
        act("m", ActionType.MERGER, D3, cash_amount=120.0),
        act("before", ActionType.CASH_DIVIDEND, D2, cash_amount=9.0),     # on the first bar: no prior close
        act("after", ActionType.CASH_DIVIDEND, D4, cash_amount=9.0),      # after the last bar
    ])
    assert df["total_return"][1] == pytest.approx(0.01)
    assert compute_total_returns([], []).empty


def test_open_and_close_share_one_adjusted_basis():
    bars = [bar(D1, 100.0, open_=98.0), bar(D2, 50.0, open_=51.0)]
    df = compute_total_returns(bars, [act("s", ActionType.SPLIT, D2, ratio=2.0)])
    assert list(df["open"]) == [98.0, 51.0]
    assert df["adj_close"][0] == pytest.approx(50.0) and df["adj_open"][0] == pytest.approx(49.0)
    assert df["adj_open"][1] == pytest.approx(51.0)
    assert (df["adj_open"] / df["adj_close"]).tolist() == pytest.approx((df["open"] / df["close"]).tolist())


# ---------------------------------------------------------------------------
# No look-ahead
# ---------------------------------------------------------------------------

def test_dividend_announced_after_the_as_of_date_does_not_affect_the_return(sm_session, sid):
    """Same bars, same ex-date. The only difference is when the dividend became known."""
    load(sm_session, sid, [bar(D1, 100.0), bar(D2, 102.0), bar(D3, 103.0)])
    CorporateActionStore(sm_session).record(sid, act("late", ActionType.CASH_DIVIDEND, D2, known=date(2024, 1, 10),
                                                     cash_amount=1.0))
    before = total_return_frame(sm_session, sid, SRC, date(2024, 1, 9))
    after = total_return_frame(sm_session, sid, SRC, date(2024, 1, 10))
    assert before["total_return"][1] == pytest.approx(0.02)          # 102 / 100 - 1, dividend unknown
    assert before["cash"][1] == 0.0
    assert after["total_return"][1] == pytest.approx(0.03)           # (102 + 1) / 100 - 1
    assert period_total_return(sm_session, sid, SRC, D1, D3, as_of=date(2024, 1, 9)).value == pytest.approx(0.03)
    assert period_total_return(sm_session, sid, SRC, D1, D3, as_of=date(2024, 1, 10)).value \
        == pytest.approx(1.03 * 103 / 102 - 1)


def test_revised_dividend_amount_uses_the_version_known_on_the_as_of_date(sm_session, sid):
    load(sm_session, sid, [bar(D1, 100.0), bar(D2, 102.0)])
    store = CorporateActionStore(sm_session)
    store.record(sid, act("div", ActionType.CASH_DIVIDEND, D2, known=EARLY, cash_amount=1.0))
    store.record(sid, act("div", ActionType.CASH_DIVIDEND, D2, known=date(2024, 2, 1), cash_amount=1.5))
    assert total_return_frame(sm_session, sid, SRC, date(2024, 1, 31))["total_return"][1] == pytest.approx(0.03)
    assert total_return_frame(sm_session, sid, SRC, date(2024, 2, 1))["total_return"][1] == pytest.approx(0.035)


def test_withdrawn_dividend_stops_counting_only_once_the_withdrawal_is_known(sm_session, sid):
    load(sm_session, sid, [bar(D1, 100.0), bar(D2, 102.0)])
    store = CorporateActionStore(sm_session)
    store.record(sid, act("div", ActionType.CASH_DIVIDEND, D2, known=EARLY, cash_amount=1.0))
    store.cancel(sid, "div", date(2024, 1, 20), "test")
    assert total_return_frame(sm_session, sid, SRC, date(2024, 1, 19))["total_return"][1] == pytest.approx(0.03)
    assert total_return_frame(sm_session, sid, SRC, date(2024, 1, 20))["total_return"][1] == pytest.approx(0.02)


def test_bars_after_the_as_of_date_are_not_read(sm_session, sid):
    load(sm_session, sid, [bar(D1, 100.0), bar(D2, 102.0), bar(D3, 500.0)])
    df = total_return_frame(sm_session, sid, SRC, D2)
    assert list(df["date"]) == [D1, D2]
    assert df["adj_close"][1] == pytest.approx(102.0)                # anchored on the last bar known, not D3
    with pytest.raises(ValueError):
        period_total_return(sm_session, sid, SRC, D1, D3, as_of=D2)  # end after as_of is look-ahead


def test_a_future_split_does_not_rescale_history_before_it_is_known(sm_session, sid):
    load(sm_session, sid, [bar(D1, 100.0), bar(D2, 102.0), bar(D3, 51.0)])
    CorporateActionStore(sm_session).record(sid, act("split", ActionType.SPLIT, D3, known=D2, ratio=2.0))
    as_of_d2 = total_return_frame(sm_session, sid, SRC, D2)
    as_of_d3 = total_return_frame(sm_session, sid, SRC, D3)
    assert list(as_of_d2["adj_close"]) == pytest.approx([100.0, 102.0])
    assert list(as_of_d3["adj_close"]) == pytest.approx([50.0, 51.0, 51.0])
    assert as_of_d3["total_return"][2] == pytest.approx(0.0)


def test_adjusted_series_is_derived_on_read_and_reproducible(sm_session, sid):
    load(sm_session, sid, [bar(D1, 100.0), bar(D2, 102.0)])
    store = CorporateActionStore(sm_session)
    store.record(sid, act("div", ActionType.CASH_DIVIDEND, D2, known=EARLY, cash_amount=1.0))
    first = total_return_frame(sm_session, sid, SRC, date(2024, 1, 31))
    n_bars, n_actions = sm_session.query(RawPriceBar).count(), sm_session.query(CorporateAction).count()

    # Later knowledge arrives: a revision, and a vendor restatement of a bar.
    store.record(sid, act("div", ActionType.CASH_DIVIDEND, D2, known=date(2024, 2, 1), cash_amount=1.5))
    load(sm_session, sid, [bar(D2, 102.5)], recorded_at=datetime(2024, 3, 1))

    again = total_return_frame(sm_session, sid, SRC, date(2024, 1, 31), recorded_as_of=datetime(2024, 1, 31))
    assert again.equals(first)                                        # the past run is reproduced exactly
    latest = total_return_frame(sm_session, sid, SRC, date(2024, 3, 1))
    assert latest["total_return"][1] == pytest.approx((102.5 + 1.5) / 100 - 1)
    # Nothing was rewritten: only one row was appended to each table.
    assert sm_session.query(RawPriceBar).count() == n_bars + 1
    assert sm_session.query(CorporateAction).count() == n_actions + 1
    assert [b.close for _, b, _ in RawPriceStore(sm_session).versions(sid, SRC, D2)] == [102.0, 102.5]


# ---------------------------------------------------------------------------
# Period returns and the delisting return
# ---------------------------------------------------------------------------

LAST = date(2024, 3, 28)
GONE = date(2024, 3, 29)
EVID = date(2024, 4, 1)
END = date(2024, 4, 30)


def _delisting_case(session, sid):
    load(session, sid, [bar(date(2024, 3, 27), 10.0), bar(LAST, 8.0)])


def test_period_return_uses_last_bar_on_or_before_each_end(sm_session, sid):
    load(sm_session, sid, [bar(D1, 100.0), bar(D2, 110.0), bar(date(2024, 1, 8), 121.0)])
    pr = period_total_return(sm_session, sid, SRC, D1, date(2024, 1, 7))
    assert pr.complete and pr.value == pytest.approx(0.10)
    assert (pr.start_bar_date, pr.end_bar_date) == (D1, D2) and not pr.includes_terminal
    none = period_total_return(sm_session, sid, SRC, date(2023, 12, 1), D2)
    assert none.value is None and not none.complete and "no raw bar" in none.reason


def test_delisting_return_from_final_trading_price(sm_session, sid):
    _delisting_case(sm_session, sid)
    StatusStore(sm_session).record(sid, StatusEvidence(
        HistoryStatus.DELISTED, "exchange-notice", EVID, effective_date=GONE,
        terminal_basis=TerminalReturnBasis.FINAL_TRADING_PRICE, terminal_value_per_share=6.0))
    pr = period_total_return(sm_session, sid, SRC, date(2024, 3, 27), END)
    # 8/10 to the last bar, then 6/8 - 1 = -25% terminal: 0.8 * 0.75 - 1 = -0.40
    assert pr.complete and pr.includes_terminal and pr.value == pytest.approx(-0.40)
    assert pr.terminal_basis is TerminalReturnBasis.FINAL_TRADING_PRICE


def test_delisting_not_yet_known_on_the_as_of_date_is_not_applied(sm_session, sid):
    _delisting_case(sm_session, sid)
    StatusStore(sm_session).record(sid, StatusEvidence(
        HistoryStatus.DELISTED, "exchange-notice", EVID, effective_date=GONE,
        terminal_basis=TerminalReturnBasis.FINAL_TRADING_PRICE, terminal_value_per_share=6.0))
    pr = period_total_return(sm_session, sid, SRC, date(2024, 3, 27), date(2024, 3, 31))
    assert pr.value == pytest.approx(-0.20) and not pr.includes_terminal


def test_unavailable_terminal_return_makes_the_period_incomplete_not_zero(sm_session, sid):
    _delisting_case(sm_session, sid)
    StatusStore(sm_session).record(sid, StatusEvidence(HistoryStatus.BANKRUPT, "court-docket", EVID,
                                                       effective_date=GONE))
    pr = period_total_return(sm_session, sid, SRC, date(2024, 3, 27), END)
    assert pr.value is None and not pr.complete
    assert pr.terminal_basis is TerminalReturnBasis.UNAVAILABLE and "unavailable" in pr.reason
    # A period that ends before the event is unaffected.
    assert period_total_return(sm_session, sid, SRC, date(2024, 3, 27), LAST, as_of=END).value == pytest.approx(-0.20)


def test_verified_delisting_return_outranks_a_price(sm_session, sid):
    _delisting_case(sm_session, sid)
    store = StatusStore(sm_session)
    store.record(sid, StatusEvidence(HistoryStatus.DELISTED, "otc-quote", EVID, effective_date=GONE,
                                     terminal_basis=TerminalReturnBasis.FINAL_TRADING_PRICE,
                                     terminal_value_per_share=6.0))
    store.record(sid, StatusEvidence(HistoryStatus.DELISTED, "verified-returns-file", date(2024, 4, 15),
                                     effective_date=GONE,
                                     terminal_basis=TerminalReturnBasis.VERIFIED_DELISTING_RETURN,
                                     terminal_return=-0.30))
    # Before the verified file is known, the final trading price is the best basis.
    assert period_total_return(sm_session, sid, SRC, date(2024, 3, 27), date(2024, 4, 14)).value \
        == pytest.approx(0.8 * 0.75 - 1)
    pr = period_total_return(sm_session, sid, SRC, date(2024, 3, 27), END)
    assert pr.value == pytest.approx(0.8 * 0.70 - 1)
    assert pr.terminal_basis is TerminalReturnBasis.VERIFIED_DELISTING_RETURN


def test_recovery_value_for_merger_and_zero_recovery_bankruptcy(sm_session, sid):
    _delisting_case(sm_session, sid)
    StatusStore(sm_session).record(sid, StatusEvidence(
        HistoryStatus.ACQUIRED_MERGED, "merger-8k", EVID, effective_date=GONE,
        terminal_basis=TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE, terminal_value_per_share=9.0))
    pr = period_total_return(sm_session, sid, SRC, date(2024, 3, 27), END)
    assert pr.value == pytest.approx(0.8 * (9.0 / 8.0) - 1)           # -0.10

    other = SecurityRegistry(sm_session).create_security("test")
    _delisting_case(sm_session, other)
    StatusStore(sm_session).record(other, StatusEvidence(
        HistoryStatus.BANKRUPT, "plan-of-liquidation", EVID, effective_date=GONE,
        terminal_basis=TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE, terminal_value_per_share=0.0))
    assert period_total_return(sm_session, other, SRC, date(2024, 3, 27), END).value == pytest.approx(-1.0)


def test_period_starting_after_the_security_ended_has_no_return(sm_session, sid):
    _delisting_case(sm_session, sid)
    StatusStore(sm_session).record(sid, StatusEvidence(
        HistoryStatus.DELISTED, "exchange-notice", EVID, effective_date=GONE,
        terminal_basis=TerminalReturnBasis.FINAL_TRADING_PRICE, terminal_value_per_share=6.0))
    pr = period_total_return(sm_session, sid, SRC, date(2024, 4, 10), END)
    assert pr.value is None and not pr.complete and "before the period starts" in pr.reason


def test_spin_off_without_value_makes_the_period_incomplete(sm_session, sid):
    load(sm_session, sid, [bar(D1, 100.0), bar(D2, 80.0)])
    CorporateActionStore(sm_session).record(sid, act("spin", ActionType.SPIN_OFF, D2))
    pr = period_total_return(sm_session, sid, SRC, D1, D2)
    assert pr.value is None and not pr.complete and "spin-off" in pr.reason
