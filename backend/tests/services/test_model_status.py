"""Honesty labels: ML promotion status + forecast annotations."""
from __future__ import annotations

import json

import pytest

from app.services import model_status as ms


@pytest.fixture(autouse=True)
def _clear_cache():
    ms.ml_model_status.cache_clear()
    ms._governed_cache.clear()
    yield
    ms.ml_model_status.cache_clear()
    ms._governed_cache.clear()


@pytest.fixture(autouse=True)
def governed(request, monkeypatch):
    """Most tests here check the snapshot rules, so the governance side answers
    "a governed version is live" unless a test asks for the real lookup
    (``@pytest.mark.real_governance``). The governance rule has its own tests below."""
    if request.node.get_closest_marker("real_governance"):
        return None
    monkeypatch.setattr(ms, "governed_pointer_live", lambda model_names=None: True)
    return None


_GATE_IDS = [
    "G01_walk_forward_validation", "G02_leakage_prevention", "G03_survivorship_bias_control",
    "G04_directional_accuracy", "G05_information_coefficient", "G06_ic_consistency",
    "G07_cost_adjusted_performance", "G08_benchmark_comparison", "G09_concentration_limits",
    "G10_regime_robustness", "G11_robustness_reruns",
]
# Summary of a passing report from the 11-gate framework (ml.governance.gates.summary).
_PASSING_GATE = {"framework": "ml.governance", "verdict": "PASS", "gates_total": 11, "gates_passed": 11,
                 "gates": {g: "pass" for g in _GATE_IDS}}


def _write(tmp_path, monkeypatch, payload):
    p = tmp_path / "status.json"
    p.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    monkeypatch.setattr(ms, "STATUS_PATH", p)


def test_committed_status_is_not_ready():
    # The served LSTM has not passed the gate; the shipped snapshot must say so.
    s = ms.ml_model_status()
    assert s["verdict"] == "NOT_READY"
    assert ms.ml_model_promoted() is False
    assert "experimental" in ms.ml_status_summary()["note"].lower()


def test_missing_or_corrupt_status_defaults_to_not_ready(tmp_path, monkeypatch):
    monkeypatch.setattr(ms, "STATUS_PATH", tmp_path / "nope.json")
    assert ms.ml_model_promoted() is False
    ms.ml_model_status.cache_clear()
    _write(tmp_path, monkeypatch, "{not json")
    assert ms.ml_model_promoted() is False
    ms.ml_model_status.cache_clear()
    _write(tmp_path, monkeypatch, {"verdict": "YES!"})
    assert ms.ml_model_promoted() is False


def test_gate_ids_match_the_framework():
    from ml.governance.config import GATE_INPUTS
    assert list(GATE_INPUTS) == _GATE_IDS and ms.N_PROMOTION_GATES == len(_GATE_IDS)


def test_ready_requires_a_passing_11_gate_report(tmp_path, monkeypatch):
    # The old rule (verdict READY + 8 of 10) is not enough any more.
    _write(tmp_path, monkeypatch, {"verdict": "READY", "gates_passed": 8, "gates_required": 8})
    assert ms.ml_model_promoted() is False
    ms.ml_model_status.cache_clear()
    _write(tmp_path, monkeypatch, {"verdict": "READY", "gates_passed": 11, "gates_required": 11})
    assert ms.ml_model_promoted() is False            # says 11/11 but carries no report
    ms.ml_model_status.cache_clear()
    _write(tmp_path, monkeypatch, {"verdict": "READY", "promotion_gate": _PASSING_GATE})
    assert ms.ml_model_promoted() is True
    ms.ml_model_status.cache_clear()
    _write(tmp_path, monkeypatch, {"verdict": "NOT_READY", "promotion_gate": _PASSING_GATE})
    assert ms.ml_model_promoted() is False


@pytest.mark.parametrize("status", ["fail", "not_evaluated"])
def test_one_gate_short_is_not_promoted(tmp_path, monkeypatch, status):
    gates = {**_PASSING_GATE["gates"], "G03_survivorship_bias_control": status}
    _write(tmp_path, monkeypatch, {"verdict": "READY", "promotion_gate": {**_PASSING_GATE, "gates": gates}})
    assert ms.ml_model_promoted() is False
    ms.ml_model_status.cache_clear()
    ten = {k: v for k, v in _PASSING_GATE["gates"].items() if k != "G11_robustness_reruns"}
    _write(tmp_path, monkeypatch, {"verdict": "READY", "promotion_gate": {**_PASSING_GATE, "gates": ten}})
    assert ms.ml_model_promoted() is False
    ms.ml_model_status.cache_clear()
    _write(tmp_path, monkeypatch, {"verdict": "READY",
                                   "promotion_gate": {**_PASSING_GATE, "framework": "something-else"}})
    assert ms.ml_model_promoted() is False


def test_summary_note_mentions_gate_count(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, {"verdict": "NOT_READY", "gates_passed": 6})
    note = ms.ml_status_summary()["note"]
    assert "6 of 11" in note and "not used" in note


@pytest.mark.parametrize("cov,status", [
    ({"80": 0.81, "95": 0.94}, "calibrated"),
    ({"80": 0.60, "95": 0.85}, "under_covered"),
    ({"80": 0.97, "95": 1.00}, "over_covered"),
])
def test_band_calibration(cov, status):
    assert ms.band_calibration(cov, 40)["status"] == status


def test_band_calibration_needs_enough_origins():
    assert ms.band_calibration({"80": 0.8, "95": 0.95}, 5)["status"] == "insufficient_data"
    assert ms.band_calibration(None, 40)["status"] == "insufficient_data"


def test_annotate_forecast_labels_every_horizon():
    out = {
        "horizons": [{"h": 1}, {"h": 20}],
        "beats_naive": {"1": False, "20": True},
        "backtest": {"origins": 40, "band_coverage": {
            "1": {"50": 0.5, "80": 0.79, "95": 0.95}, "20": {"50": 0.3, "80": 0.55, "95": 0.8}}},
    }
    ms.annotate_forecast(out)
    assert out["status"] == "experimental" and out["investment_advice"] is False
    assert "Not investment advice" in out["label"]
    assert out["ml_model"]["used_in_forecast"] is False
    h1, h20 = out["horizons"]
    assert h1["reliability"] == "no_edge" and h1["calibration"]["status"] == "calibrated"
    assert h20["reliability"] == "edge_in_backtest"
    assert h20["calibration"]["status"] == "under_covered"


def test_forecast_endpoint_returns_honesty_fields(monkeypatch):
    import numpy as np
    import pandas as pd
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import forecast as api

    rng = np.random.default_rng(3)
    idx = pd.bdate_range("2023-01-02", periods=420)
    closes = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, 0.01, len(idx)))), index=idx)
    monkeypatch.setattr(api, "_load_closes", lambda t: closes)
    monkeypatch.setattr(api, "_load_exog", lambda t: None)  # no network in tests
    monkeypatch.setattr(api, "_load_earnings", lambda t: None)
    store: dict = {}

    async def fake_get(key):
        return store.get(key)

    async def fake_set(key, value, ttl=60):
        store[key] = value

    monkeypatch.setattr(api.cache_service, "get", fake_get)
    monkeypatch.setattr(api.cache_service, "set", fake_set)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    body = TestClient(app).get("/api/v1/forecast/TEST").json()
    assert body["status"] == "experimental"
    assert body["ml_model"]["used_in_forecast"] is False
    assert all(h["reliability"] in ("edge_in_backtest", "no_edge") for h in body["horizons"])
    assert all("status" in h["calibration"] for h in body["horizons"])
    assert int(api._CACHE_VERSION[1:]) >= 2  # v1 cached payloads lack the labels


def test_committed_benchmark_test_says_lstm_has_no_edge():
    s = ms.ml_status_summary()
    assert s["benchmark"] == "ARIMA(0,1,0)" and s["beats_benchmark"] is False
    assert "no predictive edge over a random walk at 1 day" in s["note"]
    assert "no predictive edge" in s["benchmark_finding"]


def test_benchmark_loss_blocks_promotion_even_with_gates(tmp_path, monkeypatch):
    ok = {"verdict": "READY", "promotion_gate": _PASSING_GATE}
    _write(tmp_path, monkeypatch, {**ok, "benchmark_test": {"edge_any": False, "finding": "no edge"}})
    assert ms.ml_model_promoted() is False
    ms.ml_model_status.cache_clear()
    _write(tmp_path, monkeypatch, {**ok, "benchmark_test": {"edge_any": True}})
    assert ms.ml_model_promoted() is True
    ms.ml_model_status.cache_clear()
    _write(tmp_path, monkeypatch, ok)  # never benchmark-tested: gates decide
    assert ms.ml_model_promoted() is True and ms.benchmark_edge() is None


# ── serving decision: only a gate-robust, deployed model is a signal ─────────

_RC = {"verdict": "READY", "robust": True, "deployed": True, "gates_passed": 9, "gates_total": 10,
       "gates_required": 8, "robustness": {"min_gates": 8}, "model_family": "ranker", "variant": "v2",
       "promotion_gate": _PASSING_GATE}


def test_committed_snapshot_serves_the_statistical_baseline():
    d = ms.ml_status_summary()["serving"]
    assert d["signal_model"] is None
    assert "statistical" in d["baseline"]
    assert "no ML signal is shown" in d["reason"]
    assert ms.ranker_servable() is False


@pytest.mark.parametrize("patch", [
    {"deployed": False},                       # passing research, no inference path
    {"robust": False},                         # passed once, not on every re-run
    {"robustness": {"min_gates": 7}},          # weakest re-run below 8/10
    {"verdict": "NOT_READY"},
    {"gates_passed": 7},
    {"promotion_gate": None},                  # research scorecard only, no 11-gate report
    {"promotion_gate": {**_PASSING_GATE, "verdict": "FAIL"}},
])
def test_ranker_not_servable_unless_robust_and_deployed(tmp_path, monkeypatch, patch):
    _write(tmp_path, monkeypatch, {"verdict": "NOT_READY", "research_candidate": {**_RC, **patch}})
    assert ms.ranker_servable() is False
    assert ms.serving_decision()["signal_model"] is None


def test_ranker_servable_when_everything_holds(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, {"verdict": "NOT_READY",
                                   "research_candidate": {**_RC, "registry_model_name": "ranker_h20"}})
    assert ms.ranker_servable() is True
    assert ms.serving_decision()["signal_model"] == "ranker (v2)"


def test_ranker_without_a_registry_model_name_is_not_servable(tmp_path, monkeypatch):
    """A research record cannot make the ranker a signal on its own: it must name
    the governance registry model that holds the production pointer."""
    _write(tmp_path, monkeypatch, {"verdict": "NOT_READY", "research_candidate": _RC})
    assert ms.ranker_servable() is False
    assert ms.serving_decision()["signal_model"] is None


# ── governance is the only source of "promoted" ──────────────────────────────

class _Decision:
    def __init__(self, servable):
        self.servable = servable


def _fake_resolve(monkeypatch, live_names, calls=None):
    from ml.governance import serving

    def resolve(name, **kw):
        if calls is not None:
            calls.append(name)
        return _Decision(name in live_names)
    monkeypatch.setattr(serving, "resolve_with_own_session", resolve)


@pytest.mark.real_governance
def test_passing_snapshot_without_a_governed_pointer_is_not_promoted(tmp_path, monkeypatch):
    """A status file that says READY with a passing 11-gate summary is not a
    promotion: without a production pointer in ml.governance nothing is promoted."""
    _fake_resolve(monkeypatch, live_names=set())
    _write(tmp_path, monkeypatch, {"verdict": "READY", "promotion_gate": _PASSING_GATE})
    assert ms.ml_model_promoted() is False
    assert ms.ml_status_summary()["promoted"] is False
    assert ms.serving_decision()["signal_model"] is None


@pytest.mark.real_governance
def test_governed_pointer_plus_passing_snapshot_is_promoted(tmp_path, monkeypatch):
    _fake_resolve(monkeypatch, live_names={"lstm_h7"})
    _write(tmp_path, monkeypatch, {"verdict": "READY", "promotion_gate": _PASSING_GATE})
    assert ms.ml_model_promoted() is True


@pytest.mark.real_governance
def test_governed_pointer_alone_does_not_override_a_not_ready_snapshot(tmp_path, monkeypatch):
    _fake_resolve(monkeypatch, live_names={"lstm_h7"})
    _write(tmp_path, monkeypatch, {"verdict": "NOT_READY"})
    assert ms.ml_model_promoted() is False


@pytest.mark.real_governance
def test_governed_lookup_fails_closed_and_is_cached(monkeypatch):
    from ml.governance import serving

    def boom(name, **kw):
        raise RuntimeError("registry down")
    monkeypatch.setattr(serving, "resolve_with_own_session", boom)
    assert ms.governed_pointer_live() is False
    calls = []
    _fake_resolve(monkeypatch, live_names={"lstm_h1"}, calls=calls)
    assert ms.governed_pointer_live() is False          # cached negative answer
    ms._governed_cache.clear()
    assert ms.governed_pointer_live() is True and calls[0] == "lstm_h1"


@pytest.mark.real_governance
def test_no_registry_session_means_not_promoted(tmp_path, monkeypatch):
    """The real lookup with no database session: registry_unavailable, so not promoted."""
    from app.db import database
    monkeypatch.setattr(database, "SessionLocal", None)
    _write(tmp_path, monkeypatch, {"verdict": "READY", "promotion_gate": _PASSING_GATE})
    assert ms.governed_pointer_live() is False
    assert ms.ml_model_promoted() is False


def test_serving_reason_quotes_primary_and_weakest_rerun(tmp_path, monkeypatch):
    rc = {**_RC, "verdict": "NOT_READY", "robust": False, "deployed": False, "gates_passed": 8,
          "robustness": {"min_gates": 6}}
    _write(tmp_path, monkeypatch, {"verdict": "NOT_READY", "research_candidate": rc})
    r = ms.serving_decision()["reason"]
    assert "8/10 on its primary run" in r and "6/10 on its weakest re-run" in r


def test_serving_reason_names_failed_ic_when_reruns_skipped(tmp_path, monkeypatch):
    rc = {**_RC, "verdict": "NOT_READY", "robust": False, "deployed": False, "gates_passed": 8,
          "robustness": {"min_gates": 8, "skipped_reason": "primary run fails Mean WF IC > 0.03"}}
    _write(tmp_path, monkeypatch, {"verdict": "NOT_READY", "research_candidate": rc})
    d = ms.serving_decision()
    assert d["signal_model"] is None
    assert "Mean WF IC > 0.03 check fails" in d["reason"] and "weakest re-run" not in d["reason"]
