"""Terminal returns of positions whose security stopped trading: the evidence
priority rule, the estimated flag, the confirmed-failure loss sensitivity and
the separate treatment of unresolved cases. Hand-computed, in-memory fakes."""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import pytest

from ml.research_backtest import (
    BacktestConfig,
    Bar,
    ExecutionMode,
    HistoryStatus,
    InMemoryBarSource,
    InMemoryEvidenceProvider,
    InMemoryStatusProvider,
    SecurityStatus,
    TerminalBasis,
    TerminalEvidence,
    TradingCalendar,
    Treatment,
    exposure_of,
    resolve_terminal_outcome,
    run_backtest,
    simulate,
)

D1, D2, D3, D4 = date(2024, 7, 1), date(2024, 7, 2), date(2024, 7, 3), date(2024, 7, 5)
S = [D1, D2, D3, D4]

BANKRUPT = SecurityStatus("A", HistoryStatus.BANKRUPT, effective_date=D2, evidence_source="fake-status")
DELISTING_RETURN = TerminalEvidence(TerminalBasis.VERIFIED_DELISTING_RETURN, -0.60, "fake-delisting-file",
                                    verified=True)
FINAL_PRICE = TerminalEvidence(TerminalBasis.FINAL_TRADING_PRICE, 2.0, "fake-final-print", reference_price=10.0)
RECOVERY = TerminalEvidence(TerminalBasis.SHAREHOLDER_RECOVERY_VALUE, 0.5, "fake-plan-of-reorganisation",
                            reference_price=10.0)


# ── Priority rule ─────────────────────────────────────────────────────────


def test_priority_1_verified_delisting_return_wins():
    out = resolve_terminal_outcome(BANKRUPT, [RECOVERY, FINAL_PRICE, DELISTING_RETURN])
    assert out.basis is TerminalBasis.VERIFIED_DELISTING_RETURN
    assert out.terminal_return == pytest.approx(-0.60)
    assert out.evidence_source == "fake-delisting-file"
    assert out.estimated is False and out.treatment is Treatment.EVIDENCE


def test_priority_2_final_trading_price_when_no_verified_delisting_return():
    """Final print 2.0 against a last regular close of 10.0: 2/10 - 1 = -80 %."""
    unverified = TerminalEvidence(TerminalBasis.VERIFIED_DELISTING_RETURN, -0.10, "rumour", verified=False)
    out = resolve_terminal_outcome(BANKRUPT, [RECOVERY, unverified, FINAL_PRICE])
    assert out.basis is TerminalBasis.FINAL_TRADING_PRICE
    assert out.terminal_return == pytest.approx(-0.80)
    assert out.evidence_source == "fake-final-print"
    assert ("verified_delisting_return", "rumour", "delisting return is not verified") in out.rejected


def test_priority_3_shareholder_recovery_value():
    """Recovery 0.5 per share against a last close of 10.0: -95 %."""
    out = resolve_terminal_outcome(BANKRUPT, [RECOVERY])
    assert out.basis is TerminalBasis.SHAREHOLDER_RECOVERY_VALUE
    assert out.terminal_return == pytest.approx(-0.95)
    assert out.evidence_source == "fake-plan-of-reorganisation" and out.estimated is False


def test_priority_4_unavailable_is_estimated():
    out = resolve_terminal_outcome(BANKRUPT, [])
    assert out.basis is TerminalBasis.UNAVAILABLE and out.terminal_return is None
    assert out.estimated is True and out.confirmed_failure is True
    assert out.treatment is Treatment.FAILURE_SENSITIVITY and out.evidence_source is None


@pytest.mark.parametrize("bad,reason", [
    (TerminalEvidence(TerminalBasis.FINAL_TRADING_PRICE, 2.0, "", reference_price=10.0), "no evidence source"),
    (TerminalEvidence(TerminalBasis.FINAL_TRADING_PRICE, 2.0, "src"), "reference_price"),
    (TerminalEvidence(TerminalBasis.SHAREHOLDER_RECOVERY_VALUE, -1.0, "src", reference_price=10.0), "negative"),
    (TerminalEvidence(TerminalBasis.VERIFIED_DELISTING_RETURN, -1.5, "src", verified=True), "below -100%"),
    (TerminalEvidence(TerminalBasis.VERIFIED_DELISTING_RETURN, float("nan"), "src", verified=True), "finite"),
])
def test_unusable_evidence_is_rejected_with_a_reason(bad, reason):
    out = resolve_terminal_outcome(BANKRUPT, [bad])
    assert out.basis is TerminalBasis.UNAVAILABLE and out.estimated is True
    assert len(out.rejected) == 1 and reason in out.rejected[0][2]


def test_only_confirmed_failures_get_the_failure_treatment():
    def treat(status, **kw):
        return resolve_terminal_outcome(SecurityStatus("A", status, **kw), [])

    assert treat(HistoryStatus.BANKRUPT).treatment is Treatment.FAILURE_SENSITIVITY
    assert treat(HistoryStatus.DELISTED, failure_confirmed=True).treatment is Treatment.FAILURE_SENSITIVITY
    for status in (HistoryStatus.DELISTED, HistoryStatus.ACQUIRED, HistoryStatus.UNRESOLVED,
                   HistoryStatus.MISSING_DATA, HistoryStatus.ACTIVE):
        out = treat(status)
        assert out.treatment is Treatment.HELD_AT_LAST_MARK
        assert out.confirmed_failure is False and out.estimated is True and out.terminal_return is None


def test_status_is_not_re_derived_from_evidence():
    """An unresolved security stays unresolved even if failure-looking
    evidence exists: the classification is the classifier's call."""
    out = resolve_terminal_outcome(SecurityStatus("A", HistoryStatus.UNRESOLVED), [DELISTING_RETURN, FINAL_PRICE])
    assert out.treatment is Treatment.HELD_AT_LAST_MARK and out.terminal_return is None


# ── Engine ────────────────────────────────────────────────────────────────


def _bars():
    """A trades on D1 and D2 only (last close 100). B trades every session, flat at 50."""
    return InMemoryBarSource({
        "A": {D1: Bar(open=100.0, close=100.0), D2: Bar(open=100.0, close=100.0)},
        "B": {d: Bar(open=50.0, close=50.0) for d in S},
    })


SIGNALS = {D1: {"A": 0.4, "B": 0.6}}


def _sim(status=None, evidence=(), loss=None, cost=0.0, signals=SIGNALS, bars=None,
         mode=ExecutionMode.NEXT_CLOSE):
    statuses = InMemoryStatusProvider({status.security_id: status}) if status is not None else None
    return simulate(signals=signals, bars=bars or _bars(), calendar=TradingCalendar(S), execution_mode=mode,
                    cost_bps_per_side=cost, status_provider=statuses,
                    evidence_provider=InMemoryEvidenceProvider({"A": evidence}),
                    failure_loss=loss, liquidate_at_end=False)


def test_verified_delisting_return_is_applied_to_the_position():
    """40 % in A, 60 % in B, bought at the D2 close. A's last bar is D2, so on
    D3 the position ends at -60 %: NAV = 0.6 + 0.4 * 0.4 = 0.76."""
    res = _sim(BANKRUPT, [DELISTING_RETURN, FINAL_PRICE])
    assert res.nav == pytest.approx([1.0, 1.0, 0.76, 0.76])
    (ev,) = res.terminal_events
    assert (ev.security_id, ev.session, ev.status, ev.basis) == ("A", D3, "bankrupt", "verified_delisting_return")
    assert ev.evidence_source == "fake-delisting-file" and ev.estimated is False
    assert ev.weight == pytest.approx(0.4) and ev.terminal_return == pytest.approx(-0.60)
    exp = exposure_of(res)
    assert exp.n_terminal_positions == 1 and exp.n_estimated_positions == 0
    assert exp.by_basis == {"verified_delisting_return": {"n": 1, "weight": pytest.approx(0.4)}}


def test_final_trading_price_exit_pays_the_exit_cost():
    """Acquired at 12 against a last close of 10: +20 %. Position 0.4/1.001,
    proceeds 1.2x that, exit cost 10 bps of the proceeds."""
    acquired = SecurityStatus("A", HistoryStatus.ACQUIRED, effective_date=D2)
    price = TerminalEvidence(TerminalBasis.FINAL_TRADING_PRICE, 12.0, "fake-deal-terms", reference_price=10.0)
    free = _sim(acquired, [price])
    assert free.nav[-1] == pytest.approx(0.6 + 0.4 * 1.2)
    res = _sim(acquired, [price], cost=10.0)
    (ev,) = res.terminal_events
    proceeds = 0.4 / 1.001 * 1.2
    assert ev.cost == pytest.approx(0.001 * proceeds) and ev.estimated is False
    assert res.nav[-1] == pytest.approx(0.6 / 1.001 + proceeds * 0.999)


@pytest.mark.parametrize("loss,nav_end", [(-0.30, 0.88), (-0.50, 0.80), (-0.75, 0.70), (-1.00, 0.60)])
def test_confirmed_failure_without_outcome_uses_the_scenario_loss(loss, nav_end):
    """NAV = 0.6 + 0.4 * (1 + loss)."""
    res = _sim(BANKRUPT, [], loss=loss)
    assert res.nav[-1] == pytest.approx(nav_end)
    (ev,) = res.terminal_events
    assert ev.estimated is True and ev.treatment == "failure_sensitivity"
    assert ev.basis == "unavailable" and ev.evidence_source is None
    exp = exposure_of(res)
    assert (exp.n_estimated_failure, exp.n_held_at_last_mark) == (1, 0)
    assert exp.weight_estimated_failure == pytest.approx(0.4)
    assert exp.return_contribution_estimated_failure == pytest.approx(0.4 * loss)


def test_no_assumed_loss_is_ever_applied_by_default():
    with pytest.raises(ValueError, match="never applied by default"):
        _sim(BANKRUPT, [], loss=None)


@pytest.mark.parametrize("status", [
    None,
    SecurityStatus("A", HistoryStatus.UNRESOLVED),
    SecurityStatus("A", HistoryStatus.MISSING_DATA),
    SecurityStatus("A", HistoryStatus.ACQUIRED),
    SecurityStatus("A", HistoryStatus.DELISTED),
    SecurityStatus("A", HistoryStatus.ACTIVE),
])
def test_unconfirmed_cases_are_not_assumed_failures(status):
    """Not a confirmed failure and no outcome: the position stays at its last
    mark whatever failure-loss scenario is running, and is reported apart."""
    navs = []
    for loss in (-0.30, -1.00):
        res = _sim(status, [], loss=loss)
        navs.append(res.nav)
        (ev,) = res.terminal_events
        assert ev.treatment == "held_at_last_mark" and ev.terminal_return is None
        assert ev.estimated is True and ev.confirmed_failure is False
        exp = exposure_of(res)
        assert (exp.n_estimated_failure, exp.n_held_at_last_mark) == (0, 1)
        assert exp.weight_held_at_last_mark == pytest.approx(0.4)
        assert exp.nav_share_held_at_last_mark_at_end == pytest.approx(0.4)
        expected = status.status.value if status is not None else "unresolved"
        assert list(exp.held_at_last_mark_by_status) == [expected]
    assert navs[0] == navs[1] == pytest.approx([1.0, 1.0, 1.0, 1.0])


def test_held_at_last_mark_position_cannot_be_sold():
    """A later 'go to cash' signal sells B but not the frozen A: no fill."""
    res = _sim(SecurityStatus("A", HistoryStatus.UNRESOLVED), [], signals={D1: {"A": 0.4, "B": 0.6}, D3: {}})
    assert [(f.security_id, f.fill_session) for f in res.fills] == [("A", D2), ("B", D2), ("B", D4)]
    assert [(n.security_id, n.reason) for n in res.no_fills] == [("A", "no_bar")]
    assert len(res.terminal_events) == 1
    assert res.held_at_last_mark_value_end == {"A": pytest.approx(0.4)}


def test_delisted_with_confirmed_failure_gets_the_sensitivity():
    res = _sim(SecurityStatus("A", HistoryStatus.DELISTED, failure_confirmed=True), [], loss=-0.75)
    assert res.nav[-1] == pytest.approx(0.70)
    assert res.terminal_events[0].confirmed_failure is True


def test_estimated_failure_and_unresolved_are_counted_separately():
    """30 % A (bankrupt, no outcome), 30 % B (unresolved), 40 % C.
    At -50 %: NAV = 0.4 + 0.3 + 0.3 * 0.5 = 0.85."""
    bars = InMemoryBarSource({
        "A": {D1: Bar(close=10.0), D2: Bar(close=10.0)},
        "B": {D1: Bar(close=20.0), D2: Bar(close=20.0)},
        "C": {d: Bar(close=30.0) for d in S},
    })
    statuses = InMemoryStatusProvider({
        "A": SecurityStatus("A", HistoryStatus.BANKRUPT),
        "B": SecurityStatus("B", HistoryStatus.UNRESOLVED),
    })
    res = simulate(signals={D1: {"A": 0.3, "B": 0.3, "C": 0.4}}, bars=bars, calendar=TradingCalendar(S),
                   execution_mode=ExecutionMode.NEXT_CLOSE, cost_bps_per_side=0.0, status_provider=statuses,
                   failure_loss=-0.50, liquidate_at_end=False)
    assert res.nav[-1] == pytest.approx(0.85)
    exp = exposure_of(res)
    assert (exp.n_estimated_failure, exp.weight_estimated_failure) == (1, pytest.approx(0.3))
    assert (exp.n_held_at_last_mark, exp.weight_held_at_last_mark) == (1, pytest.approx(0.3))
    assert (exp.n_estimated_positions, exp.weight_estimated_positions) == (2, pytest.approx(0.6))
    assert exp.return_contribution_estimated_failure == pytest.approx(-0.15)
    assert exp.held_at_last_mark_by_status == {"unresolved": {"n": 1, "weight": pytest.approx(0.3)}}
    assert exp.nav_share_held_at_last_mark_at_end == pytest.approx(0.3 / 0.85)


# ── Report: sensitivity and propagation of the estimated flag ─────────────


def _report(status, evidence=()):
    statuses = InMemoryStatusProvider({"A": status}) if status is not None else None
    return run_backtest(signals=SIGNALS, bars=_bars(), calendar=TradingCalendar(S),
                        status_provider=statuses, evidence_provider=InMemoryEvidenceProvider({"A": evidence}))


def test_report_runs_all_four_loss_scenarios_for_a_confirmed_failure():
    """Gross (zero cost) total return per scenario = 0.6 + 0.4*(1+loss) - 1."""
    rep = _report(BANKRUPT)
    assert len(rep.cells) == 8
    for cell in rep.cells:
        assert list(cell.failure_loss_sensitivity) == ["-0.30", "-0.50", "-0.75", "-1.00"]
        for key, gross in (("-0.30", -0.12), ("-0.50", -0.20), ("-0.75", -0.30), ("-1.00", -0.40)):
            s = cell.failure_loss_sensitivity[key]
            assert s.failure_loss_assumption == pytest.approx(float(key))
            assert s.gross["total_return"] == pytest.approx(gross)
            assert s.net["total_return"] < gross
            assert s.estimated is True
            assert s.estimated_reasons == ["confirmed_failure_outcome_unavailable"]
            assert s.exposure.n_estimated_failure == 1
            assert s.exposure.weight_estimated_failure == pytest.approx(0.4)
        # Headline is the most conservative scenario, never -30 % alone.
        assert cell.headline is cell.failure_loss_sensitivity["-1.00"]
        assert cell.headline.failure_loss_assumption == -1.0


def test_estimated_flag_reaches_every_dependent_result():
    rep = _report(BANKRUPT)
    assert rep.estimated is True
    assert all(c.estimated and c.headline.estimated for c in rep.cells)
    d = json.loads(json.dumps(rep.to_dict()))
    assert d["estimated"] is True
    assert all(c["estimated"] and c["headline"]["estimated"] for c in d["cells"])
    assert all(row["estimated"] for row in d["side_by_side"])
    gate = rep.gate_payload()
    assert gate["estimated"] is True and gate["base"]["estimated"] is True
    assert gate["estimated_reasons"] == ["confirmed_failure_outcome_unavailable"]
    assert all(r["estimated"] for r in gate["execution_comparison"] + gate["cost_sensitivity"])
    assert [r["failure_loss_assumption"] for r in gate["failure_loss_sensitivity"]] == [-0.30, -0.50, -0.75, -1.00]
    assert gate["exposure"]["n_estimated_failure"] == 1
    assert gate["exposure"]["weight_estimated_failure"] == pytest.approx(0.4)
    assert any("estimated" in n for n in rep.notes)


def test_evidenced_outcome_is_not_estimated_and_has_no_sensitivity():
    rep = _report(BANKRUPT, [DELISTING_RETURN])
    assert rep.estimated is False
    for cell in rep.cells:
        assert cell.estimated is False and cell.failure_loss_sensitivity == {}
        assert cell.headline.failure_loss_assumption is None
        assert cell.headline.gross["total_return"] == pytest.approx(-0.24)
        assert cell.headline.exposure.by_basis["verified_delisting_return"]["n"] == 1
    assert rep.gate_payload()["estimated"] is False


def test_unresolved_is_flagged_estimated_but_gets_no_failure_scenarios():
    rep = _report(SecurityStatus("A", HistoryStatus.UNRESOLVED))
    assert rep.estimated is True
    for cell in rep.cells:
        assert cell.estimated is True and cell.failure_loss_sensitivity == {}
        h = cell.headline
        assert h.failure_loss_assumption is None
        assert h.estimated_reasons == ["unconfirmed_or_unresolved_held_at_last_mark"]
        assert h.gross["total_return"] == pytest.approx(0.0)
        assert (h.exposure.n_estimated_failure, h.exposure.n_held_at_last_mark) == (0, 1)
    gate = rep.gate_payload()
    assert gate["estimated"] is True and gate["failure_loss_sensitivity"] == []
    assert gate["exposure"]["held_at_last_mark_by_status"]["unresolved"]["n"] == 1


def test_config_never_allows_minus_thirty_alone():
    with pytest.raises(ValueError):
        BacktestConfig(estimated_failure_loss_scenarios=(-0.30,), headline_failure_loss=-0.30)


# ── Isolation from the web request path ───────────────────────────────────

BACKEND = Path(__file__).resolve().parents[2]


def test_web_app_does_not_import_the_research_backtest():
    offenders = [str(p.relative_to(BACKEND)) for p in (BACKEND / "app").rglob("*.py")
                 if "research_backtest" in p.read_text(encoding="utf-8", errors="ignore")]
    assert offenders == []


def test_research_backtest_imports_neither_the_app_nor_heavy_libraries():
    pat = re.compile(r"^\s*(?:from|import)\s+(app|numpy|pandas|torch|sqlalchemy|requests|httpx)\b", re.M)
    for p in (BACKEND / "ml" / "research_backtest").glob("*.py"):
        assert pat.findall(p.read_text(encoding="utf-8")) == [], p.name
