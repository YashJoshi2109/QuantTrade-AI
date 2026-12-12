"""/api/v1/predictions/{symbol}: no governed model -> fast 200 not_ready
(no torch import), never the old slow 404 and never "the newest checkpoint on
disk". The governed path itself is covered in tests/ml/test_governed_serving.py."""
import sys
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient


def _client(monkeypatch, tmp_path):
    from app.api import predictions
    from app.db import database
    monkeypatch.setattr(predictions, "DEFAULT_CHECKPOINT_DIR", tmp_path)
    monkeypatch.setattr(database, "SessionLocal", None)      # no database configured
    predictions._prediction_cache.clear()
    app = FastAPI()
    app.include_router(predictions.router, prefix="/api/v1")
    return TestClient(app), predictions


def test_no_checkpoint_returns_fast_not_ready(monkeypatch, tmp_path):
    c, predictions = _client(monkeypatch, tmp_path)

    def boom(*a, **k):
        raise AssertionError("must not load torch / the checkpoint module")
    monkeypatch.setattr(predictions, "load_checkpoint", boom)
    torch_loaded = "torch" in sys.modules
    t0 = time.perf_counter()
    r = c.get("/api/v1/predictions/aapl")
    assert time.perf_counter() - t0 < 1.0
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "not_ready" and body["symbol"] == "AAPL" and body["horizon"] == 7
    assert body["methodology_url"] == "/methodology" and "random walk" in body["reason"]
    assert body["predicted_return"] is None and body["predicted_direction"] is None
    assert body["served_version_id"] is None and body["governance"]["status"] == "registry_unavailable"
    if not torch_loaded:
        assert "torch" not in sys.modules


def test_bad_horizon_still_422(monkeypatch, tmp_path):
    c, _ = _client(monkeypatch, tmp_path)
    assert c.get("/api/v1/predictions/AAPL?horizon=3").status_code == 422


def test_checkpoint_on_disk_without_a_governed_pointer_is_not_served(monkeypatch, tmp_path):
    """Before governance this file would have been loaded and served."""
    c, predictions = _client(monkeypatch, tmp_path)
    (tmp_path / "lstm_prod_300_h7_20260508_230517.pt").write_bytes(b"")

    def boom(*a, **k):
        raise AssertionError("an ungoverned checkpoint must never reach inference")
    monkeypatch.setattr(predictions, "_run_inference", boom)
    body = c.get("/api/v1/predictions/MSFT").json()
    assert body["status"] == "not_ready" and body["governance"]["governed"] is False
