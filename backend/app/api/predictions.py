"""Prediction serving endpoint.

GET /api/v1/predictions/{symbol}?horizon=7

Serves the model version the governance registry's production pointer names
for the horizon (``ml.governance.serving``), and only that one: the artifact
is looked up by the version record's file name, its sha256 is checked against
the record before it is loaded, and the response says which version answered
(``served_version_id``, ``governance``).

With no governed model (no pointer, no passing gate report, a hash mismatch,
a missing artifact, registry unreachable) the answer is the 200 ``not_ready``
body with ``governance.status`` saying which. There is no fallback to the
newest checkpoint on disk.

Results are cached in memory for 1 hour per (symbol, horizon); a cached
result is returned only while the pointer still names the version that
produced it.
"""

import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from ml.constants import DEFAULT_CHECKPOINT_DIR, DEFAULT_SEQ_LEN, DEFAULT_HORIZONS
from ml.governance import serving

logger = logging.getLogger(__name__)

# torch (and ml.checkpoint, which imports it) are loaded lazily on the first
# prediction request: importing the API must not pull ~300MB of torch into the
# 768M API container (tests/copilot/test_no_torch_import.py).


def load_checkpoint(*a, **kw):
    from ml.checkpoint import load_checkpoint as _f
    return _f(*a, **kw)

router = APIRouter()

# ── In-memory prediction cache ────────────────────────────────────────
# Keys: (symbol, horizon) → {"result": dict, "expires_at": float, "version": (version_id, pointer_revision)}
_prediction_cache: dict[tuple[str, int], dict[str, Any]] = {}
_CACHE_TTL_SECONDS = 3600  # 1 hour

# ── Model cache — keep loaded checkpoints in memory across requests ───
# Keys: horizon → (model, scaler, metadata, calibration, path_mtime, version_id, artifact_sha256)
_model_cache: dict[int, tuple[Any, Any, Any, Any, float, str, str]] = {}


class NotServable(Exception):
    """The governed artifact could not be used; carries the refusal."""

    def __init__(self, decision: serving.ServingDecision):
        super().__init__(decision.status)
        self.decision = decision


def _registry_db():
    """A session for the registry read, or None when no database is
    configured (the answer is then ``registry_unavailable``, not a 500)."""
    from app.db import database
    if database.SessionLocal is None:
        yield None
        return
    db = database.SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _load_model_for_horizon(horizon: int, decision: serving.ServingDecision):
    """Load (or return cached) the governed model for the horizon.

    Returns (model, scaler, metadata, calibration). The artifact's sha256 is
    verified against the version record every time the file is (re)loaded: on
    the first use, when the live version changes and when the file changes.
    """
    checkpoint_path = Path(decision.artifact_path)
    try:
        current_mtime = checkpoint_path.stat().st_mtime
    except OSError:
        raise NotServable(serving.verify_artifact_hash(decision))   # -> artifact_missing
    cached = _model_cache.get(horizon)
    if cached is not None:
        model, scaler, metadata, calibration, cached_mtime, version_id, sha = cached
        if (cached_mtime, version_id, sha) == (current_mtime, decision.version_id, decision.artifact_sha256):
            return model, scaler, metadata, calibration
        _model_cache.pop(horizon, None)

    verified = serving.verify_artifact_hash(decision)
    if not verified.servable:
        raise NotServable(verified)

    logger.info("Loading governed checkpoint for h%d: version %s (%s)", horizon, decision.version_id,
                checkpoint_path.name)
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

    _model_cache[horizon] = (model, scaler, metadata, calibration, current_mtime, decision.version_id,
                             decision.artifact_sha256)
    return model, scaler, metadata, calibration


def _run_inference(symbol: str, horizon: int, decision: serving.ServingDecision) -> dict:
    """Core inference logic — blocking, runs in FastAPI thread pool."""
    model, scaler, metadata, calibration = _load_model_for_horizon(horizon, decision)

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

    # Select exactly the checkpoint's own feature columns (schema is versioned
    # per checkpoint and validated by load_checkpoint). Missing or NaN-marked
    # columns (e.g. SPY features when SPY was unavailable) fail closed.
    from ml.checkpoint import FeatureSchemaMismatch, select_checkpoint_features  # lazy: imports torch

    feature_cols = list(metadata.feature_columns)
    try:
        X_raw = select_checkpoint_features(features_df.tail(seq_len), feature_cols)
    except FeatureSchemaMismatch as exc:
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

    computed_at = datetime.now(timezone.utc).isoformat()
    logger.info("prediction served: symbol=%s horizon=%d model=%s version_id=%s", symbol, horizon,
                decision.model_name, decision.version_id)

    return {
        "symbol": symbol.upper(),
        "horizon": horizon,
        "predicted_return": round(predicted_return, 6),
        "predicted_direction": predicted_direction,
        "confidence": confidence,
        "model_version": decision.version_id,
        "served_version_id": decision.version_id,
        "governance": decision.public(),
        "computed_at": computed_at,
        "experimental": not promoted,
        "label": EXPERIMENTAL_LABEL,
        "model_status": ml_status_summary(),
    }


METHODOLOGY_URL = "/methodology"


def not_ready(symbol: str, horizon: int, decision: Optional[serving.ServingDecision] = None) -> dict:
    """200 body when no governed model can be served for this horizon."""
    try:
        from app.services.model_status import ml_status_summary
        status_summary = ml_status_summary()
    except Exception:  # noqa: BLE001
        status_summary = None
    if decision is None:
        decision = serving.resolve(None, serving.prediction_model_name(horizon))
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
        "served_version_id": None,
        "governance": decision.public(),
    }


@router.get("/predictions/{symbol}")
def get_prediction(
    symbol: str,
    horizon: int = Query(default=7, description="Forecast horizon in days (7 supported; h=1 deprecated)"),
    db=Depends(_registry_db),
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

    # Which version is live? The registry decides; the artifact's content hash
    # is checked when the file is loaded (_load_model_for_horizon). No governed
    # model: answer at once with a 200 the UI can render (no torch import).
    decision = serving.resolve(db, serving.prediction_model_name(horizon),
                               artifact_dir=DEFAULT_CHECKPOINT_DIR, verify_artifact=False)
    if not decision.servable:
        if decision.status != serving.NO_POINTER:
            logger.error("no governed model for h%d: %s (%s)", horizon, decision.status, decision.reason)
        return not_ready(symbol, horizon, decision)

    cache_key = (symbol, horizon)
    live = (decision.version_id, decision.pointer_revision)
    now = time.monotonic()
    cached = _prediction_cache.get(cache_key)
    if cached is not None and cached["expires_at"] > now and cached.get("version") == live:
        logger.debug("Cache hit for %s h%d", symbol, horizon)
        return cached["result"]

    try:
        result = _run_inference(symbol, horizon, decision)
    except NotServable as exc:
        logger.error("no governed model for h%d: %s (%s)", horizon, exc.decision.status, exc.decision.reason)
        _prediction_cache.pop(cache_key, None)
        return not_ready(symbol, horizon, exc.decision)

    _prediction_cache[cache_key] = {
        "result": result,
        "expires_at": now + _CACHE_TTL_SECONDS,
        "version": live,
    }
    return result
