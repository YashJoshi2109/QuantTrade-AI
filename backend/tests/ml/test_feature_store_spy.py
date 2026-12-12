"""Regression tests: FeatureStore must compute SPY-relative features like training.

Bug: compute_and_store called compute_features(df) with spy_df=None, so the
served Returns_vs_SPY / Beta_SPY_20d / Corr_SPY_20d were the constants
0.0 / 1.0 / 0.0 while training passed real SPY.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import ml.feature_store as fs_mod
from ml.constants import SPY_DEPENDENT_COLUMNS
from ml.dataset import compute_features


def _ohlcv(rows: int = 500, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(start="2022-01-03", periods=rows)
    close = np.maximum(100 + np.cumsum(rng.normal(0, 1, rows)), 5)
    return pd.DataFrame(
        {
            "Open": close * (1 + rng.normal(0, 0.002, rows)),
            "High": close * 1.01,
            "Low": close * 0.99,
            "Close": close,
            "Volume": rng.integers(1_000_000, 5_000_000, rows).astype(float),
        },
        index=idx,
    )


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(fs_mod, "_symbol_path", lambda s: tmp_path / f"{s}.parquet")
    monkeypatch.setattr(fs_mod, "_stats_path", lambda s: tmp_path / f"{s}_stats.json")
    return fs_mod.FeatureStore(), tmp_path


def test_compute_and_store_uses_real_spy(store, monkeypatch):
    fstore, tmp_path = store
    raw, spy = _ohlcv(seed=1), _ohlcv(seed=2)
    calls = []

    def fake_download(symbol, period="5y", **kw):
        calls.append(symbol)
        return spy if symbol == "SPY" else raw

    monkeypatch.setattr(fs_mod, "download_symbol", fake_download)
    meta = fstore.compute_and_store("AAPL", force=True)

    assert meta is not None and meta.spy_available is True
    assert "SPY" in calls
    stored = pd.read_parquet(tmp_path / "AAPL.parquet")
    expected = compute_features(raw, spy).dropna()
    for col in SPY_DEPENDENT_COLUMNS:
        assert stored[col].nunique() > 1, f"{col} is constant"
        np.testing.assert_allclose(stored[col].to_numpy(), expected[col].to_numpy())
    assert set(SPY_DEPENDENT_COLUMNS) <= set(meta.stats)


def test_compute_and_store_marks_spy_unavailable(store, monkeypatch):
    fstore, tmp_path = store
    raw = _ohlcv(seed=1)

    def fake_download(symbol, period="5y", **kw):
        return pd.DataFrame() if symbol == "SPY" else raw

    monkeypatch.setattr(fs_mod, "download_symbol", fake_download)
    meta = fstore.compute_and_store("AAPL", force=True)

    assert meta is not None
    assert meta.spy_available is False
    assert meta.unavailable_columns == list(SPY_DEPENDENT_COLUMNS)
    stored = pd.read_parquet(tmp_path / "AAPL.parquet")
    for col in SPY_DEPENDENT_COLUMNS:
        # Never the silent 0.0 / 1.0 / 0.0 constants
        assert stored[col].isna().all()
        assert col not in meta.stats
    # Other features are still stored
    assert stored["Log_Return"].notna().all()


def test_drift_detector_skips_unavailable_spy_columns(store, monkeypatch):
    from ml.drift_detector import DriftDetector

    fstore, tmp_path = store
    raw = _ohlcv(seed=1)
    monkeypatch.setattr(
        fs_mod, "download_symbol",
        lambda symbol, period="5y", **kw: pd.DataFrame() if symbol == "SPY" else raw,
    )
    meta = fstore.compute_and_store("AAPL", force=True)
    current = pd.read_parquet(tmp_path / "AAPL.parquet").tail(60)
    drifts = DriftDetector().detect_feature_drift(meta.stats, current, list(current.columns))
    for col in SPY_DEPENDENT_COLUMNS:
        assert col not in drifts
