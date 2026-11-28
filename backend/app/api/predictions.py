"""Prediction serving endpoint.

GET /api/v1/predictions/{symbol}?horizon=7

Loads the latest local checkpoint for the requested horizon, computes features
via FeatureStore, runs LSTM inference, and returns a structured prediction.
Results are cached in memory for 1 hour to avoid redundant computation.
"""

import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from ml.constants import DEFAULT_CHECKPOINT_DIR, DEFAULT_SEQ_LEN, DEFAULT_HORIZONS

logger = logging.getLogger(__name__)

# torch (and ml.checkpoint, which imports it) are loaded lazily on the first
# prediction request: importing the API must not pull ~300MB of torch into the
# 768M API container (tests/copilot/test_no_torch_import.py).


def find_latest_checkpoint(*a, **kw):
    from ml.checkpoint import find_latest_checkpoint as _f
    return _f(*a, **kw)


def load_checkpoint(*a, **kw):
    from ml.checkpoint import load_checkpoint as _f
    return _f(*a, **kw)

router = APIRouter()

# ── In-memory prediction cache ────────────────────────────────────────
# Keys: (symbol, horizon) → {"result": dict, "expires_at": float}
_prediction_cache: dict[tuple[str, int], dict[str, Any]] = {}
_CACHE_TTL_SECONDS = 3600  # 1 hour

# ── Model cache — keep loaded checkpoints in memory across requests ───
# Keys: horizon → (model, scaler, metadata, calibration, path_mtime)
_model_cache: dict[int, tuple[Any, Any, Any, Any, float]] = {}


def _load_model_for_horizon(horizon: int):
    """Load (or return cached) model for the given horizon.

    Returns (model, scaler, metadata, calibration) or raises HTTPException.
    Reloads if the checkpoint file has been updated since last load.
    """
    checkpoint_path = find_latest_checkpoint(DEFAULT_CHECKPOINT_DIR, horizon=horizon)
    if checkpoint_path is None:
        raise HTTPException(
            status_code=404,
            detail=f"No checkpoint found for horizon={horizon}. "
                   f"Run training first or check {DEFAULT_CHECKPOINT_DIR}.",
        )

    current_mtime = checkpoint_path.stat().st_mtime
    cached = _model_cache.get(horizon)
    if cached is not None:
        model, scaler, metadata, calibration, cached_mtime = cached
        if cached_mtime == current_mtime:
            return model, scaler, metadata, calibration

    logger.info("Loading checkpoint for h%d: %s", horizon, checkpoint_path.name)
    try:
        model, scaler, metadata, calibration = load_checkpoint(
            checkpoint_path, device="cpu", strict_features=True
        )
    except Exception as exc:
        logger.error("Failed to load checkpoint %s: %s", checkpoint_path, exc)
        raise HTTPException(
            status_code=503,
            detail=f"Prediction model unavailable for horizon={horizon}",
        )

    _model_cache[horizon] = (model, scaler, metadata, calibration, current_mtime)
    return model, scaler, metadata, calibration


def _model_version_from_path(checkpoint_path: Path) -> str:
    """Extract a model version string from the checkpoint filename.

    Files are named like: lstm_prod_300_h1_20260508_230517.pt
    Returns e.g. 'v20260508_2305'.
    """
    stem = checkpoint_path.stem  # e.g. lstm_prod_300_h1_20260508_230517
    parts = stem.split("_")
    # Look for a date-like part (8 digits)
    date_part = next((p for p in parts if len(p) == 8 and p.isdigit()), None)
    time_part = next((p for p in parts if len(p) == 6 and p.isdigit()), None)
    if date_part and time_part:
        return f"v{date_part}_{time_part[:4]}"
    return f"v{stem[-14:]}" if len(stem) >= 14 else f"v{stem}"


def _run_inference(symbol: str, horizon: int) -> dict:
    """Core inference logic — blocking, runs in FastAPI thread pool."""
    # Load model
    checkpoint_path = find_latest_checkpoint(DEFAULT_CHECKPOINT_DIR, horizon=horizon)
    if checkpoint_path is None:
        raise HTTPException(
            status_code=404,
            detail=f"No checkpoint found for horizon={horizon}.",
        )
    model, scaler, metadata, calibration = _load_model_for_horizon(horizon)

    # Fetch features
    seq_len = metadata.seq_len if metadata.seq_len else DEFAULT_SEQ_LEN
    from ml.feature_store import feature_store  # lazy: imports torch via ml.dataset

    features_df = feature_store.get_features(symbol, lookback=seq_len)
    if features_df is None or len(features_df) < seq_len:
        raise HTTPException(
            status_code=503,
            detail=f"Feature data unavailable for {symbol}. "
                   f"Got {len(features_df) if features_df is not None else 0} rows, need {seq_len}.",
        )

    # Select and order feature columns
    feature_cols = metadata.feature_columns or list(features_df.columns)
    try:
        X_raw = features_df[feature_cols].values[-seq_len:]  # (seq_len, n_features)
    except KeyError as exc:
        logger.error("Feature column mismatch for %s: %s", symbol, exc)
        raise HTTPException(
            status_code=503,
            detail=f"Prediction features unavailable for {symbol}",
        )

    # Scale features using checkpoint scaler
    try:
        X_scaled = scaler.transform(X_raw)  # (seq_len, n_features)
    except Exception as exc:
        logger.error("Scaler failed for %s: %s", symbol, exc)
        raise HTTPException(status_code=503, detail="Prediction features unavailable")

    # Build tensor: (1, seq_len, n_features)
    import torch

    X_tensor = torch.tensor(X_scaled, dtype=torch.float32).unsqueeze(0)

    # Inference
    with torch.no_grad():
        raw_output = model(X_tensor)  # (1, 1)
    predicted_return = float(raw_output.squeeze().item())

    predicted_direction = "up" if predicted_return >= 0 else "down"

    # A sigmoid of |predicted_return| used to be reported as "confidence". It is
    # not a probability and was never calibrated, so a model that failed its
    # validation gates looked confident. Only a promoted model reports one.
    from app.services.model_status import EXPERIMENTAL_LABEL, ml_model_promoted, ml_status_summary

    promoted = ml_model_promoted()
    confidence = None
    if promoted and calibration is not None:
        try:
            from ml.calibration import calibrated_confidence
            confidence = round(float(calibrated_confidence(predicted_return, calibration)), 4)
        except Exception:
            confidence = None

    version = _model_version_from_path(checkpoint_path)
    computed_at = datetime.now(timezone.utc).isoformat()

    return {
        "symbol": symbol.upper(),
        "horizon": horizon,
        "predicted_return": round(predicted_return, 6),
        "predicted_direction": predicted_direction,
        "confidence": confidence,
        "model_version": version,
        "computed_at": computed_at,
        "experimental": not promoted,
        "label": EXPERIMENTAL_LABEL,
        "model_status": ml_status_summary(),
    }


METHODOLOGY_URL = "/methodology"


def _checkpoint_present(horizon: int) -> bool:
    """Same file pattern as ml.checkpoint.find_latest_checkpoint, without
    importing torch."""
    d = Path(DEFAULT_CHECKPOINT_DIR)
    try:
        return d.is_dir() and any(d.glob(f"*_h{horizon}_*.pt"))
    except OSError:
        return False


def not_ready(symbol: str, horizon: int) -> dict:
    """200 body when no model is deployed for this horizon."""
    try:
        from app.services.model_status import ml_status_summary
        status_summary = ml_status_summary()
    except Exception:  # noqa: BLE001
        status_summary = None
    return {
        "symbol": symbol,
        "horizon": horizon,
        "status": "not_ready",
        "reason": ("No price-prediction model is deployed. The LSTM never passed the walk-forward "
                   "promotion gate (no edge over a random walk), so its scheduled retraining is paused; "
                   "the research model has not passed the gate either."),
        "methodology_url": METHODOLOGY_URL,
        "predicted_return": None,
        "predicted_direction": None,
        "confidence": None,
        "experimental": True,
        "model_status": status_summary,
    }


@router.get("/predictions/{symbol}")
def get_prediction(
    symbol: str,
    horizon: int = Query(default=7, description="Forecast horizon in days (7 supported; h=1 deprecated)"),
):
    """Return LSTM prediction for a single symbol at the given horizon.

    - **symbol**: stock ticker (e.g. AAPL, MSFT)
    - **horizon**: 1 or 7 days
    """
    symbol = symbol.upper().strip()

    if horizon not in DEFAULT_HORIZONS:
        raise HTTPException(
            status_code=422,
            detail=f"horizon must be one of {DEFAULT_HORIZONS}, got {horizon}.",
        )

    # No deployed checkpoint: answer at once (no torch import, which took ~15 s
    # on the first call) with a 200 the UI can render, instead of a slow 404.
    if not _checkpoint_present(horizon):
        return not_ready(symbol, horizon)

    cache_key = (symbol, horizon)
    now = time.monotonic()
    cached = _prediction_cache.get(cache_key)
    if cached is not None and cached["expires_at"] > now:
        logger.debug("Cache hit for %s h%d", symbol, horizon)
        return cached["result"]

    result = _run_inference(symbol, horizon)

    _prediction_cache[cache_key] = {
        "result": result,
        "expires_at": now + _CACHE_TTL_SECONDS,
    }
    return result
