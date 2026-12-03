"""Run the (execution mode x cost level) grid and build the structured result.

One ``CellResult`` per (execution mode, cost level). Each holds gross and net
metrics, turnover, the exposure to estimated terminal returns and, when a
confirmed failure has no known outcome, one ``ScenarioResult`` per assumed
loss. ``estimated`` is set on a scenario, on its cell, on the report and in
``gate_payload()`` whenever any number in it rests on an estimate.

Gross = the same simulation at zero cost. Net = at the cell's cost level.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Mapping, Optional, Sequence

from ml.research_backtest.config import BacktestConfig, ExecutionMode
from ml.research_backtest.data import BarSource, TradingCalendar
from ml.research_backtest.engine import SimulationResult, simulate
from ml.research_backtest.terminal import (
    HistoryStatusProvider,
    TerminalEvidenceProvider,
    Treatment,
)

GATE_PAYLOAD_SCHEMA = "research_backtest.gate_payload/1"

TIMING_CONVENTION = (
    "Signal at the close of session t; orders fill on the next trading session t+1 "
    "(next_close: at its close, base case; next_open: at its open, comparison). "
    "Returns accrue from the fill price onward. No tradable bar on t+1 means no fill."
)


def compute_metrics(nav: Sequence[float], periods_per_year: int = 252, risk_free_rate: float = 0.0) -> dict:
    """Standard metrics of a NAV path that starts from 1.0 before ``nav[0]``.

    Sharpe uses the sample standard deviation (ddof = 1) of per-session simple
    returns and is None when it is undefined (fewer than two sessions or zero
    volatility). Max drawdown is a non-positive fraction of the running peak.
    """
    n = len(nav)
    if n == 0:
        return {"n_sessions": 0, "total_return": 0.0, "annualized_return": None,
                "annualized_volatility": None, "sharpe": None, "max_drawdown": 0.0}
    rets, prev = [], 1.0
    for v in nav:
        rets.append(v / prev - 1.0 if prev > 0 else 0.0)
        prev = v
    total = nav[-1] - 1.0
    ann = (1.0 + total) ** (periods_per_year / n) - 1.0 if total > -1.0 else -1.0
    vol = sharpe = None
    if n >= 2:
        mean = sum(rets) / n
        var = sum((r - mean) ** 2 for r in rets) / (n - 1)
        sd = math.sqrt(var)
        vol = sd * math.sqrt(periods_per_year)
        if sd > 1e-15:
            sharpe = (mean - risk_free_rate / periods_per_year) / sd * math.sqrt(periods_per_year)
    peak, mdd = 1.0, 0.0
    for v in nav:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1.0)
    return {"n_sessions": n, "total_return": total, "annualized_return": ann,
            "annualized_volatility": vol, "sharpe": sharpe, "max_drawdown": mdd}


@dataclass(frozen=True)
class Exposure:
    """How much of a result rests on estimated terminal returns.

    Weights are each position's share of NAV just before its terminal event,
    summed over events. ``estimated_failure`` = confirmed failures with no
    known outcome (the assumed-loss scenarios apply to these only).
    ``held_at_last_mark`` = positions that are NOT confirmed failures and have
    no known outcome (unresolved, missing data, acquired or delisted without
    confirmation): carried at their last price, never assumed to have failed.
    """

    n_terminal_positions: int
    weight_terminal_positions: float
    by_basis: Dict[str, Dict[str, float]]
    n_estimated_failure: int
    weight_estimated_failure: float
    return_contribution_estimated_failure: float   # sum of weight x assumed return
    n_held_at_last_mark: int
    weight_held_at_last_mark: float
    held_at_last_mark_by_status: Dict[str, Dict[str, float]]
    nav_share_held_at_last_mark_at_end: float
    n_estimated_positions: int
    weight_estimated_positions: float

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def exposure_of(sim: SimulationResult) -> Exposure:
    by_basis: Dict[str, Dict[str, float]] = {}
    by_status: Dict[str, Dict[str, float]] = {}
    n_fail = n_held = 0
    w_fail = w_held = contrib = w_all = 0.0
    for ev in sim.terminal_events:
        w_all += ev.weight
        b = by_basis.setdefault(ev.basis, {"n": 0, "weight": 0.0})
        b["n"] += 1
        b["weight"] += ev.weight
        if ev.treatment == Treatment.FAILURE_SENSITIVITY.value:
            n_fail += 1
            w_fail += ev.weight
            contrib += ev.weight * (ev.terminal_return or 0.0)
        elif ev.treatment == Treatment.HELD_AT_LAST_MARK.value:
            n_held += 1
            w_held += ev.weight
            st = by_status.setdefault(ev.status, {"n": 0, "weight": 0.0})
            st["n"] += 1
            st["weight"] += ev.weight
    end_nav = sim.nav[-1] if sim.nav else 1.0
    held_end = sum(sim.held_at_last_mark_value_end.values())
    return Exposure(
        n_terminal_positions=len(sim.terminal_events), weight_terminal_positions=w_all, by_basis=by_basis,
        n_estimated_failure=n_fail, weight_estimated_failure=w_fail,
        return_contribution_estimated_failure=contrib,
        n_held_at_last_mark=n_held, weight_held_at_last_mark=w_held, held_at_last_mark_by_status=by_status,
        nav_share_held_at_last_mark_at_end=held_end / end_nav if end_nav > 0 else 0.0,
        n_estimated_positions=n_fail + n_held, weight_estimated_positions=w_fail + w_held,
    )


@dataclass(frozen=True)
class ScenarioResult:
    """One simulation pair (gross at zero cost, net at the cell's cost)."""

    failure_loss_assumption: Optional[float]   # None: no estimated failure, no assumption used
    gross: dict
    net: dict
    cost_drag: float                           # gross total return - net total return
    turnover: float                            # sum over rebalances of traded notional / NAV
    annualized_turnover: Optional[float]
    total_cost: float
    n_fills: int
    n_no_fills: int
    n_unexecuted_signals: int
    exposure: Exposure
    estimated: bool
    estimated_reasons: List[str]

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["exposure"] = self.exposure.to_dict()
        return d


@dataclass(frozen=True)
class CellResult:
    execution_mode: str
    cost_bps_per_side: float
    is_base_mode: bool
    is_base_cost: bool
    headline: ScenarioResult
    failure_loss_sensitivity: Dict[str, ScenarioResult]   # empty when nothing is estimated as a failure
    estimated: bool

    def to_dict(self) -> dict:
        return {
            "execution_mode": self.execution_mode, "cost_bps_per_side": self.cost_bps_per_side,
            "is_base_mode": self.is_base_mode, "is_base_cost": self.is_base_cost,
            "estimated": self.estimated, "headline": self.headline.to_dict(),
            "failure_loss_sensitivity": {k: v.to_dict() for k, v in self.failure_loss_sensitivity.items()},
        }


def _loss_key(loss: float) -> str:
    return f"{loss:.2f}"


@dataclass(frozen=True)
class BacktestReport:
    config: dict
    config_version: str
    config_hash: str
    costs_provisional: bool
    timing_convention: str
    cells: List[CellResult]
    estimated: bool
    first_session: Optional[date] = None
    last_session: Optional[date] = None
    notes: List[str] = field(default_factory=list)

    def cell(self, execution_mode, cost_bps_per_side: float) -> CellResult:
        mode = ExecutionMode(execution_mode).value
        for c in self.cells:
            if c.execution_mode == mode and c.cost_bps_per_side == cost_bps_per_side:
                return c
        raise KeyError((mode, cost_bps_per_side))

    @property
    def base_cell(self) -> CellResult:
        return next(c for c in self.cells if c.is_base_mode and c.is_base_cost)

    def side_by_side(self) -> List[dict]:
        """Execution modes next to each other at every cost level (same signals)."""
        rows = []
        for c in self.cells:
            h = c.headline
            rows.append({
                "execution_mode": c.execution_mode, "cost_bps_per_side": c.cost_bps_per_side,
                "gross_total_return": h.gross["total_return"], "net_total_return": h.net["total_return"],
                "net_sharpe": h.net["sharpe"], "net_max_drawdown": h.net["max_drawdown"],
                "turnover": h.turnover, "total_cost": h.total_cost, "estimated": c.estimated,
                "failure_loss_assumption": h.failure_loss_assumption,
            })
        return rows

    def to_dict(self) -> dict:
        return {
            "config": self.config, "config_version": self.config_version, "config_hash": self.config_hash,
            "costs_provisional": self.costs_provisional, "timing_convention": self.timing_convention,
            "estimated": self.estimated,
            "first_session": self.first_session.isoformat() if self.first_session else None,
            "last_session": self.last_session.isoformat() if self.last_session else None,
            "cells": [c.to_dict() for c in self.cells], "side_by_side": self.side_by_side(),
            "notes": list(self.notes),
        }

    def gate_payload(self) -> dict:
        """Compact input for a cost-adjusted-performance promotion gate.

        The base case is (base execution mode, base cost) at the headline
        failure-loss scenario. ``estimated`` and ``exposure`` travel with it so
        a gate can refuse or discount a result that rests on estimates.
        """
        base = self.base_cell
        h = base.headline

        def row(c: CellResult, s: ScenarioResult) -> dict:
            return {
                "execution_mode": c.execution_mode, "cost_bps_per_side": c.cost_bps_per_side,
                "failure_loss_assumption": s.failure_loss_assumption,
                "gross_total_return": s.gross["total_return"], "net_total_return": s.net["total_return"],
                "net_annualized_return": s.net["annualized_return"], "net_sharpe": s.net["sharpe"],
                "net_max_drawdown": s.net["max_drawdown"], "turnover": s.turnover,
                "annualized_turnover": s.annualized_turnover, "total_cost": s.total_cost,
                "estimated": s.estimated,
            }

        return {
            "schema": GATE_PAYLOAD_SCHEMA, "config_version": self.config_version,
            "config_hash": self.config_hash, "costs_provisional": self.costs_provisional,
            "estimated": self.estimated, "estimated_reasons": list(h.estimated_reasons),
            "base": row(base, h),
            "execution_comparison": [row(c, c.headline) for c in self.cells if c.is_base_cost],
            "cost_sensitivity": [row(c, c.headline) for c in self.cells if c.is_base_mode],
            "failure_loss_sensitivity": [row(base, s) for s in base.failure_loss_sensitivity.values()],
            "exposure": h.exposure.to_dict(),
        }


def _scenario(net: SimulationResult, gross: SimulationResult, cfg: BacktestConfig) -> ScenarioResult:
    exp = exposure_of(net)
    gm = compute_metrics(gross.nav, cfg.periods_per_year, cfg.risk_free_rate)
    nm = compute_metrics(net.nav, cfg.periods_per_year, cfg.risk_free_rate)
    reasons = []
    if exp.n_estimated_failure:
        reasons.append("confirmed_failure_outcome_unavailable")
    if exp.n_held_at_last_mark:
        reasons.append("unconfirmed_or_unresolved_held_at_last_mark")
    n = len(net.nav)
    return ScenarioResult(
        failure_loss_assumption=net.failure_loss if exp.n_estimated_failure else None,
        gross=gm, net=nm, cost_drag=gm["total_return"] - nm["total_return"],
        turnover=net.turnover,
        annualized_turnover=net.turnover * cfg.periods_per_year / n if n else None,
        total_cost=net.total_cost,
        n_fills=len(net.fills), n_no_fills=len(net.no_fills), n_unexecuted_signals=len(net.unexecuted_signals),
        exposure=exp, estimated=bool(reasons), estimated_reasons=reasons,
    )


def run_backtest(
    *,
    signals: Mapping[date, Mapping[str, float]],
    bars: BarSource,
    calendar: TradingCalendar,
    config: Optional[BacktestConfig] = None,
    status_provider: Optional[HistoryStatusProvider] = None,
    evidence_provider: Optional[TerminalEvidenceProvider] = None,
) -> BacktestReport:
    """Run every (execution mode x cost level) cell on the same signals."""
    cfg = config or BacktestConfig()

    def pair(mode: ExecutionMode, bps: float, loss: float) -> ScenarioResult:
        kw = dict(signals=signals, bars=bars, calendar=calendar, execution_mode=mode,
                  status_provider=status_provider, evidence_provider=evidence_provider,
                  failure_loss=loss, liquidate_at_end=cfg.liquidate_at_end)
        return _scenario(simulate(cost_bps_per_side=bps, **kw), simulate(cost_bps_per_side=0.0, **kw), cfg)

    cells: List[CellResult] = []
    for mode in cfg.execution_modes:
        for bps in cfg.cost_levels_bps:
            headline = pair(mode, bps, cfg.headline_failure_loss)
            sensitivity: Dict[str, ScenarioResult] = {}
            if headline.exposure.n_estimated_failure:
                for loss in cfg.estimated_failure_loss_scenarios:
                    sensitivity[_loss_key(loss)] = (
                        headline if loss == cfg.headline_failure_loss else pair(mode, bps, loss)
                    )
            cells.append(CellResult(
                execution_mode=mode.value, cost_bps_per_side=bps,
                is_base_mode=mode is cfg.base_mode, is_base_cost=bps == cfg.base_cost_bps_per_side,
                headline=headline, failure_loss_sensitivity=sensitivity,
                estimated=headline.estimated or any(s.estimated for s in sensitivity.values()),
            ))
    sessions = calendar.sessions
    notes = []
    if cfg.costs_provisional:
        notes.append("Transaction costs are provisional parameters, not measured values.")
    if any(c.estimated for c in cells):
        notes.append("Some results rest on estimated terminal returns; see exposure in each cell.")
    return BacktestReport(
        config=cfg.to_dict(), config_version=cfg.config_version, config_hash=cfg.config_hash(),
        costs_provisional=cfg.costs_provisional, timing_convention=TIMING_CONVENTION, cells=cells,
        estimated=any(c.estimated for c in cells), first_session=sessions[0], last_session=sessions[-1],
        notes=notes,
    )
