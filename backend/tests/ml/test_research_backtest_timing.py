"""Timing of the research backtest: signal at the close of t, fill on the next
trading session, and no way for a signal to see its execution bar.

Every expected number is computed by hand in the comments. No network, no DB.
"""
from __future__ import annotations

from datetime import date

import pytest

from ml.research_backtest import (
    Bar,
    ExecutionMode,
    InMemoryBarSource,
    LookaheadError,
    TradingCalendar,
    generate_signals,
    simulate,
)

# Mon 1 Jul, Tue 2 Jul, Wed 3 Jul 2024; Thu 4 Jul is a US market holiday;
# Fri 5 Jul; then the weekend; Mon 8 Jul.
D1, D2, D3 = date(2024, 7, 1), date(2024, 7, 2), date(2024, 7, 3)
HOLIDAY = date(2024, 7, 4)
D4, D5 = date(2024, 7, 5), date(2024, 7, 8)


def _run(signals, bars, sessions, mode, cost=0.0, **kw):
    kw.setdefault("liquidate_at_end", False)
    return simulate(signals=signals, bars=bars, calendar=TradingCalendar(sessions),
                    execution_mode=mode, cost_bps_per_side=cost, **kw)


def _rising():
    return InMemoryBarSource({"A": {
        D1: Bar(open=99.0, close=100.0),
        D2: Bar(open=104.0, close=110.0),
        D3: Bar(open=115.0, close=121.0),
    }})


def test_next_close_fill_earns_nothing_before_the_fill():
    """Signal at the D1 close (100). Base case fills at the D2 CLOSE (110).

    The 100 -> 110 move happens before the fill, so it is not earned:
    NAV = 1 on D1, 1 on D2 (just bought at 110), 121/110 = 1.10 on D3.
    Filling at the signal bar's own close would have shown 1.21.
    """
    res = _run({D1: {"A": 1.0}}, _rising(), [D1, D2, D3], ExecutionMode.NEXT_CLOSE)
    assert res.nav == pytest.approx([1.0, 1.0, 1.10])
    (fill,) = res.fills
    assert (fill.signal_session, fill.fill_session, fill.price) == (D1, D2, 110.0)
    assert fill.notional == pytest.approx(1.0)


def test_next_open_fill_uses_the_next_session_open():
    """Same signal, comparison mode: fill at the D2 OPEN (104).

    NAV = 1 on D1, 110/104 on D2, 121/104 on D3.
    """
    res = _run({D1: {"A": 1.0}}, _rising(), [D1, D2, D3], ExecutionMode.NEXT_OPEN)
    assert res.nav == pytest.approx([1.0, 110.0 / 104.0, 121.0 / 104.0])
    (fill,) = res.fills
    assert (fill.signal_session, fill.fill_session, fill.price) == (D1, D2, 104.0)


@pytest.mark.parametrize("mode", [ExecutionMode.NEXT_CLOSE, ExecutionMode.NEXT_OPEN])
def test_every_fill_is_on_the_session_after_its_signal(mode):
    sessions = [D1, D2, D3, D4, D5]
    bars = InMemoryBarSource({
        "A": {d: Bar(open=10.0 + i, close=11.0 + i) for i, d in enumerate(sessions)},
        "B": {d: Bar(open=20.0 - i, close=19.0 - i) for i, d in enumerate(sessions)},
    })
    cal = TradingCalendar(sessions)
    signals = {D1: {"A": 1.0}, D2: {"A": 0.5, "B": 0.5}, D3: {"B": 1.0}, D4: {}}
    res = _run(signals, bars, sessions, mode, cost=10.0)
    assert len(res.fills) >= 6
    for f in res.fills:
        assert f.fill_session > f.signal_session
        assert f.fill_session == cal.next_session(f.signal_session)
    for r in res.rebalances:
        assert r.fill_session == cal.next_session(r.signal_session)


def test_next_session_skips_the_holiday_and_the_weekend():
    """Signal on Wed 3 Jul fills on Fri 5 Jul (4 Jul is not a session).
    Signal on Fri 5 Jul fills on Mon 8 Jul."""
    sessions = [D3, D4, D5]
    cal = TradingCalendar(sessions)
    assert cal.next_session(D3) == D4
    assert cal.next_session(HOLIDAY) == D4
    assert cal.next_session(D4) == D5
    assert cal.next_session(D5) is None
    bars = InMemoryBarSource({"A": {d: Bar(open=10.0, close=10.0) for d in sessions}})
    res = _run({D3: {"A": 1.0}, D4: {}}, bars, sessions, ExecutionMode.NEXT_CLOSE)
    assert [(f.signal_session, f.fill_session) for f in res.fills] == [(D3, D4), (D4, D5)]


def test_signal_must_be_stamped_on_a_session():
    bars = InMemoryBarSource({"A": {d: Bar(close=10.0) for d in (D3, D4)}})
    with pytest.raises(ValueError, match="not a trading session"):
        _run({HOLIDAY: {"A": 1.0}}, bars, [D3, D4], ExecutionMode.NEXT_CLOSE)


def test_signal_on_the_last_session_is_never_executed():
    bars = InMemoryBarSource({"A": {d: Bar(close=10.0) for d in (D1, D2)}})
    res = _run({D2: {"A": 1.0}}, bars, [D1, D2], ExecutionMode.NEXT_CLOSE)
    assert res.fills == [] and res.unexecuted_signals == [D2]
    assert res.nav == pytest.approx([1.0, 1.0])


@pytest.mark.parametrize("weights", [{"A": -0.1}, {"A": 0.7, "B": 0.4}, {"A": float("nan")}])
def test_invalid_target_weights_are_rejected(weights):
    bars = InMemoryBarSource({"A": {d: Bar(close=10.0) for d in (D1, D2)}})
    with pytest.raises(ValueError):
        _run({D1: weights}, bars, [D1, D2], ExecutionMode.NEXT_CLOSE)


# ── A signal cannot use its execution bar or anything later ───────────────


def test_point_in_time_view_refuses_the_execution_bar():
    bars = _rising()
    cal = TradingCalendar([D1, D2, D3])

    def cheats(view):
        nxt = cal.next_session(view.as_of)
        return {"A": 1.0} if nxt and view.bar("A", nxt).close > 0 else None

    with pytest.raises(LookaheadError):
        generate_signals(cheats, bars, cal, [D1])


def test_point_in_time_view_exposes_history_only_through_as_of():
    bars = _rising()
    cal = TradingCalendar([D1, D2, D3])
    seen = {}

    def record(view):
        seen[view.as_of] = ([s for s, _ in view.history("A")], view.sessions())
        return None

    generate_signals(record, bars, cal)
    assert seen[D1] == ([D1], (D1,))
    assert seen[D2] == ([D1, D2], (D1, D2))


def _momentum(view):
    """Long A when its latest close is above the previous one, else cash."""
    h = view.history("A")
    if len(h) < 2:
        return None
    return {"A": 1.0} if h[-1][1].close > h[-2][1].close else {}


def test_signals_do_not_change_when_the_execution_bar_or_later_bars_change():
    """For every signal session t, rewrite every bar dated after t (the
    execution bar included) and check the signal at t is identical. Then
    rewrite the bar AT t to show the check can fail."""
    sessions = [D1, D2, D3, D4, D5]
    closes = [100.0, 101.0, 99.0, 103.0, 102.0]
    base = {d: Bar(open=c - 0.5, close=c) for d, c in zip(sessions, closes)}
    cal = TradingCalendar(sessions)
    original = generate_signals(_momentum, InMemoryBarSource({"A": base}), cal)
    assert original == {D2: {"A": 1.0}, D3: {}, D4: {"A": 1.0}, D5: {}}

    for t in sessions:
        future_rewritten = {
            d: (b if d <= t else Bar(open=b.open * 7.0, close=1.0 if b.close > 50 else 500.0))
            for d, b in base.items()
        }
        again = generate_signals(_momentum, InMemoryBarSource({"A": future_rewritten}), cal, [t])
        assert again.get(t) == original.get(t)

    at_t = dict(base)
    at_t[D2] = Bar(open=90.0, close=90.0)   # D2 close now below D1's
    assert generate_signals(_momentum, InMemoryBarSource({"A": at_t}), cal, [D2]) == {D2: {}}


def test_result_up_to_the_signal_session_ignores_the_execution_bar():
    """Changing the D2 bar (the execution bar of the D1 signal) changes the
    fill price, never the order: same security, same signal date, and the
    NAV through D1 is untouched."""
    a = _rising()
    b = InMemoryBarSource({"A": {
        D1: Bar(open=99.0, close=100.0), D2: Bar(open=50.0, close=55.0), D3: Bar(open=60.0, close=66.0),
    }})
    ra = _run({D1: {"A": 1.0}}, a, [D1, D2, D3], ExecutionMode.NEXT_CLOSE)
    rb = _run({D1: {"A": 1.0}}, b, [D1, D2, D3], ExecutionMode.NEXT_CLOSE)
    assert ra.nav[0] == rb.nav[0] == 1.0
    assert (ra.fills[0].security_id, ra.fills[0].signal_session, ra.fills[0].fill_session) == \
           (rb.fills[0].security_id, rb.fills[0].signal_session, rb.fills[0].fill_session)
    assert (ra.fills[0].price, rb.fills[0].price) == (110.0, 55.0)
    # 121/110 and 66/55: each earns only its own post-fill return.
    assert ra.nav[-1] == pytest.approx(1.10) and rb.nav[-1] == pytest.approx(1.20)
