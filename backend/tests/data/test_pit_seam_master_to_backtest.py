"""Seam: security master (#234) -> research backtest (#233), real classes on both sides.

The history adapter is driven through the backtest's real ``SecurityStatus`` /
``TerminalEvidence`` types and its real ``resolve_terminal_outcome`` and
``simulate``; the bar source reads the real ``RawPriceStore`` and
``total_return_frame``.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta

import pytest

from data.security_master.adapters import BacktestHistoryAdapter
from data.security_master.corporate_actions import ActionType, CorporateActionRecord, CorporateActionStore
from data.security_master.raw_prices import RawBar, RawPriceStore
from data.security_master.registry import SecurityRegistry
from data.security_master.research_bridge import (BarBasisError, TotalReturnBarSource, backtest_history_adapter,
                                                  point_in_time_signals)
from data.security_master.returns import total_return_frame
from data.security_master.status import HistoryStatus, StatusEvidence, StatusStore, TerminalReturnBasis
from ml.research_backtest import (Bar, ExecutionMode, HistoryStatusProvider, SecurityStatus, TerminalBasis,
                                  TerminalEvidence, TerminalEvidenceProvider, Treatment, resolve_terminal_outcome,
                                  simulate)
from ml.research_backtest import terminal as bt

SRC = "vendor:raw"
B = TerminalReturnBasis
AS_OF = date(2024, 6, 28)


def sessions(start: date, n: int):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def add_bars(session, sid, days, close_of, *, volume=1000.0):
    RawPriceStore(session).append_bars(
        sid, SRC, [RawBar(d, close_of(i) - 0.5, close_of(i) + 1, close_of(i) - 1, close_of(i), volume)
                   for i, d in enumerate(days)],
        price_basis="raw", recorded_at=datetime(2024, 1, 1))


@pytest.fixture
def sid(sm_session):
    return SecurityRegistry(sm_session).create_security("test")


# ---------------------------------------------------------------------------
# History status and terminal evidence
# ---------------------------------------------------------------------------

def test_the_bridge_adapter_satisfies_both_backtest_protocols_with_the_backtest_types(sm_session, sid):
    days = sessions(date(2024, 3, 1), 5)
    add_bars(sm_session, sid, days, lambda i: 8.0)
    StatusStore(sm_session).record(sid, StatusEvidence(
        HistoryStatus.DELISTED, "exchange-notice", date(2024, 4, 1), effective_date=days[-1], failure_confirmed=True))
    adapter = backtest_history_adapter(sm_session, AS_OF, SRC)
    status_provider: HistoryStatusProvider = adapter
    evidence_provider: TerminalEvidenceProvider = adapter

    st = status_provider.get_status(sid)
    assert isinstance(st, SecurityStatus)
    assert st.status is bt.HistoryStatus.DELISTED                 # an enum member, compared by identity
    assert st.is_confirmed_failure and st.evidence_source == "exchange-notice"
    assert evidence_provider.get_terminal_evidence(sid) == ()
    assert status_provider.get_status("QS999999999") is None
    with pytest.raises(ValueError):
        backtest_history_adapter(sm_session, AS_OF, "")


@pytest.mark.parametrize("master_status, backtest_status", [
    (HistoryStatus.ACTIVE, bt.HistoryStatus.ACTIVE),
    (HistoryStatus.MISSING_DATA, bt.HistoryStatus.MISSING_DATA),
    (HistoryStatus.DELISTED, bt.HistoryStatus.DELISTED),
    (HistoryStatus.ACQUIRED_MERGED, bt.HistoryStatus.ACQUIRED),
    (HistoryStatus.BANKRUPT, bt.HistoryStatus.BANKRUPT),
])
def test_every_recorded_status_arrives_as_the_matching_backtest_member(sm_session, sid, master_status, backtest_status):
    terminal = master_status in (HistoryStatus.DELISTED, HistoryStatus.ACQUIRED_MERGED, HistoryStatus.BANKRUPT)
    StatusStore(sm_session).record(sid, StatusEvidence(
        master_status, "a-source", date(2024, 4, 1), effective_date=date(2024, 3, 28) if terminal else None))
    st = backtest_history_adapter(sm_session, AS_OF, SRC).get_status(sid)
    assert st.status is backtest_status
    assert st.is_confirmed_failure is (master_status is HistoryStatus.BANKRUPT)


def test_no_evidence_is_unresolved_on_both_sides_and_is_held_never_failed(sm_session, sid):
    adapter = backtest_history_adapter(sm_session, AS_OF, SRC)
    st = adapter.get_status(sid)
    assert st.status is bt.HistoryStatus.UNRESOLVED and st.evidence_source is None
    out = resolve_terminal_outcome(st, adapter.get_terminal_evidence(sid))
    assert (out.treatment, out.estimated, out.confirmed_failure) == (Treatment.HELD_AT_LAST_MARK, True, False)


CASES = [
    # evidence rows recorded (basis, value) -> the basis both packages must choose
    ([(B.SHAREHOLDER_RECOVERY_VALUE, 0.4)], "shareholder_recovery_value"),
    ([(B.SHAREHOLDER_RECOVERY_VALUE, 0.4), (B.FINAL_TRADING_PRICE, 1.0)], "final_trading_price"),
    ([(B.FINAL_TRADING_PRICE, 1.0), (B.SHAREHOLDER_RECOVERY_VALUE, 0.4), (B.VERIFIED_DELISTING_RETURN, -0.9)],
     "verified_delisting_return"),
    ([], "unavailable"),
]


@pytest.mark.parametrize("rows, expected_basis", CASES)
def test_both_packages_pick_the_same_terminal_basis_and_the_same_return(sm_session, sid, rows, expected_basis):
    days = sessions(date(2024, 3, 1), 5)
    add_bars(sm_session, sid, days, lambda i: 8.0 + i)             # last raw close 12.0
    store = StatusStore(sm_session)
    gone = days[-1]
    store.record(sid, StatusEvidence(HistoryStatus.BANKRUPT, "court-docket", date(2024, 4, 1), effective_date=gone))
    for n, (basis, value) in enumerate(rows):
        kw = {"terminal_return": value} if basis is B.VERIFIED_DELISTING_RETURN else {"terminal_value_per_share": value}
        store.record(sid, StatusEvidence(HistoryStatus.BANKRUPT, f"source-{n}", date(2024, 4, 2 + n),
                                         effective_date=gone, terminal_basis=basis, **kw))
    master = store.status_as_of(sid, AS_OF, price_source=SRC).terminal
    adapter = backtest_history_adapter(sm_session, AS_OF, SRC)
    evidence = adapter.get_terminal_evidence(sid)
    assert all(isinstance(e, TerminalEvidence) and isinstance(e.kind, TerminalBasis) for e in evidence)
    out = resolve_terminal_outcome(adapter.get_status(sid), evidence)

    assert out.basis.value == master.basis.value == expected_basis
    if expected_basis == "unavailable":
        assert master.value is None and out.terminal_return is None
        assert (out.treatment, out.estimated) == (Treatment.FAILURE_SENSITIVITY, True)   # bankrupt: a confirmed failure
    else:
        assert out.terminal_return == pytest.approx(master.value)
        assert (out.treatment, out.estimated, out.evidence_source) == (Treatment.EVIDENCE, False, master.evidence_source)
        assert out.rejected == ()


def test_plain_string_rows_do_not_work_with_the_backtest_which_is_why_the_bridge_exists(sm_session, sid):
    add_bars(sm_session, sid, sessions(date(2024, 3, 1), 5), lambda i: 8.0)
    store = StatusStore(sm_session)
    store.record(sid, StatusEvidence(HistoryStatus.BANKRUPT, "otc-quote", date(2024, 4, 8), effective_date=date(2024, 3, 7),
                                     terminal_basis=B.FINAL_TRADING_PRICE, terminal_value_per_share=1.0))
    neutral = BacktestHistoryAdapter(sm_session, AS_OF, SRC)       # no factories: plain strings
    row = neutral.get_status(sid)
    assert row.status == "bankrupt" and not isinstance(row, SecurityStatus)
    with pytest.raises(AttributeError):                            # no is_confirmed_failure on the neutral row
        resolve_terminal_outcome(row, neutral.get_terminal_evidence(sid))
    # Even with a real status, string-kind evidence is invisible to the identity comparison.
    real_status = backtest_history_adapter(sm_session, AS_OF, SRC).get_status(sid)
    lost = resolve_terminal_outcome(real_status, neutral.get_terminal_evidence(sid))
    assert lost.basis is TerminalBasis.UNAVAILABLE and lost.estimated
    kept = resolve_terminal_outcome(real_status, backtest_history_adapter(sm_session, AS_OF, SRC).get_terminal_evidence(sid))
    assert kept.basis is TerminalBasis.FINAL_TRADING_PRICE and kept.terminal_return == pytest.approx(1.0 / 8.0 - 1.0)


# ---------------------------------------------------------------------------
# Bar source
# ---------------------------------------------------------------------------

def split_world(session, sid):
    """40 sessions, raw close 100 + i, a 2-for-1 split on session 20 (raw price halves)
    and a cash dividend of 1.0 on session 30 that became known on session 33."""
    days = sessions(date(2024, 1, 2), 40)
    add_bars(session, sid, days, lambda i: (100.0 + i) / (2.0 if i >= 20 else 1.0))
    actions = CorporateActionStore(session)
    actions.record(sid, CorporateActionRecord("split-1", ActionType.SPLIT, days[20], days[10], "test", ratio=2.0))
    actions.record(sid, CorporateActionRecord("div-1", ActionType.CASH_DIVIDEND, days[30], days[33], "test",
                                              cash_amount=1.0))
    return days


def test_bar_source_puts_open_and_close_on_one_total_return_basis(sm_session, sid):
    days = split_world(sm_session, sid)
    bars = TotalReturnBarSource(sm_session, SRC, days[-1])
    raw = {b.bar_date: b for b in RawPriceStore(sm_session).get_bars(sid, SRC)}
    frame = total_return_frame(sm_session, sid, SRC, days[-1]).set_index("date")

    for d in days:
        bar = bars.bar(sid, d)
        assert isinstance(bar, Bar) and bar.volume == 1000.0
        assert bar.open / bar.close == pytest.approx(raw[d].open / raw[d].close)     # same factor on both
        assert bar.close == pytest.approx(frame.loc[d, "adj_close"])
    # A ratio of two closes is the total return between them: no -50 % at the split,
    # and the dividend is in the ex-date return.
    for i in range(1, len(days)):
        ratio = bars.bar(sid, days[i]).close / bars.bar(sid, days[i - 1]).close - 1.0
        assert ratio == pytest.approx(frame.loc[days[i], "total_return"])
    assert abs(bars.bar(sid, days[20]).close / bars.bar(sid, days[19]).close - 1.0) < 0.02
    assert bars.bar(sid, days[30]).close / bars.bar(sid, days[29]).close - 1.0 == pytest.approx(
        (raw[days[30]].close + 1.0) / raw[days[29]].close - 1.0)
    # The last bar is on the raw basis: the reference price of terminal evidence is the same number.
    assert bars.bar(sid, days[-1]).close == raw[days[-1]].close
    assert bars.last_session(sid) == days[-1] and bars.bar(sid, days[-1] + timedelta(days=7)) is None
    assert bars.sessions([sid]) == days and bars.calendar([sid]).sessions == tuple(days)


def test_bar_source_reads_nothing_dated_or_known_after_its_as_of(sm_session, sid):
    days = split_world(sm_session, sid)
    early = TotalReturnBarSource(sm_session, SRC, days[32])        # the dividend is not known yet
    late = early.known_on(days[33])
    assert early.last_session(sid) == days[32] and early.bar(sid, days[33]) is None
    step = lambda b: b.bar(sid, days[30]).close / b.bar(sid, days[29]).close - 1.0   # noqa: E731
    raw = {b.bar_date: b for b in RawPriceStore(sm_session).get_bars(sid, SRC)}
    assert step(early) == pytest.approx(raw[days[30]].close / raw[days[29]].close - 1.0)
    assert step(late) == pytest.approx((raw[days[30]].close + 1.0) / raw[days[29]].close - 1.0)


def test_bar_source_fails_closed(sm_session, sid):
    days = sessions(date(2024, 1, 2), 5)
    add_bars(sm_session, sid, days, lambda i: 10.0 + i)
    bars = TotalReturnBarSource(sm_session, SRC, days[-1])
    with pytest.raises(KeyError):
        bars.bar("QS999999999", days[0])                           # unknown ID is not "no bar"
    with pytest.raises(ValueError):
        TotalReturnBarSource(sm_session, "", days[-1])
    empty = SecurityRegistry(sm_session).create_security("test")
    assert bars.bar(empty, days[0]) is None and bars.last_session(empty) is None
    # A spin-off whose value nobody recorded: the adjusted series is undefined, not unadjusted.
    CorporateActionStore(sm_session).record(sid, CorporateActionRecord(
        "spin-1", ActionType.SPIN_OFF, days[2], days[0], "test"))
    with pytest.raises(BarBasisError):
        TotalReturnBarSource(sm_session, SRC, days[-1]).bar(sid, days[0])
    assert TotalReturnBarSource(sm_session, SRC, days[1]).bar(sid, days[0]).close == 10.0   # before it applies


def test_a_signal_sees_prices_as_they_could_be_computed_on_its_own_date(sm_session, sid):
    days = split_world(sm_session, sid)
    bars = TotalReturnBarSource(sm_session, SRC, days[-1])
    calendar = bars.calendar([sid])
    seen = {}

    def strategy(view):
        hist = dict(view.history(sid))
        if days[30] in hist:
            seen[view.as_of] = hist[days[30]].close / hist[days[29]].close - 1.0
        return None

    assert point_in_time_signals(strategy, bars, calendar, [days[31], days[32], days[33], days[34]]) == {}
    raw = {b.bar_date: b for b in RawPriceStore(sm_session).get_bars(sid, SRC)}
    price_only = raw[days[30]].close / raw[days[29]].close - 1.0
    with_dividend = (raw[days[30]].close + 1.0) / raw[days[29]].close - 1.0
    assert [seen[d] for d in (days[31], days[32])] == [pytest.approx(price_only)] * 2
    assert [seen[d] for d in (days[33], days[34])] == [pytest.approx(with_dividend)] * 2
    with pytest.raises(ValueError):
        point_in_time_signals(strategy, bars, calendar, [days[-1] + timedelta(days=1)])


# ---------------------------------------------------------------------------
# Both together in the real engine
# ---------------------------------------------------------------------------

def test_the_engine_realises_the_same_terminal_return_the_security_master_reports(sm_session):
    reg = SecurityRegistry(sm_session)
    alive, dead = reg.create_security("test"), reg.create_security("test")
    days = sessions(date(2024, 1, 2), 30)
    add_bars(sm_session, alive, days, lambda i: 50.0)
    add_bars(sm_session, dead, days[:15], lambda i: 20.0 - 0.5 * i)          # last raw close 13.0
    StatusStore(sm_session).record(dead, StatusEvidence(
        HistoryStatus.ACQUIRED_MERGED, "merger-close-8k", days[16], effective_date=days[14],
        terminal_basis=B.SHAREHOLDER_RECOVERY_VALUE, terminal_value_per_share=14.3))
    as_of = days[-1]
    bars = TotalReturnBarSource(sm_session, SRC, as_of)
    history = backtest_history_adapter(sm_session, as_of, SRC)
    master = StatusStore(sm_session).status_as_of(dead, as_of, price_source=SRC).terminal
    assert master.value == pytest.approx(14.3 / 13.0 - 1.0)

    sim = simulate(signals={days[0]: {alive: 0.5, dead: 0.5}}, bars=bars, calendar=bars.calendar([alive, dead]),
                   execution_mode=ExecutionMode.NEXT_CLOSE, cost_bps_per_side=0.0, status_provider=history,
                   evidence_provider=history)
    (event,) = sim.terminal_events
    assert (event.security_id, event.session, event.status) == (dead, days[15], "acquired")
    assert (event.basis, event.treatment, event.estimated) == ("shareholder_recovery_value", "evidence", False)
    assert event.terminal_return == pytest.approx(master.value)
    assert event.evidence_source == master.evidence_source == "merger-close-8k"
    # Bought at 19.5 on the second session, paid out 14.3 a share; the other half did not move.
    assert sim.nav[-1] == pytest.approx(0.5 + 0.5 * 14.3 / 19.5)
    assert math.isclose(sim.total_cost, 0.0)
