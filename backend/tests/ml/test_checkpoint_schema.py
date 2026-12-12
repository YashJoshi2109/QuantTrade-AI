"""Regression tests: feature schema is versioned per checkpoint and serving fails closed.

Bug: FEATURE_COLUMNS grew from 24 to 43 and load_checkpoint(strict_features=True)
required equality with the current list, so every 24-feature checkpoint was
rejected and StockPredictor silently served an untrained random-weight LSTM.
"""

from __future__ import annotations

from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
import torch
from sklearn.preprocessing import StandardScaler

from ml.checkpoint import (
    FeatureSchemaMismatch,
    load_checkpoint,
    save_checkpoint,
    select_checkpoint_features,
)
from ml.config import TrainConfig
from ml.constants import FEATURE_COLUMNS, SPY_DEPENDENT_COLUMNS
from ml.model import LSTMPredictor

LEGACY_24 = list(FEATURE_COLUMNS[:24])


def _ohlcv(rows: int = 400, seed: int = 0, start: str = "2023-01-02") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(start=start, periods=rows)
    close = 100 + np.cumsum(rng.normal(0, 1, rows))
    close = np.maximum(close, 5)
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


def _save(tmp_path, cols, name="lstm_t_h1_20260101_000000.pt"):
    n = len(cols)
    model = LSTMPredictor(input_size=n, hidden_size=16, num_layers=1)
    scaler = StandardScaler().fit(np.random.randn(50, n))
    path = tmp_path / name
    save_checkpoint(model, scaler, TrainConfig(), {}, path, horizon=1, feature_columns=cols)
    return path, model


class TestPerCheckpointSchema:
    def test_legacy_24_feature_checkpoint_loads(self, tmp_path):
        path, _ = _save(tmp_path, LEGACY_24)
        _, scaler, meta, _ = load_checkpoint(path, strict_features=True)
        assert meta.feature_columns == LEGACY_24
        assert scaler.n_features_in_ == 24

    def test_current_43_feature_checkpoint_loads(self, tmp_path):
        path, _ = _save(tmp_path, list(FEATURE_COLUMNS))
        _, _, meta, _ = load_checkpoint(path)
        assert meta.feature_columns == list(FEATURE_COLUMNS)

    def test_unknown_feature_column_rejected(self, tmp_path):
        path, _ = _save(tmp_path, LEGACY_24[:-1] + ["Not_A_Feature"])
        with pytest.raises(FeatureSchemaMismatch):
            load_checkpoint(path)

    def test_missing_schema_rejected(self, tmp_path):
        path, _ = _save(tmp_path, LEGACY_24)
        ckpt = torch.load(path, weights_only=False)
        ckpt["metadata"]["feature_columns"] = None
        torch.save(ckpt, path)
        with pytest.raises(FeatureSchemaMismatch):
            load_checkpoint(path)

    def test_schema_length_must_match_model(self, tmp_path):
        path, _ = _save(tmp_path, LEGACY_24)
        ckpt = torch.load(path, weights_only=False)
        ckpt["metadata"]["feature_columns"] = LEGACY_24[:20]
        torch.save(ckpt, path)
        with pytest.raises(FeatureSchemaMismatch):
            load_checkpoint(path)

    def test_select_rejects_nan_marked_columns(self):
        df = pd.DataFrame({c: [1.0, 2.0] for c in LEGACY_24})
        df["Returns_vs_SPY"] = np.nan
        with pytest.raises(FeatureSchemaMismatch):
            select_checkpoint_features(df, LEGACY_24)

    def test_select_returns_checkpoint_order(self):
        df = pd.DataFrame({c: [float(i)] for i, c in enumerate(FEATURE_COLUMNS)})
        out = select_checkpoint_features(df, LEGACY_24[::-1])
        assert out.shape == (1, 24)
        assert list(out[0]) == [float(FEATURE_COLUMNS.index(c)) for c in LEGACY_24[::-1]]


class TestPredictorServesCheckpointSchema:
    def test_24_feature_checkpoint_is_served(self, tmp_path):
        from app.services import lstm_prediction_service as svc

        path, model = _save(tmp_path, LEGACY_24)
        raw = _ohlcv(seed=1)
        spy = _ohlcv(seed=2)

        def fake_download(symbol, period="2y", cache_dir=None):
            return spy if symbol == "SPY" else raw

        with patch.object(svc.StockPredictor, "_get_checkpoint_path", return_value=str(path)), \
             patch.object(svc, "_download_symbol", side_effect=fake_download):
            predictor = svc.StockPredictor()
            assert predictor.is_trained
            assert predictor._trained_feature_columns[1] == LEGACY_24
            pred = predictor.predict("AAPL", timeframe_days=1)
        assert pred.model_source == "trained"

    def test_spy_missing_fails_closed_for_spy_checkpoint(self, tmp_path):
        from app.services import lstm_prediction_service as svc

        assert "Returns_vs_SPY" in LEGACY_24 and "Returns_vs_SPY" in SPY_DEPENDENT_COLUMNS
        path, _ = _save(tmp_path, LEGACY_24)
        raw = _ohlcv(seed=1)

        def fake_download(symbol, period="2y", cache_dir=None):
            return pd.DataFrame() if symbol == "SPY" else raw

        with patch.object(svc.StockPredictor, "_get_checkpoint_path", return_value=str(path)), \
             patch.object(svc, "_download_symbol", side_effect=fake_download):
            predictor = svc.StockPredictor()
            with pytest.raises(ValueError, match="SPY"):
                predictor.predict("AAPL", timeframe_days=1)

    def test_bad_checkpoint_means_not_ready(self, tmp_path):
        from app.services import lstm_prediction_service as svc

        path, _ = _save(tmp_path, LEGACY_24[:-1] + ["Not_A_Feature"])
        with patch.object(svc.StockPredictor, "_get_checkpoint_path", return_value=str(path)):
            predictor = svc.StockPredictor()
        assert predictor.is_trained is False
        with pytest.raises(svc.ModelNotReadyError):
            predictor.predict("AAPL", timeframe_days=1)
