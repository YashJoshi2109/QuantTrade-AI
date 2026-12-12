"""Serving follows the registry's production pointer and fails closed.

SQLite, no network, no torch: the checkpoint loader and the feature store are
replaced, the registry and the hash check are real.
"""
from __future__ import annotations

import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from governance_fixtures import MODEL, Session, artifact_bytes, cfg, db, engine, pointer, register  # noqa: F401
from ml.governance import registry, serving


@pytest.fixture
def api(Session, tmp_path, monkeypatch):
    from app.api import predictions

    ckpt = tmp_path / "checkpoints"
    ckpt.mkdir()
    monkeypatch.setattr(predictions, "DEFAULT_CHECKPOINT_DIR", ckpt)
    predictions._prediction_cache.clear()
    predictions._model_cache.clear()
    loaded: list = []

    def fake_inference(symbol, horizon, decision):
        # the real loader runs (hash check included); only torch inference is replaced
        predictions._load_model_for_horizon(horizon, decision)
        return {"symbol": symbol, "horizon": horizon, "predicted_return": 0.01,
                "model_version": decision.version_id, "served_version_id": decision.version_id,
                "governance": decision.public()}

    def fake_load(path, **kw):
        loaded.append(path.name)
        return object(), object(), types.SimpleNamespace(seq_len=5, feature_columns=None), None

    monkeypatch.setattr(predictions, "_run_inference", fake_inference)
    monkeypatch.setattr(predictions, "load_checkpoint", fake_load)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app = FastAPI()
    app.include_router(predictions.router, prefix="/api/v1")
    app.dependency_overrides[predictions._registry_db] = override
    c = TestClient(app)
    c.ckpt, c.loaded, c.predictions = ckpt, loaded, predictions
    return c


def _put_artifact(api, version_id, content=None):
    (api.ckpt / f"{version_id}.pt").write_bytes(artifact_bytes(version_id) if content is None else content)


def _get(api, symbol="AAPL"):
    r = api.get(f"/api/v1/predictions/{symbol}")
    assert r.status_code == 200
    return r.json()


def _assert_not_ready(body, status):
    assert body["status"] == "not_ready" and body["predicted_return"] is None
    assert body["served_version_id"] is None
    assert body["governance"]["status"] == status and body["governance"]["governed"] is False
    # the pre-existing contract is still there
    assert body["methodology_url"] == "/methodology" and body["experimental"] is True and "reason" in body


def test_no_pointer_is_not_ready_even_with_a_checkpoint_on_disk(api):
    """The old behaviour served the newest file. Now a file without a pointer serves nothing."""
    (api.ckpt / "lstm_prod_300_h7_20260508_230517.pt").write_bytes(b"newest file on disk")
    body = _get(api)
    _assert_not_ready(body, serving.NO_POINTER)
    assert api.loaded == []


def test_live_version_is_served_and_reported(api, db, cfg):
    register(db, cfg, "v1")
    registry.promote(db, version_id="v1", actor="test-reviewer", trigger="cli", gate_config=cfg)
    _put_artifact(api, "v1")
    (api.ckpt / "zz_newer_h7_20991231_235959.pt").write_bytes(b"a newer, ungoverned file")
    body = _get(api)
    assert body["served_version_id"] == "v1" and body["model_version"] == "v1"
    assert body["governance"]["status"] == "governed" and body["governance"]["model_name"] == MODEL
    assert body["governance"]["artifact_sha256"] and "artifact_path" not in body["governance"]
    assert api.loaded == ["v1.pt"]                      # the governed file, not the newest one


def test_missing_artifact_fails_closed(api, db, cfg):
    register(db, cfg, "v1")
    registry.promote(db, version_id="v1", actor="test-reviewer", trigger="cli", gate_config=cfg)
    (api.ckpt / "other_h7_20260101_000000.pt").write_bytes(b"x")
    _assert_not_ready(_get(api), serving.ARTIFACT_MISSING)
    assert api.loaded == []


def test_hash_mismatch_fails_closed_and_never_loads_the_file(api, db, cfg):
    register(db, cfg, "v1")
    registry.promote(db, version_id="v1", actor="test-reviewer", trigger="cli", gate_config=cfg)
    _put_artifact(api, "v1", content=b"tampered bytes")
    _assert_not_ready(_get(api), serving.ARTIFACT_HASH_MISMATCH)
    assert api.loaded == []
    # the right bytes make it servable again, with no restart
    _put_artifact(api, "v1")
    assert _get(api)["served_version_id"] == "v1"


def test_artifact_swapped_after_load_is_rechecked(api, db, cfg):
    import os
    register(db, cfg, "v1")
    registry.promote(db, version_id="v1", actor="test-reviewer", trigger="cli", gate_config=cfg)
    _put_artifact(api, "v1")
    assert _get(api, "AAPL")["served_version_id"] == "v1"
    _put_artifact(api, "v1", content=b"swapped on disk")
    os.utime(api.ckpt / "v1.pt", (1, 1))                 # a different mtime, whatever the clock resolution
    _assert_not_ready(_get(api, "MSFT"), serving.ARTIFACT_HASH_MISMATCH)


def test_version_without_a_passing_gate_report_is_not_served(api, db, cfg, engine):
    """A pointer that reaches a non-passing record (only possible by going
    around the registry and the database trigger) still serves nothing."""
    from governance_fixtures import failing_inputs
    register(db, cfg, "v-bad", inputs=failing_inputs())
    register(db, cfg, "v1")
    registry.promote(db, version_id="v1", actor="test-reviewer", trigger="cli", gate_config=cfg)
    _put_artifact(api, "v-bad")
    with engine.begin() as conn:
        conn.execute(text("DROP TRIGGER ml_production_pointer_gate_update"))
        conn.execute(text("UPDATE ml_production_pointer SET version_id = 'v-bad'"))
    _assert_not_ready(_get(api), serving.GATE_REPORT_NOT_PASSING)
    assert api.loaded == []


def test_pointer_not_explained_by_the_audit_log_is_not_served(api, db, cfg, engine):
    register(db, cfg, "v1")
    register(db, cfg, "v2")
    registry.promote(db, version_id="v1", actor="test-reviewer", trigger="cli", gate_config=cfg)
    _put_artifact(api, "v2")
    with engine.begin() as conn:                          # a direct write: passes the PASS trigger, has no audit entry
        conn.execute(text("UPDATE ml_production_pointer SET version_id = 'v2'"))
    _assert_not_ready(_get(api), serving.POINTER_NOT_AUDITED)


def test_registry_unavailable_fails_closed(api):
    api.app.dependency_overrides[api.predictions._registry_db] = lambda: None
    (api.ckpt / "lstm_h7_20260508_230517.pt").write_bytes(b"x")
    _assert_not_ready(_get(api), serving.REGISTRY_UNAVAILABLE)


def test_rollback_changes_what_is_served_at_once_despite_the_prediction_cache(api, db, cfg):
    register(db, cfg, "v1")
    register(db, cfg, "v2")
    for v in ("v1", "v2"):
        _put_artifact(api, v)
        registry.promote(db, version_id=v, actor="test-reviewer", trigger="cli", gate_config=cfg)
    assert _get(api)["served_version_id"] == "v2"
    assert _get(api)["served_version_id"] == "v2"         # second call: from the 1-hour cache
    registry.rollback(db, model_name=MODEL, actor="test-reviewer", trigger="cli", reason="test rollback")
    assert _get(api)["served_version_id"] == "v1"         # the cached v2 answer is not replayed
    assert api.loaded == ["v2.pt", "v1.pt"]


def test_artifact_path_cannot_leave_the_artifact_directory(tmp_path):
    p = serving.local_artifact_path("s3://bucket/../../etc/passwd", tmp_path)
    assert p.parent == tmp_path and p.name == "passwd"
    with pytest.raises(ValueError):
        serving.local_artifact_path("s3://bucket/", tmp_path)


def test_legacy_lstm_service_uses_only_the_governed_checkpoint(db, cfg, Session, tmp_path, monkeypatch):
    """app.services.lstm_prediction_service picked 'registry production model, else newest file'."""
    from app.db import database
    import importlib
    try:
        svc = importlib.import_module("app.services.lstm_prediction_service")
    except Exception:                                     # torch not importable here
        pytest.skip("lstm_prediction_service needs torch")
    monkeypatch.setattr(database, "SessionLocal", Session)
    monkeypatch.setattr(svc, "DEFAULT_CHECKPOINT_DIR", tmp_path, raising=False)
    (tmp_path / "lstm_prod_h7_20260508_230517.pt").write_bytes(b"newest file on disk")
    p = svc.StockPredictor.__new__(svc.StockPredictor)
    p._governance = {}
    assert p._get_checkpoint_path(7) is None and p._governance[7]["status"] == serving.NO_POINTER
    register(db, cfg, "v1")
    registry.promote(db, version_id="v1", actor="test-reviewer", trigger="cli", gate_config=cfg)
    assert p._get_checkpoint_path(7) is None and p._governance[7]["status"] == serving.ARTIFACT_MISSING
    (tmp_path / "v1.pt").write_bytes(artifact_bytes("v1"))
    assert p._get_checkpoint_path(7) == str(tmp_path / "v1.pt")
    (tmp_path / "v1.pt").write_bytes(b"tampered")
    assert p._get_checkpoint_path(7) is None and p._governance[7]["status"] == serving.ARTIFACT_HASH_MISMATCH


# ── retired legacy promotion paths cannot make anything served or "promoted" ──

_PASSING_SUMMARY = {"framework": "ml.governance", "verdict": "PASS", "gates_total": 11, "gates_passed": 11,
                    "gates": {g: "pass" for g in (
                        "G01_walk_forward_validation", "G02_leakage_prevention", "G03_survivorship_bias_control",
                        "G04_directional_accuracy", "G05_information_coefficient", "G06_ic_consistency",
                        "G07_cost_adjusted_performance", "G08_benchmark_comparison", "G09_concentration_limits",
                        "G10_regime_robustness", "G11_robustness_reruns")}}


@pytest.fixture
def legacy_artifacts(tmp_path, monkeypatch, Session):
    """Everything an old LSTM-era path could leave behind that looks like a
    promotion: a READY status snapshot with a passing gate summary, a file
    registry entry marked production and a phase9 research status file."""
    import json
    from app.db import database
    from app.services import model_status as ms
    from ml import model_registry as mr

    status = tmp_path / "ml_promotion_status.json"
    status.write_text(json.dumps({"verdict": "READY", "promotion_gate": _PASSING_SUMMARY}))
    monkeypatch.setattr(ms, "STATUS_PATH", status)
    reg_dir = tmp_path / "file_registry"
    reg_dir.mkdir()
    (reg_dir / "registry.json").write_text(json.dumps({"models": {MODEL: [
        {"name": MODEL, "version": 1, "stage": "production", "checkpoint_path": "lstm_prod_h7.pt"}]}}))
    monkeypatch.setattr(mr, "REGISTRY_DIR", reg_dir)
    monkeypatch.setattr(mr, "REGISTRY_FILE", reg_dir / "registry.json")
    monkeypatch.setattr(mr, "model_registry", mr.ModelRegistry())
    (tmp_path / "research_status.json").write_text(json.dumps({"verdict": "READY", "gates_passed": 10}))
    monkeypatch.setattr(database, "SessionLocal", Session)
    ms.ml_model_status.cache_clear()
    ms._governed_cache.clear()
    yield ms
    ms.ml_model_status.cache_clear()
    ms._governed_cache.clear()


def test_legacy_promotion_artifacts_serve_nothing_without_a_pointer(api, legacy_artifacts):
    ms = legacy_artifacts
    (api.ckpt / "lstm_prod_h7.pt").write_bytes(b"legacy checkpoint")
    _assert_not_ready(_get(api), serving.NO_POINTER)
    assert api.loaded == []
    assert ms.governed_pointer_live() is False
    assert ms.ml_model_promoted() is False                # READY snapshot alone is not a promotion
    assert ms.ml_status_summary()["promoted"] is False


def test_file_registry_production_entry_is_not_reported_as_production(legacy_artifacts):
    from app.api import mlops
    from ml import model_registry as mr
    assert not hasattr(mr.ModelRegistry, "get_production_model")
    assert mlops.list_models()["models"][MODEL]["production_version"] is None


def test_governed_promotion_is_what_makes_model_status_promoted(legacy_artifacts, db, cfg):
    ms = legacy_artifacts
    assert ms.ml_model_promoted() is False
    register(db, cfg, "v1")
    registry.promote(db, version_id="v1", actor="test-reviewer", trigger="cli", gate_config=cfg)
    ms._governed_cache.clear()
    assert ms.governed_pointer_live() is True
    assert ms.ml_model_promoted() is True
