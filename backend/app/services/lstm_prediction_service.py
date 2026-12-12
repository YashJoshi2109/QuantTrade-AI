"""
LSTM-based Stock Price Prediction Service.

Loads trained checkpoints from backend/ml/checkpoints/ if available.
Fails closed when no servable checkpoint exists: predict() raises
ModelNotReadyError and the cached API returns status "not_ready" with no
predictions. An untrained (random-weight) model is never served.

Results are cached for 5 minutes.
Single source of truth for model architecture: ml.model.LSTMPredictor
Single source of truth for feature engineering: ml.dataset.compute_features
"""

from __future__ import annotations

import logging
import os
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
import torch
import torch.nn as nn
import yfinance as yf
from sklearn.preprocessing import MinMaxScaler

# Make ml/ package importable when this service is imported from backend/
_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass
class PricePrediction:
    """Single-horizon price prediction."""

    timeframe: str
    predicted_price: float
    current_price: float
    confidence: float
    direction: str  # UP, DOWN, NEUTRAL
    probability_up: float
    range_low: float
    range_high: float
    expected_return: float  # percentage
    model_source: str = "untrained"  # "trained" | "untrained" | "fallback"


# ---------------------------------------------------------------------------
# Try to import the trained ML pipeline; fall back gracefully if unavailable
# ---------------------------------------------------------------------------

_ML_AVAILABLE = False
try:
    from ml.model import LSTMPredictor as _TrainedLSTMPredictor
    from ml.dataset import compute_features as _compute_features_v2
    from ml.dataset import download_symbol as _download_symbol
    from ml.checkpoint import find_latest_checkpoint, load_checkpoint, select_checkpoint_features
    from ml.calibration import calibrated_confidence
    from ml.constants import FEATURE_COLUMNS as _FEATURE_COLUMNS_V2
    from ml.constants import DEFAULT_CHECKPOINT_DIR, DEFAULT_CACHE_DIR
    from ml.constants import SPY_DEPENDENT_COLUMNS
    _ML_AVAILABLE = True
except Exception as exc:  # pragma: no cover — degrades gracefully
    logger.warning("ML pipeline not available, using legacy LSTMPredictor: %s", exc)


class ModelNotReadyError(RuntimeError):
    """Raised when no trained, schema-valid checkpoint is loaded for serving."""


# ---------------------------------------------------------------------------
# LSTM Model — legacy definition for backward compatibility
# ---------------------------------------------------------------------------


class LSTMPredictor(nn.Module):
    """3-layer LSTM with attention for stock price prediction.

    Legacy class kept for backward compatibility with existing tests.
    New code should use ml.model.LSTMPredictor.
    """

    def __init__(self, input_size: int = 12, hidden_size: int = 128, num_layers: int = 3):
        super().__init__()
        self.hidden_size = hidden_size
        self.num_layers = num_layers

        self.lstm = nn.LSTM(
            input_size,
            hidden_size,
            num_layers,
            batch_first=True,
            dropout=0.2,
        )
        self.attention = nn.Linear(hidden_size, 1)
        self.fc1 = nn.Linear(hidden_size, 64)
        self.fc2 = nn.Linear(64, 1)
        self.relu = nn.ReLU()
        self.dropout = nn.Dropout(0.2)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        lstm_out, _ = self.lstm(x)
        attention_weights = torch.softmax(
            self.attention(lstm_out).squeeze(-1), dim=1
        )
        context = torch.sum(lstm_out * attention_weights.unsqueeze(-1), dim=1)
        out = self.fc1(context)
        out = self.relu(out)
        out = self.dropout(out)
        out = self.fc2(out)
        return out


# ---------------------------------------------------------------------------
# Legacy feature helpers (kept for backward compatibility — tests import these)
# ---------------------------------------------------------------------------


def _calculate_rsi(prices: pd.Series, period: int = 14) -> pd.Series:
    delta = prices.diff()
    gain = delta.where(delta > 0, 0).rolling(window=period).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()
    rs = gain / loss
    return 100 - (100 / (1 + rs))


def _calculate_macd(prices: pd.Series) -> tuple[pd.Series, pd.Series]:
    exp1 = prices.ewm(span=12, adjust=False).mean()
    exp2 = prices.ewm(span=26, adjust=False).mean()
    macd = exp1 - exp2
    signal = macd.ewm(span=9, adjust=False).mean()
    return macd, signal


def _calculate_bollinger(prices: pd.Series, period: int = 20) -> tuple[pd.Series, pd.Series]:
    sma = prices.rolling(window=period).mean()
    std = prices.rolling(window=period).std()
    return sma + (std * 2), sma - (std * 2)


# ---------------------------------------------------------------------------
# Stock Predictor (ensemble engine)
# ---------------------------------------------------------------------------


class NoTrainedModelError(ModelNotReadyError):
    """No governed, trained checkpoint is loaded for the requested horizon."""


class StockPredictor:
    """Ensemble prediction engine.

    If a trained checkpoint is found:
        - Loads trained model + persisted scaler per horizon
        - Uses ml.dataset.compute_features, then selects exactly the
          checkpoint's own saved feature_columns (feature schema is versioned
          per checkpoint), then scaler.transform() at inference
        - Confidence comes from historical OOS calibration table

    Otherwise predict() raises ModelNotReadyError. There is no untrained
    fallback: a random-weight model must never produce a served prediction.
    """

    _FEATURE_COLS = [
        "Close", "Volume", "SMA_20", "SMA_50",
        "RSI", "MACD", "Signal", "BB_upper", "BB_lower",
        "Volume_SMA", "Price_Change", "Volume_Change",
    ]

    def __init__(self) -> None:
        self._trained_models: Dict[int, Any] = {}
        self._trained_scalers: Dict[int, Any] = {}
        self._trained_calibrations: Dict[int, Any] = {}
        self._trained_feature_columns: Dict[int, List[str]] = {}
        self._governance: Dict[int, Any] = {}   # horizon -> serving decision
        self._trained = False

        if _ML_AVAILABLE:
            self._load_all_checkpoints()

        if not self._trained:
            logger.warning(
                "No servable trained LSTM checkpoint loaded; predictions are not_ready "
                "(no untrained fallback)."
            )
        # Scaler for the legacy 12-feature prepare_features() helper only.
        self.scaler = MinMaxScaler()

    def _get_checkpoint_path(self, horizon: int) -> Optional[str]:
        """The governed checkpoint for the horizon, or None.

        Only the version the governance registry's production pointer names
        is used, and only after its sha256 matched the version record
        (ml.governance.serving). There is no fallback to the newest file on
        disk: without a governed model this returns None, the horizon is not
        loaded, and predict() raises NoTrainedModelError (not_ready)."""
        try:
            from ml.governance import serving
            decision = serving.resolve_with_own_session(
                serving.prediction_model_name(horizon), artifact_dir=DEFAULT_CHECKPOINT_DIR)
        except Exception as exc:  # noqa: BLE001  (fail closed)
            logger.error("governed checkpoint lookup failed for h=%d: %s", horizon, type(exc).__name__)
            return None
        self._governance[horizon] = decision.public()
        if not decision.servable:
            if decision.status != serving.NO_POINTER:
                logger.error("no governed model for h=%d: %s (%s)", horizon, decision.status, decision.reason)
            return None
        logger.info("governed checkpoint for h=%d: version %s", horizon, decision.version_id)
        return decision.artifact_path

    def _load_all_checkpoints(self) -> None:
        """Attempt to load trained models for each horizon."""
        for h in (1, 7, 30):
            try:
                ckpt_path_str = self._get_checkpoint_path(h)
                if ckpt_path_str is None:
                    continue
                ckpt_path = Path(ckpt_path_str)
                # strict_features validates the checkpoint's own saved schema;
                # inference then computes exactly metadata.feature_columns.
                model, scaler, metadata, calibration = load_checkpoint(
                    ckpt_path, device="cpu", strict_features=True
                )
                self._trained_models[h] = model
                self._trained_scalers[h] = scaler
                self._trained_calibrations[h] = calibration
                self._trained_feature_columns[h] = list(metadata.feature_columns)
                self._trained = True
                logger.info("Loaded trained LSTM checkpoint for h=%d: %s", h, ckpt_path.name)
            except Exception as exc:
                logger.warning("Failed to load checkpoint for h=%d: %s", h, exc)

    @property
    def is_trained(self) -> bool:
        return self._trained

    # ── Legacy feature helper (not used for serving) ───────────────────
    def prepare_features(self, symbol: str, lookback_days: int = 60) -> np.ndarray:
        """Legacy 12-feature preparation. Not used to serve predictions."""
        stock = yf.Ticker(symbol)
        df = stock.history(period=f"{lookback_days}d")
        if df is None or df.empty:
            df = stock.history(period="1y")
        if df is None or df.empty:
            raise ValueError(f"No price data available for {symbol}")

        df["SMA_20"] = df["Close"].rolling(window=20).mean()
        df["SMA_50"] = df["Close"].rolling(window=50).mean()
        df["RSI"] = _calculate_rsi(df["Close"])
        df["MACD"], df["Signal"] = _calculate_macd(df["Close"])
        df["BB_upper"], df["BB_lower"] = _calculate_bollinger(df["Close"])
        df["Volume_SMA"] = df["Volume"].rolling(window=20).mean()
        df["Price_Change"] = df["Close"].pct_change()
        df["Volume_Change"] = df["Volume"].pct_change()

        df = df[self._FEATURE_COLS].dropna()
        if df.empty:
            raise ValueError(f"Insufficient feature rows for {symbol}")

        return self.scaler.fit_transform(df.values)

    # ── Trained feature path ───────────────────────────────────────────
    def _prepare_features_trained(self, symbol: str, horizon: int) -> tuple[np.ndarray, float]:
        """compute_features, select the checkpoint's own columns, scaler.transform()."""
        raw_df = _download_symbol(symbol, period="2y", cache_dir=DEFAULT_CACHE_DIR)
        if raw_df is None or raw_df.empty:
            raise ValueError(f"No price data available for {symbol}")

        feature_columns = self._trained_feature_columns[horizon]
        spy_df = _download_symbol("SPY", period="2y", cache_dir=DEFAULT_CACHE_DIR)
        spy_ok = spy_df is not None and not spy_df.empty
        needs_spy = [c for c in feature_columns if c in SPY_DEPENDENT_COLUMNS]
        if needs_spy and not spy_ok:
            # Do not serve SPY-relative features as neutral constants.
            raise ValueError(
                f"SPY data unavailable; checkpoint needs SPY-relative features {needs_spy}"
            )
        feat_df = _compute_features_v2(raw_df, spy_df if spy_ok else None)
        if feat_df.empty:
            raise ValueError(f"Insufficient feature rows for {symbol}")

        scaler = self._trained_scalers[horizon]
        features = scaler.transform(select_checkpoint_features(feat_df, feature_columns))
        current_price = float(raw_df["Close"].iloc[-1])
        return features, current_price

    # ── Prediction ─────────────────────────────────────────────────────
    def predict(self, symbol: str, timeframe_days: int = 1) -> PricePrediction:
        """Single-horizon prediction from a *trained* checkpoint for exactly that horizon.

        Raises NoTrainedModelError (a ModelNotReadyError) otherwise: when no
        governed, schema-valid checkpoint is loaded at all, or none is loaded
        for this exact horizon. Previously this (a) served the closest trained
        horizon relabelled as the requested one (h=1 output shown as
        "7_day"/"30_day"), and (b) with no checkpoint at all, fell back to a
        randomly initialised LSTM whose noise reached users as high-confidence
        alerts. Neither is acceptable to show.
        """
        if not self._trained or timeframe_days not in self._trained_models:
            raise NoTrainedModelError(
                f"no trained model for horizon={timeframe_days}; prediction for {symbol} is not_ready"
            )
        return self._predict_trained(symbol, timeframe_days, timeframe_days)

    def _predict_trained(self, symbol: str, timeframe_days: int, horizon_key: int) -> PricePrediction:
        t0 = time.time()
        features, current_price = self._prepare_features_trained(symbol, horizon_key)

        seq_len = 60
        if len(features) < seq_len:
            seq_len = len(features)

        X = torch.FloatTensor(features[-seq_len:]).unsqueeze(0)
        model = self._trained_models[horizon_key]

        with torch.no_grad():
            # Trained model predicts log return at horizon_key days
            raw_pred = model(X).item()

        predicted_change = float(np.expm1(raw_pred))  # log return -> simple return
        predicted_price = current_price * (1 + predicted_change)

        # Calibrated confidence from OOS performance
        calibration = self._trained_calibrations.get(horizon_key)
        if calibration is not None:
            confidence = calibrated_confidence(raw_pred, calibration)
        else:
            confidence = 0.6

        expected_return = predicted_change * 100

        # Direction + probability
        if expected_return > 0.5:
            direction = "UP"
            probability_up = min(0.95, 0.5 + confidence * 0.5)
        elif expected_return < -0.5:
            direction = "DOWN"
            probability_up = max(0.05, 0.5 - confidence * 0.5)
        else:
            direction = "NEUTRAL"
            probability_up = 0.5

        # Range from ATR estimate (last ATR column — index 13 in new feature set)
        try:
            recent_close = features[-30:, 0]  # scaled close
            vol_proxy = float(np.std(recent_close)) * 0.03  # rough volatility
        except Exception:
            vol_proxy = 0.02
        range_low = predicted_price * (1 - vol_proxy * 2)
        range_high = predicted_price * (1 + vol_proxy * 2)

        latency_ms = (time.time() - t0) * 1000

        # Log prediction for monitoring / drift detection
        try:
            from ml.prediction_logger import prediction_logger
            prediction_logger.log_prediction(
                symbol=symbol,
                horizon=horizon_key,
                model_name=f"lstm_h{horizon_key}",
                model_version=1,
                predicted_return=expected_return,
                predicted_direction="up" if expected_return > 0 else "down",
                confidence=confidence,
                current_price=current_price,
                predicted_price=predicted_price,
                latency_ms=latency_ms,
            )
        except Exception:
            pass

        return PricePrediction(
            timeframe=f"{timeframe_days}_day",
            predicted_price=round(predicted_price, 2),
            current_price=round(current_price, 2),
            confidence=round(confidence, 3),
            direction=direction,
            probability_up=round(probability_up, 3),
            range_low=round(range_low, 2),
            range_high=round(range_high, 2),
            expected_return=round(expected_return, 2),
            model_source="trained",
        )


# ---------------------------------------------------------------------------
# Cached prediction API (called by stock_analysis_client)
# ---------------------------------------------------------------------------

_predictor: Optional[StockPredictor] = None
_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}
_CACHE_TTL = 300  # 5 minutes


def _get_predictor() -> StockPredictor:
    global _predictor
    if _predictor is None:
        _predictor = StockPredictor()
    return _predictor


async def predict(symbol: str, horizons: Optional[List[int]] = None) -> Dict[str, Any]:
    """Generate LSTM predictions for a symbol across multiple horizons."""
    if horizons is None:
        horizons = [1, 7, 30]

    cache_key = f"{symbol}:{'_'.join(str(h) for h in sorted(horizons))}"
    now = time.time()

    if cache_key in _cache:
        cached_at, cached_result = _cache[cache_key]
        if now - cached_at < _CACHE_TTL:
            return cached_result

    predictor = _get_predictor()
    predictions = []

    for h in horizons:
        try:
            pred = predictor.predict(symbol, timeframe_days=h)
            predictions.append(asdict(pred))
        except ModelNotReadyError:
            continue  # only governed, trained horizons are served
        except Exception as exc:
            logger.warning("LSTM prediction failed for %s/%dd: %s", symbol, h, exc)

    result = {
        "symbol": symbol,
        "generated_at": pd.Timestamp.now(tz="UTC").isoformat(),
        "predictions": predictions,
        "model_trained": predictor.is_trained,
        "status": "ready" if predictor.is_trained else "not_ready",
    }

    _cache[cache_key] = (now, result)

    if len(_cache) > 500:
        _cache.clear()

    return result
