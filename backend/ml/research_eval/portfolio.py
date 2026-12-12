"""Out-of-sample predictions -> portfolio backtests, benchmarks and concentration.

Portfolio rule (documented, long-only to match the engine)
----------------------------------------------------------
Rebalance dates: the first OOS signal date, then each next OOS signal date at
least ``rebalance_every_sessions`` sessions (default: the label horizon) after
the previous rebalance. On a rebalance date the candidates are the dataset rows
of that date that have an out-of-sample prediction. Target: the top
``k = max(min_names, ceil(top_fraction * n_candidates))`` names by prediction
(ties broken by security ID), equal weight ``1/k``, fully invested, nothing
else held. Between rebalances positions drift; nothing is traded.

Engine, execution and costs
---------------------------
Strategy and both benchmarks go through ``ml.research_backtest`` with ONE
``BacktestConfig``: the one the dataset's labels were built with
(``BuiltDataset.execution``: next-close execution, 10 bps per side base cost
with 5 / 25 / 50 sensitivity, the terminal / delisting policy). Bars are
``TotalReturnBarSource`` over the pinned price source as of the snapshot's
knowledge date and delisting outcomes come from ``backtest_history_adapter``,
the pair the label tests prove equal to the label. The calendar is the
pipeline's exchange calendar from the first rebalance to the last label exit.

Benchmarks
----------
* ``equal_weight_candidates``: on the same rebalance dates, equal weight over
  ALL candidates of the date (the names the strategy chooses from). Net of the
  same costs. Fills ``benchmark_cumulative_return``, ``benchmark_sharpe`` and
  ``benchmark_max_drawdown`` from its base cell (base execution, base cost).
* naive / no-skill (random walk): under a random walk every name has the same
  expected return, so a forecast with no skill picks names at random. Each draw
  picks ``k`` names uniformly from the same candidates on the same dates, equal
  weight, and is simulated in the base cell. One-sided Monte Carlo test on the
  net cumulative return: ``p = (1 + #{draws >= strategy}) / (n_draws + 1)``;
  ``edge`` is ``p <= alpha``.

Concentration
-------------
From the engine's own gross (zero-cost) simulation of the strategy at the base
execution mode: a security's P&L is minus the sum of its signed fill notionals
plus its terminal proceeds plus any value still held at its last mark. These
sum to the run's total return (the residual is reported). Return contribution
share = a security's P&L / the total P&L (the legacy definition, which divides
by the total whatever its sign). Frequency = share of rebalances whose target
holds the security.

Sector share (``max_sector_return_contribution``)
--------------------------------------------------
Sectors come from the point-in-time SIC history (``ml.pit_dataset.sectors``,
SIC as filed in each EDGAR header, mapped by the versioned table in
``data.security_master.sector``). Each security is looked up on every
rebalance date whose target holds it, as known at that date's close. A
security with one known sector on all of those dates is attributed to it.
Every other held security is in the ``unknown`` bucket with its reason: no
knowable SIC, a stale one, an unclassifiable one, or a sector that changed (or
was unknown) on some of its rebalance dates. Sector share = the sector's P&L /
the total P&L, the same definition as the symbol share.

Unknown policy (conservative). Unknown securities COUNT toward the limit, at
their worst case: they could all belong to the largest known sector. The gate
input is

    max_sector_return_contribution = max(0, largest known sector share) + P

where ``P`` is the sum of the POSITIVE shares of the unknown securities. No
assignment of the unknown securities to sectors can give a larger sector share,
so the gate can only be stricter than the truth, never looser. The share of the
unknown bucket itself, the largest known sector share and the list of unknown
securities are reported next to it. When no held security has a known sector
the share is not evaluated (that is a missing input, not a measurement), and
when the P&L does not attribute to securities it is not evaluated for the same
reason as the symbol share.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

from ml.research_backtest.config import BacktestConfig
from ml.research_backtest.engine import simulate
from ml.research_backtest.report import BacktestReport, compute_metrics, run_backtest

SECTOR_NOT_EVALUATED = ("max_sector_return_contribution is not evaluated: no point-in-time sector history is "
                        "available to this evaluation (the pit_sector tables are not in the snapshot's database), "
                        "and a current-only sector list would be look-ahead")
SECTOR_NO_KNOWN = ("max_sector_return_contribution is not evaluated: no held security has a known point-in-time "
                   "sector on its rebalance dates")
SECTOR_NOT_ATTRIBUTED = ("max_sector_return_contribution is not evaluated: the total P&L is zero or the engine's "
                         "P&L does not attribute to securities")
UNKNOWN_SECTOR_POLICY = ("unknown securities count toward the limit at their worst case: "
                         "max(0, largest known sector share) + sum of the positive shares of unknown securities")
EQUAL_WEIGHT_NAME = "equal_weight_candidates"
NAIVE_NAME = "no_skill_random_draw (random walk)"


@dataclass(frozen=True)
class EngineInputs:
    bars: Any
    calendar: Any
    history: Any
    config: BacktestConfig

    def run(self, signals: Mapping[date, Mapping[str, float]]) -> BacktestReport:
        return run_backtest(signals=signals, bars=self.bars, calendar=self.calendar, config=self.config,
                            status_provider=self.history, evidence_provider=self.history)

    def simulate_base(self, signals: Mapping[date, Mapping[str, float]], *, cost_bps: Optional[float] = None):
        c = self.config
        return simulate(signals=signals, bars=self.bars, calendar=self.calendar, execution_mode=c.base_mode,
                        cost_bps_per_side=c.base_cost_bps_per_side if cost_bps is None else cost_bps,
                        status_provider=self.history, evidence_provider=self.history,
                        failure_loss=c.headline_failure_loss, liquidate_at_end=c.liquidate_at_end)


def engine_inputs(md, execution: BacktestConfig, first: date, last: date) -> EngineInputs:
    """The research backtest wired to the pinned price source, as the label tests wire it."""
    from data.security_master.research_bridge import (TotalReturnBarSource, backtest_history_adapter,
                                                      exchange_calendar)

    session = md.pinned.session
    source = md.manifest.price_source
    return EngineInputs(TotalReturnBarSource(session, source, md.knowledge_date),
                        exchange_calendar(first, last, calendar=md.calendar),
                        backtest_history_adapter(session, md.knowledge_date, source), execution)


def rebalance_dates(signal_dates: Sequence[date], sessions: Sequence[date], every: int) -> List[date]:
    pos = {d: i for i, d in enumerate(sessions)}
    out: List[date] = []
    for d in sorted(set(signal_dates)):
        if not out or pos[d] - pos[out[-1]] >= every:
            out.append(d)
    return out


def top_k(n: int, top_fraction: float, min_names: int) -> int:
    return min(n, max(min_names, int(math.ceil(top_fraction * n))))


def strategy_signals(predictions: pd.DataFrame, dates: Sequence[date], *, top_fraction: float,
                     min_names: int) -> Dict[date, Dict[str, float]]:
    out: Dict[date, Dict[str, float]] = {}
    by_date = dict(tuple(predictions.groupby("signal_date", sort=False)))
    for t in dates:
        g = by_date.get(t, predictions.iloc[0:0])
        g = g[np.isfinite(g["pred"].to_numpy(dtype=float))]
        if g.empty:
            continue
        k = top_k(len(g), top_fraction, min_names)
        chosen = g.sort_values(["pred", "security_id"], ascending=[False, True])["security_id"].head(k)
        out[t] = {str(s): 1.0 / k for s in chosen}
    return out


def equal_weight_signals(predictions: pd.DataFrame, dates: Sequence[date]) -> Dict[date, Dict[str, float]]:
    out: Dict[date, Dict[str, float]] = {}
    for t in dates:
        ids = sorted(str(s) for s in predictions.loc[predictions["signal_date"] == t, "security_id"])
        if ids:
            out[t] = {s: 1.0 / len(ids) for s in ids}
    return out


def naive_benchmark_test(predictions: pd.DataFrame, strategy: Mapping[date, Mapping[str, float]],
                         engine: EngineInputs, strategy_net_total_return: float, *, n_draws: int, alpha: float,
                         seed: int) -> Dict[str, Any]:
    """Monte Carlo test of the strategy against no-skill random draws (see the module docstring)."""
    rng = np.random.default_rng(seed)
    cands = {t: sorted(str(s) for s in predictions.loc[predictions["signal_date"] == t, "security_id"])
             for t in strategy}
    cfg = engine.config
    draws = []
    for _ in range(n_draws):
        signals = {}
        for t, w in strategy.items():
            k = len(w)
            pick = rng.choice(np.array(cands[t], dtype=object), size=k, replace=False)
            signals[t] = {str(s): 1.0 / k for s in pick}
        sim = engine.simulate_base(signals)
        draws.append(compute_metrics(sim.nav, cfg.periods_per_year, cfg.risk_free_rate)["total_return"])
    at_least = sum(1 for x in draws if x >= strategy_net_total_return)
    p = (1 + at_least) / (n_draws + 1)
    return {"name": NAIVE_NAME, "edge": bool(p <= alpha), "p_value": p, "alpha": alpha, "n_draws": n_draws,
            "seed": seed, "statistic": "net_cumulative_return (base execution, base cost)",
            "strategy_value": strategy_net_total_return, "draws_at_least_strategy": at_least,
            "draw_mean": float(np.mean(draws)), "draw_quantile_95": float(np.quantile(draws, 0.95)),
            "min_attainable_p_value": 1.0 / (n_draws + 1)}


def _sector_of_security(assignments: List[Any]) -> tuple:
    """(sector or None, reason) for one security from its per-rebalance assignments."""
    sectors = {a.sector for a in assignments}
    known = {a.sector for a in assignments if a.known}
    if len(sectors) == 1 and known:
        return next(iter(known)), ""
    if not known:
        reasons = sorted({a.reason for a in assignments})
        return None, ",".join(reasons) or "no_sic_history"
    if len(known) > 1:
        return None, "sector_changed_between_rebalances:" + "->".join(
            a.sector for a in assignments if a.known)
    return None, "sector_unknown_on_some_rebalances"


def sector_concentration(strategy: Mapping[date, Mapping[str, float]], pnl: Mapping[str, float], total: float,
                         attributes: bool, sectors: Any) -> Dict[str, Any]:
    """Sector fields of the ``concentration`` section (see the module docstring)."""
    held: Dict[str, List[date]] = defaultdict(list)
    for t in sorted(strategy):
        for sid, x in strategy[t].items():
            if x > 0:
                held[sid].append(t)
    by_date: Dict[date, set] = defaultdict(set)
    for sid, ds in held.items():
        for t in ds:
            by_date[t].add(sid)
    looked: Dict[tuple, Any] = {}
    for t, ids in by_date.items():
        for sid, a in sectors.assign(ids, t).items():
            looked[(sid, t)] = a
    sector_of: Dict[str, Optional[str]] = {}
    unknown: List[Dict[str, Any]] = []
    for sid in sorted(set(held) | set(pnl)):
        if sid not in held:
            sector_of[sid], why = None, "not_held_on_any_rebalance"
        else:
            sector_of[sid], why = _sector_of_security([looked[(sid, t)] for t in held[sid]])
        if sector_of[sid] is None:
            unknown.append({"security_id": sid, "reason": why})
    out: Dict[str, Any] = {"policy": UNKNOWN_SECTOR_POLICY, "n_securities": len(sector_of),
                           "n_unknown": len(unknown), "lineage": sectors.lineage()}
    if not attributes:
        out.update(status="not_evaluated", reason=SECTOR_NOT_ATTRIBUTED, unknown_securities=unknown)
        return {"sector": out}
    by_sector: Dict[str, float] = defaultdict(float)
    for sid, v in pnl.items():
        by_sector[sector_of.get(sid) or "unknown"] += v
    shares = {s: v / total for s, v in sorted(by_sector.items())}
    for u in unknown:
        u["share"] = pnl.get(u["security_id"], 0.0) / total
    known = {s: v for s, v in shares.items() if s != "unknown"}
    out.update(contributions=shares, unknown_securities=unknown)
    if not known:
        out.update(status="not_evaluated", reason=SECTOR_NO_KNOWN)
        return {"sector": out}
    top = max(sorted(known), key=lambda s: known[s])
    positive_unknown = sum(u["share"] for u in unknown if u["share"] > 0)
    bound = max(0.0, known[top]) + positive_unknown
    out.update(status="evaluated", max_known_sector=top, max_known_sector_return_contribution=known[top],
               unknown_sector_return_contribution=shares.get("unknown", 0.0),
               unknown_positive_share=positive_unknown)
    return {"sector": out, "max_sector_return_contribution": bound, "max_contribution_sector": top}


def concentration(strategy: Mapping[date, Mapping[str, float]], engine: EngineInputs,
                  sectors: Any = None) -> Dict[str, Any]:
    """The ``concentration`` section. ``sectors`` (``ml.pit_dataset.sectors.PointInTimeSectors``)
    adds the sector share; without it the sector share is not evaluated, with the reason."""
    sim = engine.simulate_base(strategy, cost_bps=0.0)
    pnl: Dict[str, float] = defaultdict(float)
    for f in sim.fills:
        pnl[f.security_id] -= f.notional
    for ev in sim.terminal_events:
        if ev.terminal_return is not None:
            pnl[ev.security_id] += ev.value_before * (1.0 + ev.terminal_return)
    for sid, v in sim.held_at_last_mark_value_end.items():
        pnl[sid] += v
    total = (sim.nav[-1] - 1.0) if sim.nav else 0.0
    residual = total - sum(pnl.values())
    n_reb = len(strategy)
    freq: Dict[str, int] = defaultdict(int)
    for w in strategy.values():
        for sid, x in w.items():
            if x > 0:
                freq[sid] += 1
    sec: Dict[str, Any] = {"n_rebalances": n_reb, "gross_total_return": total, "attribution_residual": residual,
                           "sector": {"status": "not_evaluated", "reason": SECTOR_NOT_EVALUATED}}
    if n_reb:
        top = max(sorted(freq), key=lambda s: freq[s])
        sec.update({"max_symbol_frequency": freq[top] / n_reb, "max_frequency_symbol": top})
    attributes = bool(abs(total) > 1e-12 and abs(residual) <= 1e-9 and pnl)
    if attributes:
        shares = {s: v / total for s, v in pnl.items()}
        top = max(sorted(shares), key=lambda s: shares[s])
        sec.update({"max_symbol_return_contribution": shares[top], "max_contribution_symbol": top})
    else:
        sec["symbol_return_contribution_note"] = (
            "not evaluated: the total P&L is zero or the engine's P&L does not attribute to securities "
            f"(residual {residual:.3g})")
    if sectors is not None:
        sec.update(sector_concentration(strategy, pnl, total, attributes, sectors))
    return sec


def benchmark_section(strategy_payload: dict, benchmark_payload: dict, naive: Dict[str, Any]) -> Dict[str, Any]:
    """The ``benchmark`` section: the strategy half through the existing adapter, the benchmark
    half from the equal-weight run. Refuses runs that did not share the engine config."""
    from ml.governance.adapters import _drop_none, _finite, benchmark_strategy_side, merge

    if (strategy_payload.get("config_hash"), strategy_payload.get("schema")) != (
            benchmark_payload.get("config_hash"), benchmark_payload.get("schema")):
        raise ValueError("strategy and benchmark were not run with the same backtest engine config")
    base = benchmark_payload.get("base") or {}
    side = _drop_none({
        "name": EQUAL_WEIGHT_NAME,
        "benchmark_cumulative_return": _finite(base.get("net_total_return")),
        "benchmark_sharpe": _finite(base.get("net_sharpe")),
        "benchmark_max_drawdown": _finite(base.get("net_max_drawdown")),
        "cost_model_id": ":".join(str(benchmark_payload.get(k)) for k in ("schema", "config_version", "config_hash")),
        "naive_benchmark": naive,
    })
    if benchmark_payload.get("estimated") or base.get("estimated"):
        side["estimated"] = True
    return merge(benchmark_strategy_side(strategy_payload), {"benchmark": side})


__all__ = ["EQUAL_WEIGHT_NAME", "EngineInputs", "NAIVE_NAME", "SECTOR_NOT_ATTRIBUTED", "SECTOR_NOT_EVALUATED",
           "SECTOR_NO_KNOWN", "UNKNOWN_SECTOR_POLICY", "benchmark_section", "concentration", "engine_inputs",
           "equal_weight_signals", "naive_benchmark_test", "rebalance_dates", "sector_concentration",
           "strategy_signals", "top_k"]
