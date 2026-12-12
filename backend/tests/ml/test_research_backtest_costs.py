"""Transaction costs, the no-fill rule, the result grid and the config of the
research backtest. Expected numbers are computed by hand in the comments."""
from __future__ import annotations

import json
import math
from datetime import date

import pytest

from ml.research_backtest import (
    BacktestConfig,
    Bar,
    ExecutionMode,
    InMemoryBarSource,
    TradingCalendar,
    compute_metrics,
    load_config,
    run_backtest,
    simulate,
)

D1, D2, D3, D4 = date(2024, 7, 1), date(2024, 7, 2), date(2024, 7, 3), date(2024, 7, 5)
S = [D1, D2, D3, D4]
C = 0.001  # 10 bps per side


def _flat(sec="A", px=100.0, sessions=S):
    return {sec: {d: Bar(open=px, close=px) for d in sessions}}


def _run(signals, bars, mode=ExecutionMode.NEXT_CLOSE, cost=10.0, sessions=S, liquidate_at_end=False):
    return simulate(signals=signals, bars=InMemoryBarSource(bars), calendar=TradingCalendar(sessions),
                    execution_mode=mode, cost_bps_per_side=cost, liquidate_at_end=liquidate_at_end)


# ── Costs: per side, on traded notional ───────────────────────────────────


def test_round_trip_pays_ten_bps_on_each_side():
    """Flat price. Buy with all cash on D2, sell everything on D3.

    Buy notional B must satisfy B + c*B = 1  ->  B = 1/1.001.
    After entry NAV = B. Exit: proceeds B, cost c*B  ->  NAV = B*(1-c).
    Total cost = 2*c*B, traded notional = 2*B.
    """
    res = _run({D1: {"A": 1.0}, D2: {}}, _flat())
    b = 1.0 / (1.0 + C)
    assert res.nav == pytest.approx([1.0, b, b * (1.0 - C), b * (1.0 - C)])
    assert res.total_cost == pytest.approx(2 * C * b)
    assert res.traded_notional == pytest.approx(2 * b)
    assert [f.cost for f in res.fills] == pytest.approx([C * b, C * b])
    # turnover = traded / NAV at fill: B/1 on entry, B/B on exit.
    assert res.turnover == pytest.approx(b + 1.0)


def test_holding_costs_nothing():
    """One entry, then three sessions of holding: only the entry is charged
    (turnover-based, not a per-period haircut)."""
    res = _run({D1: {"A": 1.0}}, _flat())
    b = 1.0 / (1.0 + C)
    assert res.nav == pytest.approx([1.0, b, b, b])
    assert res.total_cost == pytest.approx(C * b)
    assert len(res.fills) == 1


def test_cost_is_charged_on_the_traded_part_only():
    """Target 50 %: buy 0.5, cost 0.0005, NAV 0.9995.
    Then target 25 % of 0.9995 = 0.249875: sell 0.5 - 0.249875 = 0.250125,
    cost 0.000250125, NAV 0.999249875."""
    res = _run({D1: {"A": 0.5}, D2: {"A": 0.25}}, _flat())
    assert res.nav == pytest.approx([1.0, 0.9995, 0.999249875, 0.999249875], abs=1e-12)
    assert [f.notional for f in res.fills] == pytest.approx([0.5, -0.250125])
    assert res.total_cost == pytest.approx(0.0005 + 0.000250125)


def test_unchanged_target_trades_nothing():
    res = _run({D1: {"A": 0.5}, D2: {"A": 0.5 / 0.9995}}, _flat())
    # 0.5/0.9995 of NAV 0.9995 is exactly the 0.5 already held.
    assert len(res.fills) == 1 and res.rebalances[1].traded_notional == pytest.approx(0.0, abs=1e-12)


def test_end_of_run_liquidation_charges_the_exit_side():
    res = _run({D1: {"A": 1.0}}, _flat(), liquidate_at_end=True)
    b = 1.0 / (1.0 + C)
    assert res.nav[-1] == pytest.approx(b * (1.0 - C))
    assert res.fills[-1].reason == "end_of_run_liquidation" and res.fills[-1].signal_session is None
    assert res.total_cost == pytest.approx(2 * C * b)


@pytest.mark.parametrize("bps", [5.0, 10.0, 25.0, 50.0])
def test_round_trip_formula_at_every_cost_level(bps):
    c = bps / 1e4
    res = _run({D1: {"A": 1.0}, D2: {}}, _flat(), cost=bps)
    assert res.nav[-1] == pytest.approx((1.0 - c) / (1.0 + c))


# ── No-fill rule ──────────────────────────────────────────────────────────


def test_no_bar_on_the_execution_session_means_no_fill_at_all():
    """A has bars on D1, D3, D4 but none on D2, the execution session of the
    D1 signal. The order is not filled on D2, not at the stale D1 price, and
    not later on D3 or D4."""
    bars = {"A": {D1: Bar(open=100.0, close=100.0), D3: Bar(open=120.0, close=130.0),
                  D4: Bar(open=140.0, close=150.0)}}
    for mode in (ExecutionMode.NEXT_CLOSE, ExecutionMode.NEXT_OPEN):
        res = _run({D1: {"A": 1.0}}, bars, mode=mode)
        assert res.fills == []
        assert res.nav == pytest.approx([1.0, 1.0, 1.0, 1.0])
        (nf,) = res.no_fills
        assert (nf.security_id, nf.signal_session, nf.execution_session, nf.reason) == ("A", D1, D2, "no_bar")
        assert nf.intended_notional == pytest.approx(1.0)
        assert res.total_cost == 0.0


def test_a_later_signal_can_fill_after_a_missed_one():
    bars = {"A": {D1: Bar(close=100.0), D3: Bar(close=130.0), D4: Bar(close=150.0)}}
    res = _run({D1: {"A": 1.0}, D3: {"A": 1.0}}, bars, cost=0.0)
    (fill,) = res.fills
    assert (fill.signal_session, fill.fill_session, fill.price) == (D3, D4, 150.0)
    assert len(res.no_fills) == 1


def test_halted_holding_is_kept_and_buys_are_scaled_to_cash():
    """Hold 50 % A, 50 % cash. Signal: 100 % B. On the execution session A has
    no bar, so the sale of A does not happen. Only the 0.5 cash can buy B:
    the 1.0 buy is scaled by 0.5. No borrowing, A untouched."""
    bars = {"A": {D1: Bar(close=10.0), D2: Bar(close=10.0), D4: Bar(close=10.0)},
            "B": {d: Bar(close=20.0) for d in S}}
    res = _run({D1: {"A": 0.5}, D2: {"B": 1.0}}, bars, cost=0.0)
    assert [(f.security_id, f.fill_session) for f in res.fills] == [("A", D2), ("B", D3)]
    assert res.fills[1].notional == pytest.approx(0.5)
    assert res.rebalances[1].buy_scale == pytest.approx(0.5)
    (nf,) = res.no_fills
    assert (nf.security_id, nf.reason) == ("A", "no_bar") and nf.intended_notional == pytest.approx(-0.5)
    assert res.nav == pytest.approx([1.0, 1.0, 1.0, 1.0])


def test_zero_volume_bar_cannot_fill():
    bars = {"A": {D1: Bar(close=100.0), D2: Bar(open=100.0, close=100.0, volume=0.0), D3: Bar(close=100.0),
                  D4: Bar(close=100.0)}}
    res = _run({D1: {"A": 1.0}}, bars)
    assert res.fills == [] and res.no_fills[0].reason == "not_tradable"


def test_next_open_needs_an_open_price():
    bars = {"A": {D1: Bar(close=100.0), D2: Bar(close=100.0), D3: Bar(close=100.0), D4: Bar(close=100.0)}}
    at_open = _run({D1: {"A": 1.0}}, bars, mode=ExecutionMode.NEXT_OPEN)
    assert at_open.fills == [] and at_open.no_fills[0].reason == "no_open_price"
    at_close = _run({D1: {"A": 1.0}}, bars, mode=ExecutionMode.NEXT_CLOSE)
    assert len(at_close.fills) == 1


def test_missing_bar_of_a_held_security_keeps_the_last_mark():
    """Held A has no bar on D3: valued at the D2 close that day, then at the
    D4 close when it trades again."""
    bars = {"A": {D1: Bar(close=100.0), D2: Bar(close=100.0), D4: Bar(close=120.0)}}
    res = _run({D1: {"A": 1.0}}, bars, cost=0.0)
    assert res.nav == pytest.approx([1.0, 1.0, 1.0, 1.2])
    assert res.stale_mark_days == 1


# ── Grid: execution mode x cost level ─────────────────────────────────────


def _trend_bars():
    return {"A": {D1: Bar(open=100.0, close=100.0), D2: Bar(open=100.0, close=100.0),
                  D3: Bar(open=105.0, close=110.0), D4: Bar(open=108.0, close=110.0)}}


def test_grid_reports_both_modes_at_every_cost_level():
    """Signals: long A at the D1 close, flat at the D3 close.

    next_close: buy at 100 (D2 close), sell at 110 (D4 close): gross +10 %,
      net at c per side = 1.1 * (1-c)/(1+c) - 1.
    next_open:  buy at 100 (D2 open), sell at 108 (D4 open): gross +8 %,
      net = 1.08 * (1-c)/(1+c) - 1.
    """
    rep = run_backtest(signals={D1: {"A": 1.0}, D3: {}}, bars=InMemoryBarSource(_trend_bars()),
                       calendar=TradingCalendar(S))
    assert [(c.execution_mode, c.cost_bps_per_side) for c in rep.cells] == [
        ("next_close", 10.0), ("next_close", 5.0), ("next_close", 25.0), ("next_close", 50.0),
        ("next_open", 10.0), ("next_open", 5.0), ("next_open", 25.0), ("next_open", 50.0),
    ]
    for mode, gross in (("next_close", 0.10), ("next_open", 0.08)):
        nets = []
        for bps in (5.0, 10.0, 25.0, 50.0):
            c = bps / 1e4
            h = rep.cell(mode, bps).headline
            assert h.gross["total_return"] == pytest.approx(gross)
            assert h.net["total_return"] == pytest.approx((1 + gross) * (1 - c) / (1 + c) - 1)
            assert h.cost_drag == pytest.approx(gross - h.net["total_return"])
            assert h.turnover == pytest.approx(1.0 / (1.0 + c) + 1.0)
            assert h.n_fills == 2 and h.n_no_fills == 0
            nets.append(h.net["total_return"])
        assert nets == sorted(nets, reverse=True)

    base = rep.base_cell
    assert (base.execution_mode, base.cost_bps_per_side) == ("next_close", 10.0)
    assert rep.estimated is False and base.failure_loss_sensitivity == {}
    assert base.headline.failure_loss_assumption is None


def test_report_carries_its_config_and_is_json_serialisable():
    cfg = BacktestConfig()
    rep = run_backtest(signals={D1: {"A": 1.0}, D3: {}}, bars=InMemoryBarSource(_trend_bars()),
                       calendar=TradingCalendar(S), config=cfg)
    d = json.loads(json.dumps(rep.to_dict()))
    assert d["config"] == cfg.to_dict()
    assert d["config_version"] == "research-backtest/1.0.0" and d["config_hash"] == cfg.config_hash()
    assert d["costs_provisional"] is True
    assert len(d["cells"]) == 8 and len(d["side_by_side"]) == 8
    assert "next trading session" in d["timing_convention"]

    gate = json.loads(json.dumps(rep.gate_payload()))
    assert gate["schema"] == "research_backtest.gate_payload/1"
    assert gate["base"]["execution_mode"] == "next_close" and gate["base"]["cost_bps_per_side"] == 10.0
    assert gate["base"]["net_total_return"] == pytest.approx(1.1 * 0.999 / 1.001 - 1)
    assert gate["base"]["gross_total_return"] == pytest.approx(0.10)
    assert [r["execution_mode"] for r in gate["execution_comparison"]] == ["next_close", "next_open"]
    assert [r["cost_bps_per_side"] for r in gate["cost_sensitivity"]] == [10.0, 5.0, 25.0, 50.0]
    assert gate["estimated"] is False and gate["failure_loss_sensitivity"] == []
    assert gate["config_hash"] == cfg.config_hash() and gate["costs_provisional"] is True


def test_metrics_by_hand():
    """NAV 1 -> 1.1 -> 0.99. Returns +10 %, -10 %: mean 0, sample variance
    (0.01 + 0.01) / 1 = 0.02. Total -1 %. Peak 1.1, trough 0.99: drawdown -10 %."""
    m = compute_metrics([1.1, 0.99], periods_per_year=252)
    assert m["n_sessions"] == 2
    assert m["total_return"] == pytest.approx(-0.01)
    assert m["max_drawdown"] == pytest.approx(-0.10)
    assert m["annualized_volatility"] == pytest.approx(math.sqrt(0.02) * math.sqrt(252))
    assert m["sharpe"] == pytest.approx(0.0, abs=1e-9)
    assert m["annualized_return"] == pytest.approx(0.99 ** 126 - 1)
    flat = compute_metrics([1.0, 1.0, 1.0])
    assert flat["sharpe"] is None and flat["max_drawdown"] == 0.0


# ── Config ────────────────────────────────────────────────────────────────


def test_default_config_is_the_owner_approved_provisional_base_case():
    cfg = BacktestConfig()
    assert cfg.base_mode is ExecutionMode.NEXT_CLOSE
    assert cfg.comparison_modes == (ExecutionMode.NEXT_OPEN,)
    assert cfg.base_cost_bps_per_side == 10.0
    assert cfg.sensitivity_cost_bps_per_side == (5.0, 25.0, 50.0)
    assert cfg.costs_provisional is True and cfg.status == "provisional"
    assert cfg.estimated_failure_loss_scenarios == (-0.30, -0.50, -0.75, -1.00)


def test_yaml_config_matches_the_code_defaults():
    assert load_config() == BacktestConfig()
    assert load_config().config_hash() == BacktestConfig().config_hash()


def test_config_hash_tracks_the_assumptions():
    assert BacktestConfig().config_hash() == BacktestConfig().config_hash()
    assert BacktestConfig(base_cost_bps_per_side=12.0).config_hash() != BacktestConfig().config_hash()


def test_a_single_assumed_failure_loss_is_rejected():
    with pytest.raises(ValueError, match="single assumed loss"):
        BacktestConfig(estimated_failure_loss_scenarios=(-0.30,), headline_failure_loss=-0.30)
    with pytest.raises(ValueError, match="single assumed loss"):
        BacktestConfig.from_dict({"terminal": {"estimated_failure_loss_scenarios": [-0.3, -0.3],
                                               "headline_failure_loss": -0.3}})


def test_config_rejects_bad_values():
    with pytest.raises(ValueError):
        BacktestConfig(base_cost_bps_per_side=-1.0)
    with pytest.raises(ValueError):
        BacktestConfig(headline_failure_loss=-0.4)
    with pytest.raises(ValueError):
        BacktestConfig(comparison_modes=(ExecutionMode.NEXT_CLOSE,))
    with pytest.raises(ValueError, match="unknown config keys"):
        BacktestConfig.from_dict({"cost_bps": 10})
