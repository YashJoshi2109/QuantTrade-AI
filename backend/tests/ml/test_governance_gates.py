"""The 11-gate promotion framework: config control, gate rules, adapters, CLI.

No network, no database: everything runs on in-memory evidence bundles.
"""
from __future__ import annotations

import copy
import json

import pytest

from governance_fakes import approved_config, backtest_gate_payload, passing_inputs
from ml.governance import adapters, config as gconfig, gates
from ml.governance.__main__ import main as cli

GATE_IDS = list(gconfig.GATE_INPUTS)


def _status(report: dict, gate_id: str) -> str:
    return next(g["status"] for g in report["gates"] if g["id"] == gate_id)


def _only_blocker(inputs: dict) -> list:
    return gates.evaluate(inputs)["blocking_gates"]


# ── config: one versioned file, change control ───────────────────────────────

def test_repo_config_is_valid_has_11_gates_and_a_matching_record():
    cfg = gconfig.load_config()
    assert cfg.schema_version == 1 and cfg.framework_version
    assert [g.id for g in cfg.gates] == GATE_IDS and len(cfg.gates) == 11
    assert cfg.approval["config_sha256"] == cfg.sha256
    for g in cfg.gates:
        assert g.rule and g.title and g.input and g.thresholds


def test_production_minimums_are_exactly_da_54_and_ic_05():
    cfg = gconfig.load_config()
    assert cfg.threshold("G04_directional_accuracy", "min_directional_accuracy") == 0.54
    assert cfg.threshold("G05_information_coefficient", "min_information_coefficient") == 0.05
    assert gconfig.PRODUCTION_MINIMUMS == {
        ("G04_directional_accuracy", "min_directional_accuracy"): 0.54,
        ("G05_information_coefficient", "min_information_coefficient"): 0.05,
    }


def test_thresholds_carried_over_from_earlier_mechanisms_are_unchanged():
    cfg = gconfig.load_config()
    assert cfg.threshold("G02_leakage_prevention", "max_abs_placebo_ic") == 0.02        # ml.ci_gate
    assert cfg.threshold("G06_ic_consistency", "min_ic_hit_rate") == 0.55               # 10-condition scorecard
    assert cfg.thresholds()["G09_concentration_limits"] == {
        "max_symbol_frequency": 0.40, "max_symbol_return_contribution": 0.20, "max_sector_return_contribution": 0.35}
    assert cfg.thresholds()["G10_regime_robustness"] == {
        "min_correction_ic": -0.05, "min_regime_positive_fraction": 0.60}
    assert cfg.threshold("G07_cost_adjusted_performance", "min_base_cost_bps_per_side") == 10
    assert cfg.threshold("G07_cost_adjusted_performance", "required_sensitivity_bps") == [5, 25, 50]
    assert cfg.threshold("G07_cost_adjusted_performance", "required_execution") == "next_close"


@pytest.mark.parametrize("gate_id,key,value", [
    ("G06_ic_consistency", "min_ic_hit_rate", 0.50),                      # loosened
    ("G09_concentration_limits", "max_symbol_frequency", 0.30),           # tightened
    ("G11_robustness_reruns", "min_runs", 3),
])
def test_unapproved_threshold_change_fails_loudly(tmp_path, gate_id, key, value):
    _, cfg_path, appr_path = approved_config(tmp_path)

    import yaml
    raw = yaml.safe_load(cfg_path.read_text())
    next(g for g in raw["gates"] if g["id"] == gate_id)["thresholds"][key] = value
    cfg_path.write_text(yaml.safe_dump(raw, sort_keys=False))

    with pytest.raises(gconfig.UnapprovedThresholdChange) as e:
        gconfig.load_config(cfg_path, appr_path)
    assert f"{gate_id}.{key}" in str(e.value)          # the error names what changed

    # a recorded approval for the new content makes it loadable again, and records the change
    entry = gconfig.approve(approved_by="test-reviewer", reference="test://review/2", summary="test",
                            path=cfg_path, approvals_path=appr_path)
    assert f"{gate_id}.{key}" in entry["threshold_changes"]
    cfg = gconfig.load_config(cfg_path, appr_path)
    assert cfg.approved and cfg.threshold(gate_id, key) == value


def test_config_with_no_record_at_all_is_refused(tmp_path):
    _, cfg_path, appr_path = approved_config(tmp_path, approve=False)
    with pytest.raises(gconfig.UnapprovedThresholdChange):
        gconfig.load_config(cfg_path, appr_path)


def test_rule_text_and_version_are_under_change_control_too(tmp_path):
    _, cfg_path, appr_path = approved_config(tmp_path)
    original = cfg_path.read_text()
    for old, new in (('framework_version: "1.0.0"', 'framework_version: "9.9.9"'),
                     ("Fraction of out-of-sample periods", "Share of out-of-sample periods")):
        assert old in original
        cfg_path.write_text(original.replace(old, new))
        with pytest.raises(gconfig.UnapprovedThresholdChange):
            gconfig.load_config(cfg_path, appr_path)
    # comments and formatting are not content
    cfg_path.write_text("# a new comment\n" + original)
    assert gconfig.load_config(cfg_path, appr_path).approved


def test_reverting_to_an_older_approved_config_needs_a_new_approval(tmp_path):
    _, cfg_path, appr_path = approved_config(tmp_path)
    original = cfg_path.read_text()

    def loosen(raw):
        next(g for g in raw["gates"] if g["id"] == "G06_ic_consistency")["thresholds"]["min_ic_hit_rate"] = 0.6
    import yaml
    raw = yaml.safe_load(original)
    loosen(raw)
    cfg_path.write_text(yaml.safe_dump(raw, sort_keys=False))
    gconfig.approve(approved_by="test-reviewer", reference="test://review/2", summary="t", path=cfg_path,
                    approvals_path=appr_path)
    cfg_path.write_text(original)
    with pytest.raises(gconfig.UnapprovedThresholdChange):
        gconfig.load_config(cfg_path, appr_path)


@pytest.mark.parametrize("gate_id,key,value", [
    ("G04_directional_accuracy", "min_directional_accuracy", 0.51),       # looser
    ("G04_directional_accuracy", "min_directional_accuracy", 0.60),       # tighter
    ("G05_information_coefficient", "min_information_coefficient", 0.03),
    ("G05_information_coefficient", "min_information_coefficient", -0.05),
])
def test_production_minimum_cannot_move_even_with_an_approval_record(tmp_path, gate_id, key, value):
    def mutate(raw):
        next(g for g in raw["gates"] if g["id"] == gate_id)["thresholds"][key] = value
    with pytest.raises(gconfig.ProductionMinimumViolation):       # the approval itself is refused
        approved_config(tmp_path, mutate=mutate)
    _, cfg_path, appr_path = approved_config(tmp_path, mutate=mutate, approve=False)
    with pytest.raises(gconfig.ProductionMinimumViolation):
        gconfig.load_config(cfg_path, appr_path, require_approval=False)


@pytest.mark.parametrize("mutate", [
    lambda raw: raw["gates"].pop(),                                              # 10 gates
    lambda raw: raw["gates"].append(dict(raw["gates"][0])),                      # 12 gates
    lambda raw: raw["gates"][2].__setitem__("id", "G03_renamed"),
    lambda raw: raw["gates"][2]["thresholds"].pop("min_delisted_securities"),    # threshold removed
    lambda raw: raw["gates"][2]["thresholds"].__setitem__("require_point_in_time", False),   # check switched off
    lambda raw: raw["gates"][7]["thresholds"].__setitem__("require_naive_benchmark_edge", False),
    lambda raw: raw.__setitem__("pass_policy", "8_of_11"),
    lambda raw: raw.__setitem__("schema_version", 2),
])
def test_malformed_gate_list_is_refused(tmp_path, mutate):
    with pytest.raises(gconfig.GateConfigError):
        approved_config(tmp_path, mutate=mutate)


def test_proposed_record_allows_evaluation_but_is_not_an_approval(tmp_path):
    cfg, cfg_path, appr_path = approved_config(tmp_path)
    data = json.loads(appr_path.read_text())
    data["approvals"] = [{"status": "proposed", "config_sha256": cfg.sha256, "framework_version": "1.0.0"}]
    appr_path.write_text(json.dumps(data))
    proposed = gconfig.load_config(cfg_path, appr_path)
    assert proposed.approved is False
    assert gates.evaluate(passing_inputs(), proposed)["config_approved"] is False
    # a record with no status, or an "approved" one without approver / reference, is no record
    for bad in ({"config_sha256": cfg.sha256, "framework_version": "1.0.0"},
                {"status": "approved", "config_sha256": cfg.sha256, "framework_version": "1.0.0"}):
        appr_path.write_text(json.dumps({"schema_version": 1, "approvals": [bad]}))
        with pytest.raises(gconfig.UnapprovedThresholdChange):
            gconfig.load_config(cfg_path, appr_path)


def test_repo_baseline_record_does_not_claim_an_approval_nobody_gave():
    """The committed record is either a proposal or a real approval with an
    approver and a review reference; never an approval with blanks."""
    a = gconfig.load_config().approval
    if a["status"] == "approved":
        assert a["approved_by"].strip() and a["reference"].strip()
    else:
        assert a["status"] == "proposed" and "approved_by" not in a


# ── gates: pass / fail / not evaluated ───────────────────────────────────────

def test_all_11_gates_pass_on_complete_evidence():
    r = gates.evaluate(passing_inputs())
    assert r["verdict"] == "PASS" and r["gates_total"] == 11 and r["gates_passed"] == 11
    assert r["blocking_gates"] == [] and r["estimated_data"] is False
    assert [g["id"] for g in r["gates"]] == GATE_IDS
    for g in r["gates"]:            # every gate reports its rule, thresholds and evidence
        assert g["rule"] and g["thresholds"] and g["evidence"] and g["status"] == "pass"
    assert r["framework"] == "ml.governance" and r["config_sha256"] == gconfig.load_config().sha256


def test_no_evidence_means_nothing_is_evaluated_and_nothing_passes():
    for empty in (None, {}, {"metrics": {}}, {"unknown_section": {"x": 1}}):
        r = gates.evaluate(empty)
        assert r["verdict"] == "FAIL" and r["gates_passed"] == 0 and r["gates_not_evaluated"] == 11
        assert r["estimated_data"] is None          # unknown, not "no"


@pytest.mark.parametrize("section", sorted(set(gconfig.GATE_INPUTS.values())))
def test_a_missing_section_is_not_evaluated_never_a_pass(section):
    inputs = passing_inputs()
    del inputs[section]
    r = gates.evaluate(inputs)
    needing = [g for g, sec in gconfig.GATE_INPUTS.items() if sec == section]
    assert r["verdict"] == "FAIL" and r["blocking_gates"] == needing
    assert all(_status(r, g) == "not_evaluated" for g in needing)


def _leaf_paths(d: dict, prefix=()):
    for k, v in d.items():
        if isinstance(v, dict):
            yield from _leaf_paths(v, prefix + (k,))
        else:
            yield prefix + (k,)


_OPTIONAL = {("universe", "source"), ("cost", "cost_model_id"), ("cost", "gross_cumulative_return"),
             ("benchmark", "name"), ("benchmark", "naive_benchmark", "name"), ("data_flags", "estimated")}


@pytest.mark.parametrize("path", [p for p in _leaf_paths(passing_inputs()) if p not in _OPTIONAL],
                         ids=lambda p: ".".join(p))
def test_every_required_input_missing_or_non_finite_blocks_the_verdict(path):
    for bad in ("__delete__", None, float("nan"), float("inf"), "0.9"):
        inputs = passing_inputs()
        node = inputs
        for k in path[:-1]:
            node = node[k]
        if bad == "__delete__":
            del node[path[-1]]
        else:
            node[path[-1]] = bad
        r = gates.evaluate(inputs)
        assert r["verdict"] == "FAIL", (path, bad)
        gate_ids = [g for g, sec in gconfig.GATE_INPUTS.items() if sec == path[0]]
        # a wrong string in the one text input (execution) is a fail; everything else is not evaluated
        want = ("fail",) if (path == ("cost", "execution") and bad == "0.9") else ("not_evaluated",)
        assert any(_status(r, g) in want for g in gate_ids), (path, bad)


def test_booleans_are_not_numbers():
    inputs = passing_inputs()
    inputs["metrics"]["directional_accuracy"] = True
    assert _status(gates.evaluate(inputs), "G04_directional_accuracy") == "not_evaluated"


@pytest.mark.parametrize("da,expected", [(0.54, "pass"), (0.5399, "fail"), (0.60, "pass"), (0.51, "fail")])
def test_directional_accuracy_minimum_boundary(da, expected):
    inputs = passing_inputs()
    inputs["metrics"]["directional_accuracy"] = da
    assert _status(gates.evaluate(inputs), "G04_directional_accuracy") == expected


@pytest.mark.parametrize("ic,expected", [(0.05, "pass"), (0.0499, "fail"), (0.031, "fail"), (-0.05, "fail")])
def test_information_coefficient_minimum_boundary(ic, expected):
    inputs = passing_inputs()
    inputs["metrics"]["information_coefficient"] = ic
    assert _status(gates.evaluate(inputs), "G05_information_coefficient") == expected


def _mut(path, value):
    def f(inputs):
        node = inputs
        for k in path[:-1]:
            node = node[k]
        node[path[-1]] = value
    return f


@pytest.mark.parametrize("gate_id,mutate", [
    ("G01_walk_forward_validation", _mut(("walk_forward", "out_of_sample"), False)),
    ("G01_walk_forward_validation", lambda i: i["walk_forward"].__setitem__("folds", i["walk_forward"]["folds"][:2])),
    ("G01_walk_forward_validation", _mut(("walk_forward", "folds", 1, "train_end"), "2020-05-11")),   # trains into test
    ("G01_walk_forward_validation", _mut(("walk_forward", "purge_days"), 5)),                         # gap < horizon
    ("G02_leakage_prevention", _mut(("leakage", "feature_timing_violations"), 1)),
    ("G02_leakage_prevention", _mut(("leakage", "label_timing_violations"), 3)),
    ("G02_leakage_prevention", _mut(("leakage", "placebo_ic"), 0.02)),
    ("G02_leakage_prevention", _mut(("leakage", "placebo_ic"), -0.04)),
    ("G03_survivorship_bias_control", _mut(("universe", "n_delisted"), 0)),
    ("G03_survivorship_bias_control", _mut(("universe", "point_in_time"), False)),
    ("G06_ic_consistency", _mut(("metrics", "ic_hit_rate"), 0.55)),
    ("G07_cost_adjusted_performance", _mut(("cost", "execution"), "signal_close")),
    ("G07_cost_adjusted_performance", _mut(("cost", "execution"), "next_open")),
    ("G07_cost_adjusted_performance", _mut(("cost", "base_cost_bps_per_side"), 5)),
    ("G07_cost_adjusted_performance", _mut(("cost", "net_cumulative_return"), 0.0)),
    ("G07_cost_adjusted_performance", _mut(("cost", "net_sharpe"), -0.2)),
    ("G08_benchmark_comparison", _mut(("benchmark", "benchmark_cumulative_return"), 0.50)),
    ("G08_benchmark_comparison", _mut(("benchmark", "benchmark_sharpe"), 1.2)),
    ("G08_benchmark_comparison", _mut(("benchmark", "strategy_max_drawdown"), -0.40)),
    ("G08_benchmark_comparison", _mut(("benchmark", "naive_benchmark", "edge"), False)),
    ("G09_concentration_limits", _mut(("concentration", "max_symbol_frequency"), 0.41)),
    ("G09_concentration_limits", _mut(("concentration", "max_symbol_return_contribution"), 0.21)),
    ("G09_concentration_limits", _mut(("concentration", "max_sector_return_contribution"), 0.36)),
    ("G10_regime_robustness", _mut(("regimes", "correction_ic"), -0.05)),
    ("G10_regime_robustness", _mut(("regimes", "positive_fraction"), 0.59)),
    ("G11_robustness_reruns", _mut(("robustness", "runs", 4, "information_coefficient"), 0.04)),
    ("G11_robustness_reruns", _mut(("robustness", "runs", 0, "net_sharpe"), 0.0)),
    ("G11_robustness_reruns", lambda i: i["robustness"].__setitem__("runs", i["robustness"]["runs"][:8])),
    ("G11_robustness_reruns", lambda i: i["robustness"].update(n_planned=3, runs=i["robustness"]["runs"][:3])),
])
def test_each_rule_violation_fails_exactly_its_gate(gate_id, mutate):
    inputs = passing_inputs()
    mutate(inputs)
    r = gates.evaluate(inputs)
    assert r["verdict"] == "FAIL" and r["blocking_gates"] == [gate_id]
    g = next(x for x in r["gates"] if x["id"] == gate_id)
    assert g["status"] == "fail" and g["reason"] != "rule holds"


def test_cost_gate_needs_every_sensitivity_scenario():
    inputs = passing_inputs()
    del inputs["cost"]["sensitivity"]["25"]
    r = gates.evaluate(inputs)
    assert _status(r, "G07_cost_adjusted_performance") == "not_evaluated" and "25" in r["gates"][6]["reason"]
    inputs = passing_inputs()                       # float keys from a JSON producer are accepted
    inputs["cost"]["sensitivity"] = {"5.0": inputs["cost"]["sensitivity"]["5"],
                                     "25.0": inputs["cost"]["sensitivity"]["25"],
                                     "50.0": inputs["cost"]["sensitivity"]["50"]}
    assert gates.evaluate(inputs)["verdict"] == "PASS"


def test_leakage_audit_that_checked_nothing_is_not_evaluated():
    inputs = passing_inputs()
    inputs["leakage"]["features_checked"] = 0
    assert _status(gates.evaluate(inputs), "G02_leakage_prevention") == "not_evaluated"


# ── estimated-data flags travel into the report ──────────────────────────────

def test_estimated_flag_is_carried_into_the_report_and_never_buys_a_pass():
    inputs = passing_inputs()
    inputs["data_flags"] = {"estimated": True, "estimated_sections": ["cost"],
                            "estimated_fields": ["terminal_return"]}
    r = gates.evaluate(inputs)
    assert r["verdict"] == "PASS" and r["estimated_data"] is True
    assert r["estimated_sections"] == ["cost"] and r["estimated_fields"] == ["terminal_return"]
    assert {g["id"]: g["estimated"] for g in r["gates"]}["G07_cost_adjusted_performance"] is True
    assert sum(g["estimated"] for g in r["gates"]) == 1
    assert gates.summary(r)["estimated_data"] is True

    inputs["universe"]["n_delisted"] = 0             # a failing gate stays failing with the flag set
    assert gates.evaluate(inputs)["verdict"] == "FAIL"


def test_section_level_estimated_flag_overrides_a_clean_declaration():
    inputs = passing_inputs()
    inputs["universe"]["estimated"] = True           # data_flags still says estimated: False
    r = gates.evaluate(inputs)
    assert r["estimated_data"] is True and r["estimated_sections"] == ["universe"]
    assert next(g for g in r["gates"] if g["id"] == "G03_survivorship_bias_control")["estimated"] is True


def test_unknown_estimated_status_is_reported_as_unknown():
    inputs = passing_inputs()
    del inputs["data_flags"]
    assert gates.evaluate(inputs)["estimated_data"] is None


# ── report verification (a client-supplied verdict is never trusted) ─────────

def test_verify_report_recomputes_from_inputs():
    good = gates.evaluate(passing_inputs())
    assert gates.verify_report(good) == (True, "all 11 gates pass")

    forged = copy.deepcopy(gates.evaluate({**passing_inputs(), "universe": {"point_in_time": True,
                                                                           "n_securities": 10, "n_delisted": 0}}))
    forged["verdict"] = "PASS"
    for g in forged["gates"]:
        g["status"] = "pass"
    ok, why = gates.verify_report(forged)
    assert ok is False and "re-evaluation" in why

    tampered = copy.deepcopy(good)
    tampered["inputs"]["metrics"]["information_coefficient"] = 0.9
    assert gates.verify_report(tampered)[0] is False       # inputs no longer match their hash

    assert gates.verify_report({"verdict": "PASS"})[0] is False
    assert gates.verify_report(None)[0] is False
    assert gates.verify_report(gates.evaluate({}))[0] is False


def test_report_from_another_config_is_not_valid(tmp_path):
    def mutate(raw):
        next(g for g in raw["gates"] if g["id"] == "G06_ic_consistency")["thresholds"]["min_ic_hit_rate"] = 0.5
    other, _, _ = approved_config(tmp_path, mutate=mutate)
    report = gates.evaluate(passing_inputs(), other)
    assert report["verdict"] == "PASS"
    ok, why = gates.verify_report(report)                  # against the repo config
    assert ok is False and "different gate configuration" in why


# ── adapters ─────────────────────────────────────────────────────────────────

def test_train_summary_evidence_is_only_da_and_ic():
    summary = {"results": [
        {"status": "completed", "horizon": 1, "test_metrics": {"directional_accuracy": 0.58,
                                                               "information_coefficient": 0.08}},
        {"status": "completed", "horizon": 7, "test_metrics": {"directional_accuracy": 0.56,
                                                               "information_coefficient": 0.06}},
        {"status": "failed", "horizon": 30},
    ]}
    bundle = adapters.from_train_summary(summary)
    assert bundle["metrics"]["directional_accuracy"] == pytest.approx(0.57)
    assert bundle["metrics"]["information_coefficient"] == pytest.approx(0.07)
    r = gates.evaluate(bundle)
    # DA and IC clear the production minimums, and the model is still not promotable
    assert _status(r, "G04_directional_accuracy") == "pass" and _status(r, "G05_information_coefficient") == "pass"
    assert r["verdict"] == "FAIL" and r["gates_passed"] == 2 and r["gates_not_evaluated"] == 9
    assert adapters.from_train_summary({}) == {} and adapters.from_train_summary({"results": []}) == {}


def test_backtest_gate_payload_feeds_the_cost_gate_and_carries_estimated():
    bundle = adapters.from_backtest_gate_payload(backtest_gate_payload())
    assert bundle["cost"]["execution"] == "next_close" and bundle["cost"]["base_cost_bps_per_side"] == 10.0
    assert set(bundle["cost"]["sensitivity"]) == {"5", "25", "50"}
    inputs = adapters.merge({k: v for k, v in passing_inputs().items() if k not in ("cost", "data_flags")}, bundle)
    r = gates.evaluate(inputs)
    assert r["verdict"] == "PASS" and r["estimated_data"] is False

    est = adapters.from_backtest_gate_payload(backtest_gate_payload(estimated=True))
    r = gates.evaluate(adapters.merge({k: v for k, v in passing_inputs().items() if k != "cost"}, est))
    assert r["estimated_data"] is True and "cost" in r["estimated_sections"]
    assert "confirmed_failure_outcome_unavailable" in r["estimated_fields"]
    assert next(g for g in r["gates"] if g["id"] == "G07_cost_adjusted_performance")["estimated"] is True


def test_backtest_base_case_at_next_open_or_negative_fails_the_cost_gate():
    for kwargs in ({"execution_mode": "next_open"}, {"net_total_return": -0.05}, {"net_sharpe": -0.1},
                   {"base_bps": 5.0}):
        bundle = adapters.from_backtest_gate_payload(backtest_gate_payload(**kwargs))
        inputs = adapters.merge({k: v for k, v in passing_inputs().items() if k != "cost"}, bundle)
        r = gates.evaluate(inputs)
        assert _status(r, "G07_cost_adjusted_performance") in ("fail", "not_evaluated"), kwargs
        assert r["verdict"] == "FAIL"


def test_merge_keeps_estimated_sticky():
    a = {"data_flags": {"estimated": True, "estimated_fields": ["x"]}, "cost": {"estimated": True, "net_sharpe": 1}}
    b = {"data_flags": {"estimated": False, "estimated_fields": ["y"]}, "cost": {"net_sharpe": 2}}
    m = adapters.merge(a, b)
    assert m["data_flags"]["estimated"] is True and m["data_flags"]["estimated_fields"] == ["x", "y"]
    assert m["cost"] == {"estimated": True, "net_sharpe": 2}


def _pipeline_summary():
    bt = {"cumulative_return": 1.2, "sharpe": 1.1, "max_drawdown": -0.2, "cumulative_return_gross": 1.4,
          "spy_cumulative_return": 0.8, "spy_sharpe": 0.9, "spy_max_drawdown": -0.3, "max_symbol_frequency": 0.1,
          "max_symbol_return_contribution": 0.05, "max_sector_return_contribution": 0.2}
    best = {"variant": "v", "mean_ic": 0.06, "ic_hit_rate": 0.6, "placebo_ic": 0.001, "backtest": bt,
            "folds": [{"fold": i, "train_end": f"20{18 + i}-01-31", "test_start": f"20{18 + i}-03-15",
                       "test_end": f"20{18 + i}-06-15", "mean_ic": 0.06} for i in range(4)],
            "regime_ic": {"correction": {"mean_ic": 0.02}, "trending_up": {"mean_ic": 0.05},
                          "high_vol": {"mean_ic": 0.01}}}
    rob = {"n_planned": 9, "runs": [{"mean_ic": 0.06, "sharpe": 1.0} for _ in range(9)]}
    meta = {"walk_forward": {"horizon": 20, "purged": True, "embargo": 5}}
    return best, rob, meta


def test_gate_pipeline_results_under_old_conventions_cannot_pass():
    """The research pipeline fills at the signal bar's own close, charges one
    cost level and has no DA, timing audit, universe proof or naive-benchmark
    test. Its results are reported, and are not promotable."""
    best, rob, meta = _pipeline_summary()
    bundle = adapters.from_gate_pipeline(best, rob, meta, cost_bps_per_side=15.0)
    assert bundle["cost"]["execution"] == "signal_close" and bundle["cost"]["base_cost_bps_per_side"] == 15.0
    r = gates.evaluate(bundle)
    status = {g["id"]: g["status"] for g in r["gates"]}
    assert r["verdict"] == "FAIL"
    assert status["G01_walk_forward_validation"] == "pass" and status["G05_information_coefficient"] == "pass"
    assert status["G06_ic_consistency"] == "pass" and status["G09_concentration_limits"] == "pass"
    assert status["G10_regime_robustness"] == "pass" and status["G11_robustness_reruns"] == "pass"
    for g in ("G02_leakage_prevention", "G03_survivorship_bias_control", "G04_directional_accuracy",
              "G07_cost_adjusted_performance", "G08_benchmark_comparison"):
        assert status[g] == "not_evaluated", g
    assert r["estimated_data"] is None

    # even with the cost scenarios supplied, same-bar execution fails the cost gate outright
    bundle["cost"]["sensitivity"] = passing_inputs()["cost"]["sensitivity"]
    assert _status(gates.evaluate(bundle), "G07_cost_adjusted_performance") == "fail"


def test_gate_pipeline_bundle_passes_once_the_missing_evidence_is_supplied():
    best, rob, meta = _pipeline_summary()
    p = passing_inputs()
    extra = {"leakage": p["leakage"], "universe": p["universe"], "metrics": {"directional_accuracy": 0.56},
             "benchmark": {"naive_benchmark": {"name": "ARIMA(0,1,0)", "edge": True}},
             "data_flags": {"estimated": False}}
    bundle = adapters.merge(adapters.from_gate_pipeline(best, rob, meta, cost_bps_per_side=15.0), extra,
                            adapters.from_backtest_gate_payload(backtest_gate_payload()))
    r = gates.evaluate(bundle)
    assert r["verdict"] == "PASS", r["blocking_gates"]


def test_timing_audit_counts_lookahead():
    rows = [
        {"decision_time": "2024-01-10", "feature_available_at": {"a": "2024-01-10", "b": "2024-01-09"},
         "label_start": "2024-01-11"},
        {"decision_time": "2024-01-11", "feature_available_at": {"a": "2024-01-12", "b": None},   # 2 violations
         "label_start": "2024-01-11"},                                                           # label at t
    ]
    out = adapters.timing_audit(rows)
    assert out == {"rows_checked": 2, "features_checked": 2, "feature_timing_violations": 2,
                   "label_timing_violations": 1}
    clean = adapters.timing_audit(rows[:1])
    assert clean["feature_timing_violations"] == 0 and clean["label_timing_violations"] == 0
    assert adapters.timing_audit([])["features_checked"] == 0


def test_universe_evidence_shape():
    u = adapters.universe_evidence(point_in_time=True, n_securities=500, n_delisted=37, source="fake_master",
                                   estimated=True)
    r = gates.evaluate({**passing_inputs(), **u})
    assert r["verdict"] == "PASS" and r["estimated_sections"] == ["universe"]


def test_universe_from_security_master_history_status_counts():
    base = {k: v for k, v in passing_inputs().items() if k not in ("universe", "data_flags")}
    clean = adapters.universe_from_history_status(
        {"active": 900, "delisted": 40, "acquired_merged": 50, "bankrupt": 10}, point_in_time=True, source="fake")
    assert clean["universe"]["n_securities"] == 1000 and clean["universe"]["n_delisted"] == 100
    r = gates.evaluate(adapters.merge(base, clean, {"data_flags": {"estimated": False}}))
    assert r["verdict"] == "PASS" and r["estimated_data"] is False

    # survivors only: cannot prove delisted names are in the universe
    survivors = adapters.universe_from_history_status({"active": 500}, point_in_time=True, source="fake")
    assert _status(gates.evaluate(adapters.merge(base, survivors)), "G03_survivorship_bias_control") == "fail"

    # unproven histories are not counted as delisted, and flag the result as estimated
    unproven = adapters.universe_from_history_status({"active": 500, "unresolved": 30, "missing_data": 5},
                                                     point_in_time=True, source="fake")
    assert unproven["universe"]["n_delisted"] == 0
    r = gates.evaluate(adapters.merge(base, unproven))
    assert _status(r, "G03_survivorship_bias_control") == "fail" and r["estimated_data"] is True
    assert r["estimated_fields"] == ["history_status:missing_data", "history_status:unresolved"]

    mixed = adapters.universe_from_history_status({"active": 500, "delisted": 3, "unresolved": 2},
                                                  point_in_time=True, source="fake")
    r = gates.evaluate(adapters.merge(base, mixed))
    assert r["verdict"] == "PASS" and r["estimated_data"] is True and r["estimated_sections"] == ["universe"]
    assert next(g for g in r["gates"] if g["id"] == "G03_survivorship_bias_control")["estimated"] is True


# ── research scorecard reads its shared thresholds from the one config ───────

def test_research_scorecard_shares_thresholds_with_the_framework():
    from ml import phase9_ic as p9
    cfg = gconfig.load_config()
    assert p9.GATE_THRESHOLDS["promo_min_ic_hit_rate"] == cfg.threshold("G06_ic_consistency", "min_ic_hit_rate")
    assert p9.GATE_THRESHOLDS["promo_max_symbol_freq"] == cfg.threshold("G09_concentration_limits",
                                                                         "max_symbol_frequency")
    assert p9.GATE_THRESHOLDS["min_correction_ic"] == cfg.threshold("G10_regime_robustness", "min_correction_ic")
    # the research IC bar is looser than the promotion minimum, never the other way round
    assert p9.GATE_THRESHOLDS["promo_min_ic"] < cfg.threshold("G05_information_coefficient",
                                                               "min_information_coefficient")


def test_free_data_experiment_never_claims_a_production_candidate():
    from ml.free_data_experiment import check_gate
    folds = [{"mean_ic": 0.09, "ic_hit_rate": 0.70}]
    backtest = {"cumulative_return": 0.90, "sharpe": 2.0, "max_drawdown": -0.05, "max_symbol_frequency": 0.10,
                "spy_cumulative_return": 0.20, "spy_sharpe": 1.0, "spy_max_drawdown": -0.15}
    regime = {"correction": {"mean_ic": 0.05}, "trending_up": {"mean_ic": 0.05}}
    gate = check_gate("v", folds, backtest, regime)
    assert gate["gates"]["7"] is None and gate["gates"]["8"] is None       # not computed = not evaluated
    assert gate["gates_not_evaluated"] == ["7", "8"] and gate["gate_score"] == 8
    assert gate["production_candidate"] is False and gate["research_candidate"] is True


def test_model_evaluator_uses_framework_minimums_and_never_clears_a_model(tmp_path):
    from ml import model_evaluator as me
    assert not hasattr(me, "DA_FLOOR") and not hasattr(me, "IC_FLOOR")
    p = tmp_path / "train_summary.json"
    p.write_text(json.dumps({"run_id": "r", "results": [
        {"status": "completed", "horizon": 7,
         "test_metrics": {"directional_accuracy": 0.53, "information_coefficient": 0.2, "hypothetical_sharpe": 1.0}},
        {"status": "completed", "horizon": 1,
         "test_metrics": {"directional_accuracy": 0.60, "information_coefficient": 0.2, "hypothetical_sharpe": 1.0}},
    ]}))
    card, passed = me.evaluate(p)
    assert card["thresholds"]["da_floor"] == 0.54 and card["thresholds"]["ic_floor"] == 0.05
    h7 = next(h for h in card["horizons"] if h["horizon"] == 7)
    assert h7["da_ok"] is False                      # 0.53 passed the old 0.50 floor; not the production minimum
    assert passed is False and card["floor_passed"] is False
    assert card["promotion_gate"]["gates_total"] == 11 and card["promotion_gate"]["verdict"] == "FAIL"
    assert me.run(p, tmp_path / "card.json") == 1


# ── command line ─────────────────────────────────────────────────────────────

def test_cli_verify_config(capsys):
    assert cli(["verify-config"]) == 0
    assert "11 gates" in capsys.readouterr().out


def test_cli_verify_config_fails_on_an_unapproved_change(tmp_path, monkeypatch, capsys):
    _, cfg_path, appr_path = approved_config(tmp_path)
    cfg_path.write_text(cfg_path.read_text().replace("min_runs: 9", "min_runs: 2"))
    real_load = gconfig.load_config
    monkeypatch.setattr(gconfig, "load_config", lambda *a, **k: real_load(cfg_path, appr_path))
    assert cli(["verify-config"]) == 1
    assert "UnapprovedThresholdChange" in capsys.readouterr().err


def test_cli_evaluate_writes_report_and_exit_code(tmp_path, capsys):
    good, bad, out = tmp_path / "good.json", tmp_path / "bad.json", tmp_path / "out" / "report.json"
    good.write_text(json.dumps(passing_inputs()))
    bad_inputs = passing_inputs()
    bad_inputs["metrics"]["directional_accuracy"] = 0.50
    bad.write_text(json.dumps(bad_inputs))

    assert cli(["evaluate", "--inputs", str(good), "--out", str(out), "--require-pass"]) == 0
    assert json.loads(out.read_text())["verdict"] == "PASS"
    assert cli(["evaluate", "--inputs", str(bad), "--out", str(out), "--require-pass"]) == 2
    assert json.loads(out.read_text())["blocking_gates"] == ["G04_directional_accuracy"]
    assert cli(["evaluate", "--inputs", str(bad), "--out", str(out)]) == 0      # report only
    # a training summary that does not exist is no evidence: FAIL, not a crash and not a pass
    assert cli(["evaluate", "--train-summary", str(tmp_path / "nope.json"), "--out", str(out),
                "--require-pass"]) == 2
    assert json.loads(out.read_text())["gates_not_evaluated"] == 11
    assert "not evaluated" in capsys.readouterr().out
