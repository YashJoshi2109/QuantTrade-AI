"""Daily portfolio simulation with explicit signal and execution timing.

Timing convention (base methodology)
------------------------------------
* A signal is a set of target weights decided at the CLOSE of session ``t``
  with data up to and including that close.
* Its orders are filled on the NEXT TRADING SESSION ``t+1`` of the calendar:
  at that session's close (``next_close``, the base case) or at its open
  (``next_open``, the comparison). Never on session ``t`` itself.
* A position earns returns only from its fill price onward. The move from the
  close of ``t`` to the fill belongs to whatever was held before.

Cost formula
------------
``cost = (cost_bps_per_side / 10_000) * traded notional`` on every fill, buy
or sell, so a round trip pays twice. Nothing is charged for merely holding.
Costs are paid from cash. Buys are scaled down pro rata when cash plus net
sale proceeds cannot fund them and their cost, so the book never borrows.

No-fill rule
------------
An order fills only if the security has a tradable bar on the execution
session (a bar exists, its volume is not zero, and for ``next_open`` it has an
open price). Otherwise there is NO FILL: the order expires, the holding is
left exactly as it was, cash meant for a missed buy stays in cash, and nothing
is ever filled at an earlier (stale) price or carried to a later session. The
next signal may try again.

Terminal positions
------------------
When a held security has no more bars, ``ml.research_backtest.terminal``
decides what the holder received. See that module for the priority rule.

Long-only, unlevered: weights must be >= 0 and sum to at most 1.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Mapping, Optional, Tuple

from ml.research_backtest.config import ExecutionMode
from ml.research_backtest.data import BarSource, TradingCalendar
from ml.research_backtest.terminal import (
    HistoryStatus,
    HistoryStatusProvider,
    SecurityStatus,
    TerminalBasis,
    TerminalEvidenceProvider,
    Treatment,
    resolve_terminal_outcome,
)

_EPS = 1e-12


class TimingViolation(RuntimeError):
    """An order was about to fill on or before its own signal session."""


@dataclass(frozen=True)
class Fill:
    security_id: str
    signal_session: Optional[date]   # None only for the end-of-run liquidation
    fill_session: date
    price: float
    notional: float                  # signed: + buy, - sell
    cost: float
    reason: str = "signal"


@dataclass(frozen=True)
class NoFill:
    security_id: str
    signal_session: date
    execution_session: date
    reason: str                      # no_bar | not_tradable | no_open_price
    intended_notional: float         # signed trade that did not happen


@dataclass(frozen=True)
class Rebalance:
    signal_session: date
    fill_session: date
    nav_at_fill: float
    traded_notional: float
    turnover: float                  # traded notional / NAV at fill (both sides counted)
    cost: float
    buy_scale: float                 # < 1 when buys were scaled to available cash


@dataclass(frozen=True)
class TerminalEvent:
    """A held position whose security stopped trading."""

    security_id: str
    session: date                    # first session after the security's last bar
    status: str
    basis: str
    treatment: str
    terminal_return: Optional[float]  # applied return (None when held at last mark)
    estimated: bool
    confirmed_failure: bool
    evidence_source: Optional[str]
    value_before: float
    weight: float                    # value_before / NAV just before the event
    cost: float = 0.0


@dataclass
class SimulationResult:
    execution_mode: ExecutionMode
    cost_bps_per_side: float
    failure_loss: Optional[float]
    sessions: List[date] = field(default_factory=list)
    nav: List[float] = field(default_factory=list)          # at each session close, start = 1.0
    fills: List[Fill] = field(default_factory=list)
    no_fills: List[NoFill] = field(default_factory=list)
    rebalances: List[Rebalance] = field(default_factory=list)
    terminal_events: List[TerminalEvent] = field(default_factory=list)
    unexecuted_signals: List[date] = field(default_factory=list)
    total_cost: float = 0.0
    traded_notional: float = 0.0
    stale_mark_days: int = 0
    held_at_last_mark_value_end: Dict[str, float] = field(default_factory=dict)

    @property
    def daily_returns(self) -> List[float]:
        out, prev = [], 1.0
        for v in self.nav:
            out.append(v / prev - 1.0 if prev > 0 else 0.0)
            prev = v
        return out

    @property
    def turnover(self) -> float:
        return sum(r.turnover for r in self.rebalances)


def _validate_signals(signals: Mapping[date, Mapping[str, float]], calendar: TradingCalendar) -> None:
    for t, weights in signals.items():
        if not calendar.is_session(t):
            raise ValueError(f"signal dated {t} is not a trading session; signals are stamped at a session close")
        total = 0.0
        for sec, w in weights.items():
            if not isinstance(w, (int, float)) or not math.isfinite(w) or w < 0:
                raise ValueError(f"target weight for {sec} on {t} must be a finite number >= 0, got {w!r}")
            total += w
        if total > 1.0 + 1e-9:
            raise ValueError(f"target weights on {t} sum to {total:.6f} > 1 (leverage is not supported)")


def simulate(
    *,
    signals: Mapping[date, Mapping[str, float]],
    bars: BarSource,
    calendar: TradingCalendar,
    execution_mode: ExecutionMode,
    cost_bps_per_side: float,
    status_provider: Optional[HistoryStatusProvider] = None,
    evidence_provider: Optional[TerminalEvidenceProvider] = None,
    failure_loss: Optional[float] = None,
    liquidate_at_end: bool = True,
) -> SimulationResult:
    """Simulate one (execution mode, cost level, failure-loss scenario).

    ``signals`` maps a signal session ``t`` to target weights. ``failure_loss``
    is the assumed return for a confirmed failure whose outcome is
    unavailable; there is deliberately no default, so an assumed loss is never
    applied silently.
    """
    execution_mode = ExecutionMode(execution_mode)
    if not math.isfinite(cost_bps_per_side) or cost_bps_per_side < 0:
        raise ValueError("cost_bps_per_side must be a finite number >= 0")
    if failure_loss is not None and not (-1.0 <= failure_loss <= 0.0):
        raise ValueError("failure_loss must be in [-1, 0]")
    _validate_signals(signals, calendar)
    c = cost_bps_per_side / 1e4

    sessions = list(calendar.sessions)
    in_run = set(sessions)
    orders: Dict[date, Tuple[date, Mapping[str, float]]] = {}
    res = SimulationResult(execution_mode=execution_mode, cost_bps_per_side=cost_bps_per_side,
                           failure_loss=failure_loss)
    for t in sorted(signals):
        x = calendar.next_session(t)
        if x is None or x not in in_run:
            res.unexecuted_signals.append(t)
            continue
        if not x > t:  # structural guard: an order can never fill on its own signal bar
            raise TimingViolation(f"signal {t} would execute on {x}")
        orders[x] = (t, signals[t])

    cash = 1.0
    units: Dict[str, float] = {}
    price: Dict[str, float] = {}       # last mark per held security
    held_at_mark: Dict[str, bool] = {}  # securities frozen at their last mark

    def nav() -> float:
        return cash + sum(units[s] * price[s] for s in units)

    def charge(notional: float) -> float:
        cost = c * abs(notional)
        res.total_cost += cost
        res.traded_notional += abs(notional)
        return cost

    for i, s in enumerate(sessions):
        # A. Positions whose security has no more bars. Weights are measured
        # against NAV before any of this session's terminal events.
        n_before = nav()
        for sec in sorted(units):
            if sec in held_at_mark:
                continue
            last = bars.last_session(sec)
            if last is None or last >= s:
                continue
            st = status_provider.get_status(sec) if status_provider is not None else None
            if st is None:
                st = SecurityStatus(security_id=sec, status=HistoryStatus.UNRESOLVED)
            ev = evidence_provider.get_terminal_evidence(sec) if evidence_provider is not None else ()
            out = resolve_terminal_outcome(st, ev)
            value = units[sec] * price[sec]
            weight = value / n_before if n_before > 0 else 0.0
            applied: Optional[float] = None
            cost = 0.0
            if out.treatment is Treatment.EVIDENCE:
                applied = out.terminal_return
            elif out.treatment is Treatment.FAILURE_SENSITIVITY:
                if failure_loss is None:
                    raise ValueError(
                        f"{sec} is a confirmed failure with no terminal outcome and no failure_loss "
                        "scenario was supplied; an assumed loss is never applied by default"
                    )
                applied = failure_loss
            if applied is None:
                held_at_mark[sec] = True   # not a confirmed failure: keep at last mark, report separately
            else:
                proceeds = value * (1.0 + applied)
                if out.basis is TerminalBasis.FINAL_TRADING_PRICE:
                    cost = charge(proceeds)  # a sale at the final trading price pays the exit side
                cash += proceeds - cost
                del units[sec]
                del price[sec]
            res.terminal_events.append(TerminalEvent(
                security_id=sec, session=s, status=out.status.value, basis=out.basis.value,
                treatment=out.treatment.value, terminal_return=applied, estimated=out.estimated,
                confirmed_failure=out.confirmed_failure, evidence_source=out.evidence_source,
                value_before=value, weight=weight, cost=cost,
            ))

        def mark(use_open: bool) -> None:
            for sec in units:
                b = bars.bar(sec, s)
                if b is None:
                    continue
                if use_open:
                    if b.open is not None:
                        price[sec] = b.open
                else:
                    price[sec] = b.close

        order = orders.get(s)
        at_open = execution_mode is ExecutionMode.NEXT_OPEN
        if order is not None and at_open:
            mark(use_open=True)
        else:
            mark(use_open=False)

        # B. Fill the orders of the previous session's signal.
        if order is not None:
            t, targets = order
            if not s > t:
                raise TimingViolation(f"signal {t} would execute on {s}")
            n_fill = nav()
            deltas: Dict[str, Tuple[float, float]] = {}   # sec -> (signed notional, fill price)
            for sec in sorted(set(units) | set(targets)):
                current = units.get(sec, 0.0) * price.get(sec, 0.0)
                delta = float(targets.get(sec, 0.0)) * n_fill - current
                if abs(delta) <= _EPS:
                    continue
                b = bars.bar(sec, s)
                reason = None
                if b is None:
                    reason = "no_bar"
                elif not b.tradable:
                    reason = "not_tradable"
                elif at_open and b.open is None:
                    reason = "no_open_price"
                if reason is not None:
                    res.no_fills.append(NoFill(sec, t, s, reason, delta))
                    continue
                deltas[sec] = (delta, b.open if at_open else b.close)
            sells = sum(-d for d, _ in deltas.values() if d < 0)
            buys = sum(d for d, _ in deltas.values() if d > 0)
            scale = 1.0
            if buys > 0:
                available = cash + sells * (1.0 - c)
                needed = buys * (1.0 + c)
                if needed > available + _EPS:
                    scale = max(0.0, available / needed)
            traded = 0.0
            cost_total = 0.0
            for sec, (delta, px) in deltas.items():
                d = delta * scale if delta > 0 else delta
                if abs(d) <= _EPS:
                    continue
                cost = charge(d)
                cash -= d + cost
                units[sec] = units.get(sec, 0.0) + d / px
                price[sec] = px
                traded += abs(d)
                cost_total += cost
                res.fills.append(Fill(sec, t, s, px, d, cost))
                if abs(units[sec] * px) <= _EPS:
                    del units[sec]
                    del price[sec]
            res.rebalances.append(Rebalance(
                signal_session=t, fill_session=s, nav_at_fill=n_fill, traded_notional=traded,
                turnover=traded / n_fill if n_fill > 0 else 0.0, cost=cost_total, buy_scale=scale,
            ))
            if at_open:
                mark(use_open=False)

        # C. Stale marks (a held security with no bar today keeps its last price).
        for sec in units:
            if bars.bar(sec, s) is None:
                res.stale_mark_days += 1

        # D. End of run: sell what can be sold at the final close.
        if liquidate_at_end and i == len(sessions) - 1:
            for sec in sorted(units):
                b = bars.bar(sec, s)
                if b is None or not b.tradable:
                    continue
                value = units[sec] * b.close
                cost = charge(value)
                cash += value - cost
                res.fills.append(Fill(sec, None, s, b.close, -value, cost, reason="end_of_run_liquidation"))
                del units[sec]
                del price[sec]

        res.sessions.append(s)
        res.nav.append(nav())

    res.held_at_last_mark_value_end = {
        sec: units[sec] * price[sec] for sec in sorted(held_at_mark) if sec in units
    }
    return res
