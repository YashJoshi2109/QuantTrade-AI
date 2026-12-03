"""Build the gate evidence bundle from what existing pipelines produce.

Each adapter fills only the sections its source can actually prove. A section
it cannot fill is left out, so the gates that need it are ``not_evaluated``
(never a pass). Nothing here invents a value.

Pure Python: inputs are plain dicts (JSON documents), not DataFrames.
"""
from __future__ import annotations

import math
from typing import Any, Iterable, Mapping, Optional


def _finite(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return v


def _mean(values: Iterable[Any]) -> Optional[float]:
    xs = [x for x in (_finite(v) for v in values) if x is not None]
    return sum(xs) / len(xs) if xs else None


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def merge(*bundles: Optional[dict]) -> dict:
    """Combine evidence bundles section by section; later bundles win per
    key. ``data_flags.estimated`` is sticky: once true it stays true."""
    out: dict = {}
    for b in bundles:
        for name, sec in (b or {}).items():
            if not isinstance(sec, dict):
                continue
            cur = dict(out.get(name) or {})
            est = cur.get("estimated") is True or sec.get("estimated") is True
            lists = {k: sorted(set(cur.get(k) or []) | set(sec.get(k) or []))
                     for k in ("estimated_sections", "estimated_fields", "notes") if name == "data_flags"
                     and (cur.get(k) or sec.get(k))}
            cur.update(sec)
            cur.update(lists)
            if est:
                cur["estimated"] = True
            out[name] = cur
    return out


# ── timing audit (leakage gate input) ────────────────────────────────────────

def timing_audit(rows: Iterable[dict]) -> dict:
    """Count look-ahead violations in (decision, feature, label) timestamps.

    Each row: ``{"decision_time", "feature_available_at": {feature: time},
    "label_start"}`` with ISO-8601 strings (compared as strings, so use one
    format and one timezone). A feature is a violation when it became
    available after the decision time; a label when its window starts at or
    before the decision time. Returns the ``leakage`` section fields except
    ``placebo_ic``, which the caller measures on its predictions."""
    features: set = set()
    f_viol = l_viol = n = 0
    for r in rows:
        n += 1
        t = r["decision_time"]
        for name, avail in (r.get("feature_available_at") or {}).items():
            features.add(name)
            if avail is None or avail > t:
                f_viol += 1
        if r.get("label_start") is None or r["label_start"] <= t:
            l_viol += 1
    return {"rows_checked": n, "features_checked": len(features), "feature_timing_violations": f_viol,
            "label_timing_violations": l_viol}


# ── universe (survivorship gate input) ───────────────────────────────────────

def universe_evidence(*, point_in_time: bool, n_securities: int, n_delisted: int, source: str,
                      estimated: bool = False) -> dict:
    """The ``universe`` section, from a security master's counts for the
    evaluated universe: how many securities, how many of them are delisted
    today, and whether membership was resolved point-in-time."""
    sec = {"point_in_time": bool(point_in_time), "n_securities": int(n_securities),
           "n_delisted": int(n_delisted), "source": source}
    if estimated:
        sec["estimated"] = True
    return {"universe": sec}


# Security-master history statuses (data.security_master.status.HistoryStatus values)
# that mean "no longer trading": the names a survivor-biased universe is missing.
ENDED_STATUSES = ("delisted", "acquired_merged", "bankrupt")
UNPROVEN_STATUSES = ("missing_data", "unresolved")


def universe_from_history_status(status_counts: dict, *, point_in_time: bool, source: str) -> dict:
    """The ``universe`` section from a count of securities per history status
    (``{"active": n, "delisted": n, "acquired_merged": n, "bankrupt": n,
    "missing_data": n, "unresolved": n}``).

    Securities whose history is ``missing_data`` or ``unresolved`` are counted
    in the universe but not as delisted (unproven is not evidence), and they
    mark the section as resting on estimated data."""
    counts = {str(k): int(v) for k, v in (status_counts or {}).items()}
    ended = sum(counts.get(s, 0) for s in ENDED_STATUSES)
    unproven = sum(counts.get(s, 0) for s in UNPROVEN_STATUSES)
    out = universe_evidence(point_in_time=point_in_time, n_securities=sum(counts.values()), n_delisted=ended,
                            source=source, estimated=unproven > 0)
    out["universe"]["status_counts"] = counts
    if unproven:
        out["data_flags"] = {"estimated": True, "estimated_sections": ["universe"],
                             "estimated_fields": [f"history_status:{s}" for s in UNPROVEN_STATUSES if counts.get(s)]}
    return out


def universe_from_snapshots(snapshots: Iterable[Any], *, targets_by_date: Mapping[Any, Iterable[str]],
                            source: str) -> dict:
    """The ``universe`` section from security-master universe snapshots
    (``data.security_master.status.universe_as_of``, one per signal date), read
    by attribute so this module does not import the offline data package.

    Each snapshot must have ``membership_date``, ``status_as_of``,
    ``status_counts`` (every history status, zero included) and ``members``
    (each with ``security_id`` and ``status``). All snapshots must read status
    on the same ``status_as_of`` date, normally the end of the evaluation.

    A snapshot proves who was in the universe on its ``membership_date``. It
    does not prove that the evaluation used that universe, so the caller states
    what the evaluation targeted: ``targets_by_date`` maps each signal date to
    the security IDs it could hold (the backtest's signals). ``point_in_time``
    is true only when every signal date has a snapshot for that date and every
    security targeted on it is a member of that snapshot. Otherwise it is
    false, a note says why and the survivorship gate fails.

    ``n_securities`` is the number of distinct members over all snapshots;
    ``n_delisted`` counts those whose status is delisted, acquired/merged or
    bankrupt on ``status_as_of``.

    Snapshots whose counts do not describe their members, that carry a status
    this module does not know, that disagree on ``status_as_of`` or on a
    security's status, or whose statuses are read before a membership date,
    raise ``ValueError``: that is not evidence."""
    known = set(ENDED_STATUSES) | set(UNPROVEN_STATUSES) | {"active"}
    by_date: dict = {}
    status_of: dict = {}
    status_dates = set()
    for snap in snapshots:
        counts = {str(k): v for k, v in dict(getattr(snap, "status_counts")).items()}
        if set(counts) - known:
            raise ValueError(f"unknown history status in a snapshot: {sorted(set(counts) - known)}")
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in counts.values()):
            raise ValueError("snapshot status counts must be non-negative integers")
        members = {}
        for m in getattr(snap, "members"):
            st = getattr(m, "status")
            members[str(getattr(m, "security_id"))] = str(getattr(st, "value", st))
        tally = {s: sum(1 for v in members.values() if v == s) for s in counts}
        if len(members) != len(list(getattr(snap, "members"))) or tally != counts:
            raise ValueError("snapshot status counts do not describe its members")
        membership, status_date = getattr(snap, "membership_date"), getattr(snap, "status_as_of")
        if status_date < membership:
            raise ValueError(f"snapshot statuses are as of {status_date}, before its membership date {membership}")
        if membership in by_date:
            raise ValueError(f"two snapshots for membership date {membership}")
        for sid, st in members.items():
            if status_of.setdefault(sid, st) != st:
                raise ValueError(f"snapshots disagree on the status of {sid}")
        by_date[membership] = set(members)
        status_dates.add(status_date)
    if not by_date:
        raise ValueError("no universe snapshot was supplied")
    if len(status_dates) != 1:
        raise ValueError(f"snapshots read status on different dates: {sorted(str(d) for d in status_dates)}")

    targets = {d: {str(s) for s in ids} for d, ids in dict(targets_by_date).items()}
    uncovered = sorted(str(d) for d in targets if d not in by_date)
    outside = sorted({s for d, ids in targets.items() if d in by_date for s in ids - by_date[d]})
    problems = []
    if not targets or not any(targets.values()):
        problems.append("no targeted securities were stated for the universe snapshots")
    if uncovered:
        problems.append(f"{len(uncovered)} signal date(s) have no universe snapshot")
    if outside:
        problems.append(f"{len(outside)} targeted securities were not universe members on their signal date")

    counts = {s: 0 for s in sorted(known)}
    for st in status_of.values():
        counts[st] += 1
    out = universe_from_history_status(counts, point_in_time=not problems, source=source)
    out["universe"]["membership_dates"] = sorted(d.isoformat() for d in by_date)
    out["universe"]["status_as_of"] = next(iter(status_dates)).isoformat()
    out["universe"]["n_targeted"] = len({s for ids in targets.values() for s in ids})
    if problems:
        flags = dict(out.get("data_flags") or {})
        flags.setdefault("estimated", False)
        flags["notes"] = sorted(set(flags.get("notes") or []) | set(problems))
        out["data_flags"] = flags
    return out


# ── research backtest (cost gate input) ──────────────────────────────────────

# What the benchmark gate needs that ``BacktestReport.gate_payload()`` does not
# carry: the research backtest runs the strategy only. These have to come from a
# benchmark run over the same sessions and a naive-benchmark test.
BENCHMARK_INPUTS_NOT_IN_BACKTEST_PAYLOAD = (
    "benchmark_cumulative_return", "benchmark_sharpe", "benchmark_max_drawdown", "naive_benchmark")


def benchmark_strategy_side(payload: dict) -> dict:
    """The strategy half of the ``benchmark`` section from the research
    backtest's ``gate_payload()`` (base case, net of costs). The benchmark half
    (``BENCHMARK_INPUTS_NOT_IN_BACKTEST_PAYLOAD``) is not in the payload and is
    not invented here, so with this alone the benchmark gate is
    ``not_evaluated`` and names the first missing input. Combine with a
    benchmark bundle through ``merge``."""
    base = payload.get("base") or {}
    side = _drop_none({
        "strategy_net_cumulative_return": _finite(base.get("net_total_return")),
        "strategy_net_sharpe": _finite(base.get("net_sharpe")),
        "strategy_max_drawdown": _finite(base.get("net_max_drawdown")),
    })
    if not side:
        return {}
    if bool(payload.get("estimated")) or bool(base.get("estimated")):
        side["estimated"] = True
    return {"benchmark": side}



def from_backtest_gate_payload(payload: dict) -> dict:
    """``cost`` section + estimated-data flags from the research backtest's
    ``BacktestReport.gate_payload()``: base case = base execution mode at the
    base cost; one sensitivity row per other cost level in the base mode."""
    base = payload.get("base") or {}
    base_bps = _finite(base.get("cost_bps_per_side"))
    sens = {}
    for row in payload.get("cost_sensitivity") or []:
        bps = _finite(row.get("cost_bps_per_side"))
        if bps is None or bps == base_bps:
            continue
        key = str(int(bps)) if bps == int(bps) else str(bps)
        sens[key] = _drop_none({"net_cumulative_return": _finite(row.get("net_total_return")),
                                "net_sharpe": _finite(row.get("net_sharpe"))})
    cost = _drop_none({
        "cost_model_id": ":".join(str(payload.get(k)) for k in ("schema", "config_version", "config_hash")),
        "execution": base.get("execution_mode"),
        "base_cost_bps_per_side": base_bps,
        "net_cumulative_return": _finite(base.get("net_total_return")),
        "net_sharpe": _finite(base.get("net_sharpe")),
        "gross_cumulative_return": _finite(base.get("gross_total_return")),
        "sensitivity": sens or None,
    })
    estimated = bool(payload.get("estimated")) or bool(base.get("estimated"))
    if estimated:
        cost["estimated"] = True
    notes = []
    if payload.get("costs_provisional"):
        notes.append("backtest cost levels are provisional")
    flags = {"estimated": estimated,
             "estimated_fields": sorted(str(r) for r in payload.get("estimated_reasons") or [])}
    if notes:
        flags["notes"] = notes
    return {"cost": cost, "data_flags": flags}


# ── LSTM training summary ────────────────────────────────────────────────────

def from_train_summary(summary: dict) -> dict:
    """Evidence from ``ml/train_summary.json``. It carries only held-out DA
    and IC per horizon, averaged across completed horizons (the same average
    the old auto-promote used). Every other section is absent: this training
    path has no walk-forward folds, timing audit, universe proof, cost model,
    benchmark, concentration, regime or robustness evidence."""
    done = [r for r in (summary or {}).get("results") or []
            if isinstance(r, dict) and r.get("status") == "completed"]
    tm = [r.get("test_metrics") or {} for r in done]
    metrics = _drop_none({
        "directional_accuracy": _mean(m.get("directional_accuracy") for m in tm),
        "information_coefficient": _mean(m.get("information_coefficient") for m in tm),
    })
    if metrics:
        metrics["per_horizon"] = [
            _drop_none({"horizon": r.get("horizon"),
                        "directional_accuracy": _finite((r.get("test_metrics") or {}).get("directional_accuracy")),
                        "information_coefficient":
                            _finite((r.get("test_metrics") or {}).get("information_coefficient"))})
            for r in done]
    return {"metrics": metrics} if metrics else {}


def from_metric_averages(avg_da: Any, avg_ic: Any) -> dict:
    """Evidence when only the two averages are known (legacy auto-promote)."""
    metrics = _drop_none({"directional_accuracy": _finite(avg_da), "information_coefficient": _finite(avg_ic)})
    return {"metrics": metrics} if metrics else {}


# ── research gate pipeline (ml.gate_pipeline) ────────────────────────────────

def from_gate_pipeline(best: dict, robustness: Optional[dict], meta: Optional[dict],
                       cost_bps_per_side: Optional[float] = None) -> dict:
    """Evidence from one gate-pipeline variant summary, its robustness block
    and the run meta.

    Not provided by that pipeline today, so left out: directional accuracy,
    a feature / label timing audit (only the placebo IC is measured), proof
    that the universe contains delisted names, cost sensitivity scenarios and
    a naive-benchmark test. Supply those with ``merge``."""
    meta, rob = meta or {}, robustness or {}
    bt = best.get("backtest") or {}
    out: dict = {}

    wf = meta.get("walk_forward") or {}
    folds = [_drop_none({"train_end": f.get("train_end"), "test_start": f.get("test_start"),
                         "test_end": f.get("test_end")})
             for f in best.get("folds") or [] if isinstance(f, dict)]
    horizon = _finite(wf.get("horizon"))
    if folds and horizon is not None:
        out["walk_forward"] = _drop_none({
            "out_of_sample": True, "horizon_days": horizon,
            "purge_days": horizon if wf.get("purged") else 0,
            "embargo_days": _finite(wf.get("embargo")), "folds": folds})

    placebo = _finite(best.get("placebo_ic"))
    if placebo is not None:
        out["leakage"] = {"placebo_ic": placebo}

    metrics = _drop_none({"information_coefficient": _finite(best.get("mean_ic")),
                          "ic_hit_rate": _finite(best.get("ic_hit_rate"))})
    if metrics:
        out["metrics"] = metrics

    if "error" not in bt and bt:
        cost = _drop_none({
            # The pipeline's target is close(t+h) - close(t): it fills at the signal bar's own close.
            "cost_model_id": "ml.phase9_ic.backtest:turnover", "execution": "signal_close",
            "base_cost_bps_per_side": _finite(cost_bps_per_side),
            "net_cumulative_return": _finite(bt.get("cumulative_return")), "net_sharpe": _finite(bt.get("sharpe")),
            "gross_cumulative_return": _finite(bt.get("cumulative_return_gross"))})
        if cost:
            out["cost"] = cost
        bench = _drop_none({
            "name": "SPY", "strategy_net_cumulative_return": _finite(bt.get("cumulative_return")),
            "strategy_net_sharpe": _finite(bt.get("sharpe")),
            "strategy_max_drawdown": _finite(bt.get("max_drawdown")),
            "benchmark_cumulative_return": _finite(bt.get("spy_cumulative_return")),
            "benchmark_sharpe": _finite(bt.get("spy_sharpe")),
            "benchmark_max_drawdown": _finite(bt.get("spy_max_drawdown"))})
        if len(bench) > 1:
            out["benchmark"] = bench
        conc = _drop_none({k: _finite(bt.get(k)) for k in (
            "max_symbol_frequency", "max_symbol_return_contribution", "max_sector_return_contribution")})
        if conc:
            out["concentration"] = conc

    reg = best.get("regime_ic") or {}
    if reg:
        ics = [_finite((v or {}).get("mean_ic")) for v in reg.values()]
        if all(x is not None for x in ics):
            out["regimes"] = _drop_none({
                "n_regimes": len(ics), "positive_fraction": sum(1 for x in ics if x > 0) / len(ics),
                "correction_ic": _finite((reg.get("correction") or {}).get("mean_ic"))})

    runs = rob.get("runs")
    if isinstance(runs, list) and isinstance(rob.get("n_planned"), int):
        out["robustness"] = {
            "n_planned": rob["n_planned"],
            "runs": [_drop_none({"information_coefficient": _finite(r.get("mean_ic")),
                                 "net_sharpe": _finite(r.get("sharpe"))}) for r in runs if isinstance(r, dict)]}
    return out
