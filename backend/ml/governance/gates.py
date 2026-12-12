"""The 11 promotion gates.

``evaluate(inputs)`` takes one JSON-serialisable evidence bundle and returns a
gate report. Each gate reads exactly one section of the bundle
(``config.GATE_INPUTS``) and ends in one of three states:

* ``pass``           the rule holds on the evidence supplied;
* ``fail``           the evidence shows the rule does not hold;
* ``not_evaluated``  the evidence is missing or malformed.

The verdict is ``PASS`` only when all 11 gates are ``pass``. ``not_evaluated``
is never a pass, and no gate has a default value for a missing input.

Evidence bundle (all sections optional; a missing one makes its gates
``not_evaluated``)::

    walk_forward   {out_of_sample, horizon_days, purge_days, embargo_days,
                    folds: [{train_end, test_start, test_end?}]}
    leakage        {features_checked, feature_timing_violations,
                    label_timing_violations, placebo_ic}
    universe       {point_in_time, n_securities, n_delisted, source?}
    metrics        {directional_accuracy, information_coefficient, ic_hit_rate}
    cost           {cost_model_id?, execution?, base_cost_bps_per_side,
                    net_cumulative_return, net_sharpe,
                    sensitivity: {"<bps>": {net_cumulative_return, net_sharpe}}}
    benchmark      {name?, strategy_net_cumulative_return, strategy_net_sharpe,
                    strategy_max_drawdown, benchmark_cumulative_return,
                    benchmark_sharpe, benchmark_max_drawdown,
                    naive_benchmark: {name?, edge}}
    concentration  {max_symbol_frequency, max_symbol_return_contribution,
                    max_sector_return_contribution}
    regimes        {correction_ic, positive_fraction, n_regimes}
    robustness     {n_planned, runs: [{information_coefficient, net_sharpe}]}
    data_flags     {estimated: bool, estimated_sections?: [..],
                    estimated_fields?: [..], notes?: [..]}

Any section may also carry ``"estimated": true``. Estimated-data flags are
copied into the report (per gate and overall); they never turn into a pass.

Pure Python: no numpy / pandas (this runs inside API handlers).
"""
from __future__ import annotations

import copy
import json
import math
from datetime import date, datetime, timezone
from typing import Any, Callable, Optional

from ml.governance.config import FRAMEWORK, GateConfig, N_GATES, load_config, sha256_json

PASS, FAIL, NOT_EVALUATED = "pass", "fail", "not_evaluated"
VERDICT_PASS, VERDICT_FAIL = "PASS", "FAIL"


class _NotEvaluated(Exception):
    pass


def _num(section: dict, key: str, *, lo: Optional[float] = None, hi: Optional[float] = None) -> float:
    v = section.get(key)
    if v is None:
        raise _NotEvaluated(f"missing input '{key}'")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise _NotEvaluated(f"input '{key}' is not a finite number")
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise _NotEvaluated(f"input '{key}'={v!r} is outside its valid range")
    return v


def _int(section: dict, key: str, *, lo: int = 0) -> int:
    v = section.get(key)
    if v is None:
        raise _NotEvaluated(f"missing input '{key}'")
    if isinstance(v, bool) or not isinstance(v, int):
        raise _NotEvaluated(f"input '{key}' is not an integer")
    if v < lo:
        raise _NotEvaluated(f"input '{key}'={v!r} is outside its valid range")
    return v


def _bool(section: dict, key: str) -> bool:
    v = section.get(key)
    if v is None:
        raise _NotEvaluated(f"missing input '{key}'")
    if not isinstance(v, bool):
        raise _NotEvaluated(f"input '{key}' is not a boolean")
    return v


def _date(v: Any, what: str) -> date:
    if not isinstance(v, str):
        raise _NotEvaluated(f"{what} is missing or not an ISO date")
    try:
        return date.fromisoformat(v[:10])
    except ValueError:
        raise _NotEvaluated(f"{what}={v!r} is not an ISO date") from None


def _result(failures: list, observed: dict) -> tuple:
    return (FAIL if failures else PASS), observed, "; ".join(failures) if failures else "rule holds"


# Each gate: (section, thresholds, config) -> (status, observed, reason).

def _g01(s: dict, th: dict, cfg: GateConfig) -> tuple:
    oos = _bool(s, "out_of_sample")
    horizon = _num(s, "horizon_days", lo=0)
    if horizon <= 0:
        raise _NotEvaluated("input 'horizon_days' must be positive")
    gap = _num(s, "purge_days", lo=0) + _num(s, "embargo_days", lo=0)
    folds = s.get("folds")
    if not isinstance(folds, list) or not folds or not all(isinstance(f, dict) for f in folds):
        raise _NotEvaluated("missing input 'folds' (one entry per walk-forward fold)")
    overlapping = 0
    for i, f in enumerate(folds):
        if _date(f.get("train_end"), f"folds[{i}].train_end") >= _date(f.get("test_start"), f"folds[{i}].test_start"):
            overlapping += 1
    need_gap = horizon * th["min_gap_horizon_multiple"]
    failures = []
    if not oos:
        failures.append("metrics are not out-of-sample")
    if len(folds) < th["min_folds"]:
        failures.append(f"{len(folds)} folds < {th['min_folds']}")
    if overlapping:
        failures.append(f"{overlapping} fold(s) train on or after their test start")
    if gap < need_gap:
        failures.append(f"purge + embargo {gap}d < required {need_gap}d for a {horizon}d horizon")
    return _result(failures, {"out_of_sample": oos, "n_folds": len(folds), "horizon_days": horizon,
                              "gap_days": gap, "required_gap_days": need_gap, "overlapping_folds": overlapping,
                              "first_test_start": folds[0].get("test_start"),
                              "last_test_end": folds[-1].get("test_end")})


def _g02(s: dict, th: dict, cfg: GateConfig) -> tuple:
    checked = _int(s, "features_checked")
    if checked < 1:
        raise _NotEvaluated("the timing audit checked no features")
    fv = _int(s, "feature_timing_violations")
    lv = _int(s, "label_timing_violations")
    placebo = _num(s, "placebo_ic", lo=-1, hi=1)
    failures = []
    if fv > th["max_feature_timing_violations"]:
        failures.append(f"{fv} feature value(s) available after the decision time")
    if lv > th["max_label_timing_violations"]:
        failures.append(f"{lv} label window(s) start at or before the decision time")
    if abs(placebo) >= th["max_abs_placebo_ic"]:
        failures.append(f"|placebo IC| {abs(placebo):.4f} >= {th['max_abs_placebo_ic']}")
    return _result(failures, {"features_checked": checked, "feature_timing_violations": fv,
                              "label_timing_violations": lv, "placebo_ic": placebo})


def _g03(s: dict, th: dict, cfg: GateConfig) -> tuple:
    pit = _bool(s, "point_in_time")
    n = _int(s, "n_securities", lo=1)
    delisted = _int(s, "n_delisted")
    if delisted > n:
        raise _NotEvaluated("input 'n_delisted' exceeds 'n_securities'")
    failures = []
    if not pit:
        failures.append("universe is not point-in-time")
    if delisted < th["min_delisted_securities"]:
        failures.append(f"{delisted} delisted securities in the universe < {th['min_delisted_securities']} "
                        "(survivor-biased)")
    return _result(failures, {"point_in_time": pit, "n_securities": n, "n_delisted": delisted,
                              "source": s.get("source")})


def _g04(s: dict, th: dict, cfg: GateConfig) -> tuple:
    da = _num(s, "directional_accuracy", lo=0, hi=1)
    failures = [] if da >= th["min_directional_accuracy"] else [
        f"directional accuracy {da:.4f} < {th['min_directional_accuracy']}"]
    return _result(failures, {"directional_accuracy": da})


def _g05(s: dict, th: dict, cfg: GateConfig) -> tuple:
    ic = _num(s, "information_coefficient", lo=-1, hi=1)
    failures = [] if ic >= th["min_information_coefficient"] else [
        f"information coefficient {ic:.4f} < {th['min_information_coefficient']}"]
    return _result(failures, {"information_coefficient": ic})


def _g06(s: dict, th: dict, cfg: GateConfig) -> tuple:
    hr = _num(s, "ic_hit_rate", lo=0, hi=1)
    failures = [] if hr > th["min_ic_hit_rate"] else [f"IC hit rate {hr:.4f} <= {th['min_ic_hit_rate']}"]
    return _result(failures, {"ic_hit_rate": hr})


def _bps_key(v: Any) -> str:
    f = float(v)
    return str(int(f)) if f == int(f) else str(f)


def _g07(s: dict, th: dict, cfg: GateConfig) -> tuple:
    base = _num(s, "base_cost_bps_per_side", lo=0)
    cum = _num(s, "net_cumulative_return")
    sharpe = _num(s, "net_sharpe")
    sens = s.get("sensitivity")
    if not isinstance(sens, dict):
        raise _NotEvaluated("missing input 'sensitivity' (net results per cost scenario)")
    try:
        by_bps = {_bps_key(k): v for k, v in sens.items()}
    except (TypeError, ValueError):
        raise _NotEvaluated("input 'sensitivity' keys must be costs in bps per side") from None
    scenarios = {}
    for bps in th["required_sensitivity_bps"]:
        row = by_bps.get(_bps_key(bps))
        if not isinstance(row, dict):
            raise _NotEvaluated(f"missing cost sensitivity scenario {bps} bps per side")
        scenarios[_bps_key(bps)] = {"net_cumulative_return": _num(row, "net_cumulative_return"),
                                    "net_sharpe": _num(row, "net_sharpe")}
    execution = s.get("execution")
    if not isinstance(execution, str) or not execution.strip():
        raise _NotEvaluated("missing input 'execution' (when orders fill relative to the signal)")
    failures = []
    if execution != th["required_execution"]:
        failures.append(f"execution '{execution}' is not the required '{th['required_execution']}'")
    if base < th["min_base_cost_bps_per_side"]:
        failures.append(f"base cost {base} bps per side < {th['min_base_cost_bps_per_side']}")
    if not cum > th["min_net_cumulative_return"]:
        failures.append(f"net cumulative return {cum:.4f} <= {th['min_net_cumulative_return']}")
    if not sharpe > th["min_net_sharpe"]:
        failures.append(f"net Sharpe {sharpe:.4f} <= {th['min_net_sharpe']}")
    return _result(failures, {"cost_model_id": s.get("cost_model_id"), "execution": s.get("execution"),
                              "base_cost_bps_per_side": base, "net_cumulative_return": cum, "net_sharpe": sharpe,
                              "gross_cumulative_return": s.get("gross_cumulative_return"),
                              "sensitivity": scenarios})


def _g08(s: dict, th: dict, cfg: GateConfig) -> tuple:
    cum, b_cum = _num(s, "strategy_net_cumulative_return"), _num(s, "benchmark_cumulative_return")
    sharpe, b_sharpe = _num(s, "strategy_net_sharpe"), _num(s, "benchmark_sharpe")
    mdd, b_mdd = _num(s, "strategy_max_drawdown"), _num(s, "benchmark_max_drawdown")
    naive = s.get("naive_benchmark")
    if not isinstance(naive, dict):
        raise _NotEvaluated("missing input 'naive_benchmark' (test against the random-walk benchmark)")
    edge = _bool(naive, "edge")
    failures = []
    if not cum > b_cum:
        failures.append(f"net cumulative return {cum:.4f} <= benchmark {b_cum:.4f}")
    if not sharpe > b_sharpe:
        failures.append(f"net Sharpe {sharpe:.4f} <= benchmark {b_sharpe:.4f}")
    if not abs(mdd) <= abs(b_mdd):
        failures.append(f"max drawdown {mdd:.4f} deeper than benchmark {b_mdd:.4f}")
    if not edge:
        failures.append("no statistically supported edge over the naive benchmark")
    return _result(failures, {"benchmark": s.get("name"), "strategy_net_cumulative_return": cum,
                              "benchmark_cumulative_return": b_cum, "strategy_net_sharpe": sharpe,
                              "benchmark_sharpe": b_sharpe, "strategy_max_drawdown": mdd,
                              "benchmark_max_drawdown": b_mdd,
                              "naive_benchmark": {"name": naive.get("name"), "edge": edge}})


def _g09(s: dict, th: dict, cfg: GateConfig) -> tuple:
    observed, failures = {}, []
    for key in ("max_symbol_frequency", "max_symbol_return_contribution", "max_sector_return_contribution"):
        observed[key] = _num(s, key)
        if observed[key] > th[key]:
            failures.append(f"{key} {observed[key]:.4f} > {th[key]}")
    return _result(failures, observed)


def _g10(s: dict, th: dict, cfg: GateConfig) -> tuple:
    n = _int(s, "n_regimes", lo=1)
    corr = _num(s, "correction_ic", lo=-1, hi=1)
    frac = _num(s, "positive_fraction", lo=0, hi=1)
    failures = []
    if not corr > th["min_correction_ic"]:
        failures.append(f"correction-regime IC {corr:.4f} <= {th['min_correction_ic']}")
    if frac < th["min_regime_positive_fraction"]:
        failures.append(f"{frac:.2f} of regimes have a positive IC < {th['min_regime_positive_fraction']}")
    return _result(failures, {"n_regimes": n, "correction_ic": corr, "positive_fraction": frac})


def _g11(s: dict, th: dict, cfg: GateConfig) -> tuple:
    planned = _int(s, "n_planned")
    runs = s.get("runs")
    if not isinstance(runs, list) or not all(isinstance(r, dict) for r in runs):
        raise _NotEvaluated("missing input 'runs' (one entry per robustness re-run)")
    min_ic = cfg.threshold("G05_information_coefficient", "min_information_coefficient")
    ics = [_num(r, "information_coefficient", lo=-1, hi=1) for r in runs]
    sharpes = [_num(r, "net_sharpe") for r in runs]
    failures = []
    if planned < th["min_runs"]:
        failures.append(f"{planned} re-runs planned < {th['min_runs']}")
    if len(runs) < planned:
        failures.append(f"only {len(runs)} of {planned} planned re-runs ran")
    bad_ic = sum(1 for x in ics if x < min_ic)
    if bad_ic:
        failures.append(f"{bad_ic} re-run(s) below the information-coefficient minimum {min_ic}")
    bad_sharpe = sum(1 for x in sharpes if not x > th["min_run_net_sharpe"])
    if bad_sharpe:
        failures.append(f"{bad_sharpe} re-run(s) with net Sharpe <= {th['min_run_net_sharpe']}")
    return _result(failures, {"n_planned": planned, "n_runs": len(runs),
                              "min_information_coefficient": min(ics) if ics else None,
                              "min_net_sharpe": min(sharpes) if sharpes else None,
                              "information_coefficient_minimum_applied": min_ic})


_EVALUATORS: dict[str, Callable] = {
    "G01_walk_forward_validation": _g01, "G02_leakage_prevention": _g02, "G03_survivorship_bias_control": _g03,
    "G04_directional_accuracy": _g04, "G05_information_coefficient": _g05, "G06_ic_consistency": _g06,
    "G07_cost_adjusted_performance": _g07, "G08_benchmark_comparison": _g08, "G09_concentration_limits": _g09,
    "G10_regime_robustness": _g10, "G11_robustness_reruns": _g11,
}


def _normalise(inputs: Any) -> dict:
    """A deep copy of the bundle that is guaranteed to be plain JSON (NaN and
    infinity become null, so a non-finite metric can never be compared)."""
    if inputs is None:
        return {}
    if not isinstance(inputs, dict):
        raise TypeError("gate inputs must be a mapping")

    def clean(o):
        if isinstance(o, dict):
            return {str(k): clean(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [clean(v) for v in o]
        if isinstance(o, float) and not math.isfinite(o):
            return None
        if o is None or isinstance(o, (bool, int, float, str)):
            return o
        return str(o)

    return json.loads(json.dumps(clean(copy.deepcopy(inputs))))


def estimated_flags(inputs: dict) -> tuple:
    """(overall, sections, fields). overall is True / False, or None when the
    bundle does not say whether estimated data was used."""
    flags = inputs.get("data_flags") if isinstance(inputs.get("data_flags"), dict) else {}
    sections = {str(s) for s in (flags.get("estimated_sections") or []) if isinstance(s, str)}
    for name, sec in inputs.items():
        if name != "data_flags" and isinstance(sec, dict) and sec.get("estimated") is True:
            sections.add(name)
    fields = sorted({str(f) for f in (flags.get("estimated_fields") or [])})
    declared = flags.get("estimated")
    if declared is True or sections or fields:
        overall: Optional[bool] = True
    elif declared is False:
        overall = False
    else:
        overall = None
    return overall, sorted(sections), fields


def evaluate(inputs: Optional[dict], config: Optional[GateConfig] = None, *,
             now: Optional[datetime] = None) -> dict:
    """Evaluate the 11 gates on one evidence bundle and return the gate report."""
    cfg = config or load_config()
    data = _normalise(inputs)
    overall_est, est_sections, est_fields = estimated_flags(data)
    results = []
    for spec in cfg.gates:
        section = data.get(spec.input)
        observed: dict = {}
        if not isinstance(section, dict) or not section:
            status, reason = NOT_EVALUATED, f"missing input section '{spec.input}'"
        else:
            try:
                status, observed, reason = _EVALUATORS[spec.id](section, spec.thresholds, cfg)
            except _NotEvaluated as e:
                status, reason = NOT_EVALUATED, str(e)
        results.append({
            "id": spec.id, "title": spec.title, "status": status, "rule": spec.rule,
            "input": spec.input, "thresholds": dict(spec.thresholds), "evidence": observed, "reason": reason,
            "estimated": spec.input in est_sections,
        })
    counts = {s: sum(1 for r in results if r["status"] == s) for s in (PASS, FAIL, NOT_EVALUATED)}
    verdict = VERDICT_PASS if counts[PASS] == N_GATES == len(results) else VERDICT_FAIL
    return {
        "framework": FRAMEWORK,
        "schema_version": cfg.schema_version,
        "framework_version": cfg.framework_version,
        "config_sha256": cfg.sha256,
        "config_approved": cfg.approved,
        "evaluated_at": (now or datetime.now(timezone.utc)).isoformat(),
        "verdict": verdict,
        "gates_total": len(results),
        "gates_passed": counts[PASS],
        "gates_failed": counts[FAIL],
        "gates_not_evaluated": counts[NOT_EVALUATED],
        "blocking_gates": [r["id"] for r in results if r["status"] != PASS],
        "estimated_data": overall_est,
        "estimated_sections": est_sections,
        "estimated_fields": est_fields,
        "gates": results,
        "inputs": data,
        "inputs_sha256": sha256_json(data),
    }


def summary(report: dict) -> dict:
    """The compact form stored next to status files and returned by the API."""
    return {k: report.get(k) for k in (
        "framework", "framework_version", "config_sha256", "evaluated_at", "verdict", "gates_total",
        "gates_passed", "gates_failed", "gates_not_evaluated", "blocking_gates", "estimated_data")} | {
        "gates": {g["id"]: g["status"] for g in report.get("gates", [])}}


def verify_report(report: Any, config: Optional[GateConfig] = None) -> tuple:
    """(ok, reason). A report is trusted only if re-evaluating its own inputs
    under the current, approved config gives the same per-gate result and the
    verdict is PASS. A report produced under another config is not valid."""
    cfg = config or load_config()
    if not isinstance(report, dict) or report.get("framework") != FRAMEWORK:
        return False, "not a gate report from ml.governance"
    if report.get("config_sha256") != cfg.sha256:
        return False, "gate report was produced under a different gate configuration; re-evaluate"
    if report.get("inputs_sha256") != sha256_json(_normalise(report.get("inputs"))):
        return False, "gate report inputs do not match their recorded hash"
    fresh = evaluate(report.get("inputs"), cfg)
    stated = {g.get("id"): g.get("status") for g in report.get("gates") or [] if isinstance(g, dict)}
    if stated != {g["id"]: g["status"] for g in fresh["gates"]} or report.get("verdict") != fresh["verdict"]:
        return False, "gate report does not match a re-evaluation of its own inputs"
    if fresh["verdict"] != VERDICT_PASS:
        return False, "gate report verdict is FAIL: " + ", ".join(fresh["blocking_gates"])
    return True, "all 11 gates pass"
