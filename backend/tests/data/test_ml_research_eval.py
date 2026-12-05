"""Zone 07: research evaluation on the canonical point-in-time dataset, end to end.

Every number here comes from the invented ``ml_dataset_fixture`` world (no real
data, invented prices): the results are test outcomes, not findings. The chain
is the real one: ``build_dataset`` over a pinned snapshot -> ``training_frame``
(integrity gate) -> walk-forward -> OOS metrics -> research backtest for the
strategy and both benchmarks -> all 11 gates of ``ml.governance`` under the
repository's gate config (not approved, not edited) -> a candidate version
record in a local SQLite registry -> the reviewer summary.
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import ml_dataset_fixture as fx
from ml.governance import gates
from ml.pit_dataset.adapter import build_dataset
from ml.pit_dataset.integrity import PLACEBO_IC_ABSENT
from ml.pit_dataset.training import DatasetNotAuthorized
from ml.research_eval import portfolio as pf
from ml.research_eval.config import (DEFAULT_CONFIG_PATH, EvaluationConfig, ModelsConfig, NaiveBenchmarkConfig,
                                     ResearchConfig, RobustnessConfig, WalkForwardConfig, load_research_config)
from ml.research_eval.models import model_spec
from ml.research_eval.pipeline import (evaluate_candidate, open_local_registry, register_candidate,
                                       write_evaluation_record)
from ml.research_eval.walk_forward import (LeakageError, WalkForwardInput, leaking_rows, make_folds,
                                           permute_within_dates, walk_forward)

BACKEND = Path(__file__).resolve().parents[2]
NAMES = ("DIVI", "PLAIN", "HALT", "FAIL", "LATE", "QEXC")
START, END = date(2024, 3, 28), date(2024, 6, 19)     # labels of later dates end after the last bar
CONFIG = ResearchConfig(
    walk_forward=WalkForwardConfig(n_folds=3, min_train_signal_dates=15, embargo_sessions=2),
    models=ModelsConfig(candidate="ridge", comparators=("ridge", "lightgbm")),
    evaluation=EvaluationConfig(min_names_per_date=3),
    naive_benchmark=NaiveBenchmarkConfig(n_draws=19),
    robustness=RobustnessConfig(fold_offsets=(0, 2, 4)))

G = {k: f"G{i:02d}_{n}" for i, (k, n) in enumerate([
    ("", ""), ("wf", "walk_forward_validation"), ("leak", "leakage_prevention"),
    ("surv", "survivorship_bias_control"), ("da", "directional_accuracy"), ("ic", "information_coefficient"),
    ("icc", "ic_consistency"), ("cost", "cost_adjusted_performance"), ("bench", "benchmark_comparison"),
    ("conc", "concentration_limits"), ("reg", "regime_robustness"), ("rob", "robustness_reruns")]) if k}


@pytest.fixture(scope="module")
def env():
    session, engine = fx.make_session()
    world = fx.build_world(session)
    md = fx.service(session, world, NAMES)
    ds = build_dataset(md, fx.CAL.sessions(START, END), config=fx.CONFIG, git_commit=fx.GIT_COMMIT, git_dirty=False)
    inp = WalkForwardInput.from_dataset(ds, ds.manifest, md)
    result = evaluate_candidate(ds, md, config=CONFIG)
    yield SimpleNamespace(session=session, world=world, md=md, ds=ds, inp=inp, result=result)
    session.close()
    engine.dispose()


def status(report: dict) -> dict:
    return {g["id"]: g["status"] for g in report["gates"]}


def gate(report: dict, gid: str) -> dict:
    return next(g for g in report["gates"] if g["id"] == gid)


def folds_for(inp, purge, embargo=0, n_folds=3, min_train=15):
    return make_folds(inp.signal_dates, inp.sessions, n_folds=n_folds, min_train_signal_dates=min_train,
                      purge_sessions=purge, embargo_sessions=embargo)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def test_the_yaml_config_and_the_dataclass_defaults_are_identical():
    assert load_research_config(DEFAULT_CONFIG_PATH) == ResearchConfig()
    assert ResearchConfig().config_hash() == load_research_config().config_hash()


def test_the_config_refuses_a_short_purge_and_a_missing_ridge_comparator():
    with pytest.raises(ValueError, match="purge_sessions=5 < horizon"):
        WalkForwardConfig(purge_sessions=5).purge_for(5)
    assert WalkForwardConfig().purge_for(5) == 6 and WalkForwardConfig().purge_for(20) == 21
    with pytest.raises(ValueError, match="ridge comparator is mandatory"):
        ModelsConfig(comparators=("lightgbm",))
    with pytest.raises(ValueError, match="unknown research config keys"):
        ResearchConfig.from_dict({"costs": {}})


# ---------------------------------------------------------------------------
# The end-to-end run and every gate
# ---------------------------------------------------------------------------

def test_end_to_end_every_gate_has_the_expected_status_and_reason(env):
    r = env.result.report
    assert status(r) == {
        G["wf"]: "pass", G["leak"]: "fail", G["surv"]: "pass", G["da"]: "fail", G["ic"]: "fail",
        G["icc"]: "fail", G["cost"]: "fail", G["bench"]: "fail", G["conc"]: "not_evaluated",
        G["reg"]: "not_evaluated", G["rob"]: "fail"}
    assert r["verdict"] == "FAIL" and r["gates_passed"] == 2 and r["config_approved"] is False
    # G02: the dataset's timing audit is clean; the placebo (a retrain on permuted labels) is not ~0
    # on 3-6 names per date, so the gate fails on the placebo alone.
    g02 = gate(r, G["leak"])
    assert (g02["evidence"]["feature_timing_violations"], g02["evidence"]["label_timing_violations"]) == (0, 0)
    assert g02["reason"].startswith("|placebo IC|")
    assert "rule holds" == gate(r, G["surv"])["reason"] and gate(r, G["surv"])["evidence"]["n_delisted"] == 1
    assert gate(r, G["da"])["reason"].startswith("directional accuracy")
    assert gate(r, G["cost"])["evidence"]["execution"] == "next_close"
    assert gate(r, G["cost"])["evidence"]["base_cost_bps_per_side"] == 10.0
    assert set(gate(r, G["cost"])["evidence"]["sensitivity"]) == {"5", "25", "50"}
    assert "no statistically supported edge over the naive benchmark" in gate(r, G["bench"])["reason"]
    assert gate(r, G["conc"])["reason"] == "missing input 'max_sector_return_contribution'"
    assert gate(r, G["reg"])["reason"] == "missing input 'correction_ic'"
    rob = gate(r, G["rob"])["evidence"]
    assert rob["n_planned"] == 9 and rob["n_runs"] == 9


def test_the_bundle_records_folds_seeds_and_the_reasons_for_what_is_not_evaluated(env):
    b = env.result.bundle
    wf = b["walk_forward"]
    assert (wf["horizon_days"], wf["purge_days"], wf["embargo_days"], wf["units"]) == (5, 6, 2, "trading_sessions")
    assert len(wf["folds"]) == 3 and all(f["train_end"] < f["test_start"] for f in wf["folds"])
    assert [p["permutation_seed"] for p in b["leakage"]["placebo_runs"]] == [101, 102, 103]
    assert b["leakage"]["placebo_ic"] == max((p["information_coefficient"] for p in b["leakage"]["placebo_runs"]),
                                             key=abs)
    notes = b["data_flags"]["notes"]
    assert PLACEBO_IC_ABSENT not in notes                          # it was measured
    assert pf.SECTOR_NOT_EVALUATED in notes
    assert any("correction regime" in n for n in notes)
    assert b["concentration"]["sector"]["status"] == "not_evaluated"
    assert b["concentration"]["attribution_residual"] == pytest.approx(0.0, abs=1e-9)
    assert set(b["metrics"]["comparators"]) == {"ridge", "lightgbm"}
    assert b["metrics"]["model"]["implementation"] == "ml.phase9_ic._fit_predict_ridge"
    assert [p["seed"] for p in b["robustness"]["plan"]] == list(range(1000, 1009))
    assert [p["fold_offset_signal_dates"] for p in b["robustness"]["plan"]] == [0, 2, 4] * 3
    rec = env.result.record
    assert rec["dataset"]["manifest_hash"] == env.ds.manifest.manifest_hash
    assert rec["research_config_hash"] == CONFIG.config_hash()
    assert rec["walk_forward"]["seed"] == 42 and rec["gate_config"]["approved"] is False
    assert rec["dataset"]["level"] == "training"


def test_out_of_sample_metrics_follow_the_gate_definitions(env):
    from ml import phase9_ic as p9
    from ml.evaluate import compute_metrics

    p = env.result.predictions
    m = env.result.bundle["metrics"]
    ic = p9.daily_spearman(p.rename(columns={"signal_date": "date"}), "pred", "label", min_names=3)
    assert m["information_coefficient"] == pytest.approx(float(ic.mean()))
    assert m["ic_hit_rate"] == pytest.approx(float((ic > 0).mean())) and m["n_ic_dates"] == len(ic)
    assert m["icir"] == pytest.approx(float(ic.mean() / ic.std(ddof=1)))
    assert m["directional_accuracy"] == pytest.approx(compute_metrics(p["pred"].to_numpy(),
                                                                      p["label"].to_numpy()).directional_accuracy)
    assert [f["fold"] for f in m["per_fold"]] == [0, 1, 2]
    # every OOS label is the dataset's canonical label of that row
    t = env.ds.table.set_index(["security_id", "signal_date"])[env.ds.label_column]
    assert np.allclose(p["label"].to_numpy(), [t[(s, d)] for s, d in zip(p["security_id"], p["signal_date"])])


# ---------------------------------------------------------------------------
# Walk-forward: purge, embargo, no test row in training
# ---------------------------------------------------------------------------

def test_without_the_purge_training_labels_reach_the_test_period_and_the_trainer_refuses(env):
    leaky = folds_for(env.inp, purge=0)
    assert sum(leaking_rows(env.inp, f) for f in leaky) > 0        # the case that would leak
    with pytest.raises(LeakageError, match="label window reaching"):
        walk_forward(env.inp, leaky, model_spec("ridge"), seed=0)
    safe = folds_for(env.inp, purge=WalkForwardConfig().purge_for(env.inp.horizon))
    assert [leaking_rows(env.inp, f) for f in safe] == [0, 0, 0]
    exit_of = dict(zip(env.inp.exit_session.index, env.inp.exit_session))
    for f in safe:
        assert max(exit_of[k] for k in exit_of if k[1] in f.train_dates) < f.test_start


def test_the_embargo_drops_signal_dates_right_after_an_earlier_test_block(env):
    f = folds_for(env.inp, purge=6, embargo=3)
    pos = {d: i for i, d in enumerate(env.inp.sessions)}
    after_block0 = [d for d in env.inp.signal_dates if 0 < pos[d] - pos[f[0].test_end] <= 3]
    assert after_block0 and not set(after_block0) & set(f[2].train_dates)


def test_test_period_labels_cannot_influence_a_fold_s_predictions(env):
    folds = folds_for(env.inp, purge=6, embargo=2)
    base = walk_forward(env.inp, folds, model_spec("ridge"), seed=0).predictions
    T = folds[0].test_start
    y = env.inp.y.copy()
    touched = [(e >= T) or (k[1] >= T) for k, e in zip(env.inp.exit_session.index, env.inp.exit_session)]
    y[touched] = np.random.default_rng(5).normal(0, 1, sum(touched))
    moved = walk_forward(env.inp.with_labels(y), folds, model_spec("ridge"), seed=0).predictions
    f0 = base["fold"] == 0
    assert np.array_equal(base.loc[f0, "pred"].to_numpy(), moved.loc[f0, "pred"].to_numpy())
    assert not np.allclose(base.loc[~f0, "pred"].to_numpy(), moved.loc[~f0, "pred"].to_numpy())


def test_the_placebo_permutation_keeps_every_signal_date_intact(env):
    y = env.inp.y
    z = permute_within_dates(y, 101)
    assert z.index.equals(y.index)
    for d in set(y.index.get_level_values("signal_date")):
        a = y[y.index.get_level_values("signal_date") == d].sort_values().to_numpy()
        b = z[z.index.get_level_values("signal_date") == d].sort_values().to_numpy()
        assert np.array_equal(a, b)
    assert (z.to_numpy() != y.to_numpy()).any()
    assert permute_within_dates(y, 101).equals(z)              # seeded


def test_only_an_authorized_dataset_is_trained_on(env):
    table = env.ds.table.copy()
    table.loc[0, env.ds.label_column] = table.loc[0, env.ds.label_column] + 0.5
    with pytest.raises(DatasetNotAuthorized):
        evaluate_candidate(replace(env.ds, table=table), env.md, config=CONFIG)


# ---------------------------------------------------------------------------
# Portfolio: one engine and one cost model; fabricated or missing inputs
# ---------------------------------------------------------------------------

def test_strategy_and_benchmark_share_the_engine_config_and_costs(env):
    port = env.result.record["portfolio"]
    s, b = port["strategy"], port["equal_weight_benchmark"]
    assert s["config_hash"] == b["config_hash"] == env.ds.execution.config_hash()
    assert s["config"] == b["config"] and s["timing_convention"] == b["timing_convention"]
    assert [c["cost_bps_per_side"] for c in s["cells"]] == [c["cost_bps_per_side"] for c in b["cells"]]
    bench = env.result.bundle["benchmark"]
    assert bench["cost_model_id"].endswith(env.ds.execution.config_hash())
    assert bench["naive_benchmark"]["n_draws"] == 19 and bench["naive_benchmark"]["min_attainable_p_value"] == 0.05
    payload = {"schema": "research_backtest.gate_payload/1", "config_hash": "x", "base": {}}
    with pytest.raises(ValueError, match="same backtest engine config"):
        pf.benchmark_section(payload, {**payload, "config_hash": "y"}, {"edge": True})


def test_portfolio_rule_is_long_only_top_quantile_equal_weight(env):
    signals = env.result.record["portfolio"]["strategy_signals"]
    p = env.result.predictions
    for t, w in signals.items():
        n = int((p["signal_date"].astype(str) == t).sum())
        k = pf.top_k(n, 0.2, 1)
        assert len(w) == k and all(abs(x - 1.0 / k) < 1e-12 for x in w.values())
        top = p[p["signal_date"].astype(str) == t].sort_values(["pred", "security_id"], ascending=[False, True])
        assert set(w) == set(top["security_id"].head(k))


@pytest.mark.parametrize("edit, gid", [
    (lambda b: b["concentration"].pop("max_symbol_frequency"), "conc"),
    (lambda b: b["metrics"].__setitem__("directional_accuracy", "0.99"), "da"),
    (lambda b: b["metrics"].__setitem__("information_coefficient", float("nan")), "ic"),
    (lambda b: b["benchmark"].pop("naive_benchmark"), "bench"),
    (lambda b: b["benchmark"].pop("benchmark_sharpe"), "bench"),
    (lambda b: b["robustness"].pop("runs"), "rob"),
    (lambda b: b["leakage"].pop("placebo_ic"), "leak"),
    (lambda b: b["walk_forward"].__setitem__("folds", []), "wf"),
    (lambda b: b["regimes"].__setitem__("correction_ic", None), "reg"),
])
def test_a_fabricated_or_missing_input_is_not_evaluated_never_a_pass(env, edit, gid):
    bundle = json.loads(json.dumps(env.result.bundle))
    edit(bundle)
    g = gate(gates.evaluate(bundle), G[gid])
    assert g["status"] == "not_evaluated", g


def test_labels_on_unconfirmed_actions_mark_the_whole_report_as_estimated(env):
    from ml.research_eval.pipeline import dataset_flags

    assert "estimated" not in dataset_flags({"n_on_unconfirmed_actions": 0, "n_labels": 10}, [])
    flags = dataset_flags({"n_on_unconfirmed_actions": 2, "n_labels": 10, "max_error_bound": 0.0003}, ["n"])
    bundle = json.loads(json.dumps(env.result.bundle))
    bundle["data_flags"] = {**bundle["data_flags"], **flags}
    r = gates.evaluate(bundle)
    assert r["estimated_data"] is True and r["estimated_fields"] == [
        "dataset:labels_on_unconfirmed_actions=2/10(max_error_bound=0.0003)"]
    assert status(r) == status(env.result.report)               # a flag never turns into a pass
    assert env.result.report["estimated_data"] is False          # the fixture dataset has none


def test_a_zero_total_pnl_leaves_the_contribution_share_out(env):
    class Flat:
        config = env.ds.execution

        def simulate_base(self, signals, cost_bps=None):
            return SimpleNamespace(fills=[], terminal_events=[], held_at_last_mark_value_end={}, nav=[1.0, 1.0])
    sec = pf.concentration({date(2024, 5, 1): {"a": 1.0}}, Flat())
    assert "max_symbol_return_contribution" not in sec and sec["max_symbol_frequency"] == 1.0


# ---------------------------------------------------------------------------
# Regimes from the point-in-time view only
# ---------------------------------------------------------------------------

def test_regimes_read_nothing_after_their_date(env):
    from ml.research_eval.regimes import regime_on

    calls = []
    real = env.md.predictive

    class Spy:
        def __getattr__(self, name):
            return getattr(env.md, name)

        def predictive(self, sid, cutoff):
            calls.append(cutoff)
            return real(sid, cutoff)
    t = date(2024, 5, 15)
    label = regime_on(Spy(), env.ds.universe[t].member_ids, t)
    assert calls and set(calls) == {t} and label in ("range_bound", "trending_up", "trending_down", "high_vol",
                                                     "correction", "unknown")
    assert env.result.record["regimes_by_date"]["2024-05-15"] == label


# ---------------------------------------------------------------------------
# Registration, lineage and the reviewer summary (local SQLite only)
# ---------------------------------------------------------------------------

def test_the_candidate_is_registered_with_lineage_and_summarised_for_a_reviewer(env, tmp_path):
    from ml.governance import lineage, proposals
    from ml.research_eval.review import candidate_summary, open_promotion_proposal, render_markdown

    path, sha = write_evaluation_record(env.result, tmp_path / "out")
    assert json.loads(path.read_text())["gate_report"]["verdict"] == "FAIL"
    with pytest.raises(ValueError, match="only a local SQLite registry"):
        open_local_registry("postgresql://somewhere/db")
    db, eng = open_local_registry(tmp_path / "registry.sqlite")
    try:
        rec = register_candidate(db, env.result, model_name="pit_research_candidate", version_id="cand-1",
                                 artifact_path=path, artifact_sha256=sha, actor="test-reviewer")
        assert rec.gate_verdict == "FAIL"
        L = lineage.lineage(db, version_id="cand-1")
        assert L["record_intact"] is True and L["is_live"] is False
        assert L["dataset_manifest"]["sha256"] == env.ds.manifest.manifest_hash
        assert L["gate_report"]["gates"] == status(env.result.report)
        assert L["config"]["value"]["research_config_hash"] == CONFIG.config_hash()

        s = candidate_summary(db, "cand-1")
        assert s["verdict"] == "FAIL" and len(s["gates"]) == 11
        assert s["key_metrics"]["robustness_runs"] == "9/9"
        assert len(s["promotion"]["unmet"]) == 3              # config not approved, FAIL, no approved proposal
        assert "approves nothing" in render_markdown(s)

        d = open_promotion_proposal(db, "cand-1", actor_id="research-eval", reason="test")
        assert d["status"] == "evidence_attached" and d["opened_by_kind"] == "automated"
        with pytest.raises(proposals.HumanRequired):
            proposals.approve(db, d["proposal_id"], actor=proposals.automated("research-eval"), reason="no")
        assert proposals.status(db, d["proposal_id"]) == "evidence_attached"
    finally:
        db.close()
        eng.dispose()


def test_the_review_cli_reads_the_local_registry(env, tmp_path):
    from ml.research_eval.__main__ import main

    path, sha = write_evaluation_record(env.result, tmp_path)
    db, eng = open_local_registry(tmp_path / "r.sqlite")
    register_candidate(db, env.result, model_name="pit_research_candidate", version_id="cand-2",
                       artifact_path=path, artifact_sha256=sha, actor="test-reviewer")
    db.close()
    eng.dispose()
    assert main(["review", "--registry-db", str(tmp_path / "r.sqlite"), "--version-id", "cand-2"]) == 0
    assert main(["review", "--registry-db", "postgresql://x/y", "--version-id", "cand-2"]) == 1


# ---------------------------------------------------------------------------
# The weekly entry point: canonical when a dataset is given, otherwise legacy and never READY
# ---------------------------------------------------------------------------

def test_the_weekly_entry_point_chooses_canonical_only_with_a_research_dataset(monkeypatch):
    from ml import ci_gate

    monkeypatch.delenv("ML_RESEARCH_DB_URL", raising=False)
    monkeypatch.delenv("ML_RESEARCH_MANIFEST_HASH", raising=False)
    assert ci_gate.research_dataset_source(None, None) is None
    assert ci_gate.research_dataset_source("sqlite:///x", None) is None
    monkeypatch.setenv("ML_RESEARCH_DB_URL", "sqlite:///x")
    monkeypatch.setenv("ML_RESEARCH_MANIFEST_HASH", "a" * 64)
    assert ci_gate.research_dataset_source(None, None) == ("sqlite:///x", "a" * 64)


def test_the_legacy_path_cannot_produce_ready(tmp_path):
    from ml import ci_gate
    from ml import gate_pipeline as gp

    rec = {"verdict": "READY", "robust": True, "data_foundation": "legacy_not_point_in_time",
           "promotion_gate": {"gates_total": 11, "gates": {str(i): "pass" for i in range(11)}, "verdict": "PASS"}}
    res = {"summaries": [], "record": rec, "robustness": {"all_pass": True}}
    assert any("legacy" in e for e in ci_gate.check(res, None, tmp_path))
    best = {"variant": "v", "description": "d", "mean_ic": 0.2, "ic_hit_rate": 0.9, "ic_tstat_nonoverlap": 9.0,
            "gate": {"n_passed": 10, "checks": {}}, "scorecard": [], "backtest": {}, "placebo_ic": 0.0}
    meta = {"generated_at": "2026-12-04T00:00:00", "n_variants_tested": 1}
    import importlib.util
    spec = importlib.util.spec_from_file_location("_gov_fakes", BACKEND / "tests" / "ml" / "governance_fakes.py")
    fakes = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fakes)
    passing = gates.evaluate(fakes.passing_inputs())
    out = gp.registry_record(best, {"all_pass": True}, None, [best], meta, passing)
    assert passing["verdict"] == "PASS" and out["verdict"] == "NOT_READY"
    assert ci_gate.check_canonical({"gates_total": 11, "gates": [{"status": "fail"}] * 11, "verdict": "PASS"})


# ---------------------------------------------------------------------------
# Import boundaries
# ---------------------------------------------------------------------------

def _imports(path: Path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module


def test_the_web_app_never_imports_the_research_evaluation():
    offenders = [f"{p.relative_to(BACKEND)}: {n}" for p in (BACKEND / "app").rglob("*.py") for n in _imports(p)
                 if n == "ml.research_eval" or n.startswith("ml.research_eval.")]
    offenders += [str(p.relative_to(BACKEND)) for p in (BACKEND / "app").rglob("*.py")
                  if "research_eval" in p.read_text(encoding="utf-8")]
    assert offenders == []


def test_the_research_evaluation_starts_no_web_app_scheduler_or_network_client():
    code = ("import sys\nimport ml.research_eval.pipeline, ml.research_eval.review, ml.research_eval.__main__\n"
            "print('\\n'.join(sorted(sys.modules)))")
    out = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    loaded = set(out.stdout.split())
    for heavy in ("app.main", "fastapi", "apscheduler", "redis", "httpx", "yfinance", "boto3",
                  "app.services.alpaca_client", "ml.train", "torch"):
        assert heavy not in loaded, heavy
    for path in (BACKEND / "ml" / "research_eval").glob("*.py"):
        bad = [n for n in _imports(path) if n.split(".")[0] in ("requests", "httpx", "yfinance", "apscheduler", "boto3")
               or n.startswith("app.api") or n.startswith("app.services")]
        assert bad == [], path.name
