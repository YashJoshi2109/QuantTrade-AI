"""Checkpoint save/load with model + scaler + config + metrics + feature schema."""

from __future__ import annotations

import logging
import pickle
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import torch

from ml.constants import FEATURE_COLUMNS, DEFAULT_CHECKPOINT_DIR
from ml.model import LSTMPredictor

logger = logging.getLogger(__name__)


class FeatureSchemaMismatch(Exception):
    """Raised when a checkpoint's saved feature schema cannot be served.

    The feature schema is versioned per checkpoint: each checkpoint records the
    exact ``feature_columns`` it was trained on, and inference must compute
    exactly those columns in that order. This is raised when that schema is
    missing, inconsistent with the model/scaler, or contains a column the
    current feature code cannot produce.
    """
    pass


def validate_checkpoint_features(metadata: "CheckpointMetadata", scaler: Any = None) -> list[str]:
    """Return the checkpoint's own feature columns, or raise FeatureSchemaMismatch.

    Checks that the checkpoint carries a saved schema, that its length matches
    the model input size (and the scaler, when it records ``n_features_in_``),
    and that every column is one the current ``compute_features`` produces.
    The current FEATURE_COLUMNS may be a superset: a 24-feature checkpoint stays
    servable after the feature set grows, because inference selects only the
    checkpoint's own columns.
    """
    cols = list(metadata.feature_columns or [])
    if not cols:
        raise FeatureSchemaMismatch(
            "Checkpoint has no saved feature_columns; its feature schema is unknown "
            "and it cannot be served safely."
        )
    if len(set(cols)) != len(cols):
        raise FeatureSchemaMismatch(f"Checkpoint feature_columns contain duplicates: {cols}")
    if metadata.input_size and len(cols) != metadata.input_size:
        raise FeatureSchemaMismatch(
            f"Checkpoint has {len(cols)} feature_columns but model input_size="
            f"{metadata.input_size}"
        )
    n_in = getattr(scaler, "n_features_in_", None)
    if n_in is not None and int(n_in) != len(cols):
        raise FeatureSchemaMismatch(
            f"Checkpoint scaler expects {n_in} features but feature_columns has {len(cols)}"
        )
    unknown = [c for c in cols if c not in FEATURE_COLUMNS]
    if unknown:
        raise FeatureSchemaMismatch(
            f"Checkpoint needs features the current feature code does not produce: {unknown}"
        )
    return cols


def select_checkpoint_features(features_df: Any, feature_columns: list[str]) -> Any:
    """Return ``features_df[feature_columns]`` as a float array, failing closed.

    Raises FeatureSchemaMismatch when a column is missing or any selected value
    is NaN (for example a SPY-relative feature marked unavailable), so callers
    never feed a model a partially-computed or placeholder feature row.
    """
    import numpy as np

    missing = [c for c in feature_columns if c not in features_df.columns]
    if missing:
        raise FeatureSchemaMismatch(f"Features missing columns required by checkpoint: {missing}")
    values = features_df[feature_columns].to_numpy(dtype=float)
    if np.isnan(values).any():
        bad = [c for c in feature_columns if features_df[c].isna().any()]
        raise FeatureSchemaMismatch(f"Features unavailable (NaN) for checkpoint columns: {bad}")
    return values


@dataclass
class CheckpointMetadata:
    model_class: str = "LSTMPredictor"
    input_size: int = 0
    hidden_size: int = 128
    num_layers: int = 3
    dropout: float = 0.2
    num_attention_heads: int = 4
    num_encoder_blocks: int = 2
    feature_columns: list[str] | None = None
    scaler_type: str = "standard"
    target_mode: str = "log_return"
    target_horizon: int = 1
    seq_len: int = 60
    trained_symbols: list[str] | None = None
    train_date: str = ""
    metrics: dict | None = None
    config_hash: str = ""

    def summary(self) -> str:
        lines = [
            f"Model: {self.model_class} (in={self.input_size}, hidden={self.hidden_size}, layers={self.num_layers})",
            f"Horizon: {self.target_horizon}d | Mode: {self.target_mode} | Scaler: {self.scaler_type}",
            f"Trained: {self.train_date} | Symbols: {len(self.trained_symbols or [])}",
            f"Features: {len(self.feature_columns or [])} columns",
        ]
        if self.metrics:
            m = self.metrics
            lines.append(
                f"Metrics: DA={m.get('directional_accuracy', 0):.1%} | "
                f"MAE={m.get('mae', 0):.6f} | IC={m.get('information_coefficient', 0):.3f}"
            )
        return "\n".join(lines)


def save_checkpoint(
    model: torch.nn.Module,
    scaler: Any,
    config: Any,
    metrics: dict,
    path: Path | str,
    calibration: Any = None,
    trained_symbols: list[str] | None = None,
    horizon: int = 1,
    feature_columns: list[str] | None = None,
) -> Path:
    """Save checkpoint: model weights + scaler + metadata + calibration.

    ``feature_columns`` is the exact ordered list the model was trained on.
    It defaults to the current FEATURE_COLUMNS.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    # input_proj exists on the new multi-head attention architecture
    if hasattr(model, "input_proj"):
        _input_size = model.input_proj[0].in_features
    elif hasattr(model, "lstm"):
        _input_size = model.lstm.input_size
    else:
        _input_size = 0

    metadata = CheckpointMetadata(
        input_size=_input_size,
        hidden_size=model.hidden_size if hasattr(model, "hidden_size") else 128,
        num_layers=model.num_layers if hasattr(model, "num_layers") else 3,
        dropout=model.dropout.p if hasattr(model, "dropout") else 0.2,
        num_attention_heads=model.encoder_blocks[0].mha.num_heads if hasattr(model, "encoder_blocks") and model.encoder_blocks else 4,
        num_encoder_blocks=len(model.encoder_blocks) if hasattr(model, "encoder_blocks") else 2,
        feature_columns=list(feature_columns) if feature_columns is not None else list(FEATURE_COLUMNS),
        scaler_type=type(scaler).__name__.lower().replace("scaler", ""),
        target_mode=getattr(config, "target_mode", "log_return"),
        target_horizon=horizon,
        seq_len=getattr(config, "seq_len", 60),
        trained_symbols=trained_symbols,
        train_date=datetime.now(timezone.utc).isoformat(),
        metrics=metrics,
        config_hash=config.config_hash() if hasattr(config, "config_hash") else "",
    )

    checkpoint = {
        "model_state_dict": model.state_dict(),
        "scaler": pickle.dumps(scaler),
        "metadata": asdict(metadata),
        "calibration": pickle.dumps(calibration) if calibration else None,
    }

    torch.save(checkpoint, path)
    logger.info(f"Saved checkpoint: {path} ({path.stat().st_size / 1024:.0f} KB)")
    return path


def load_checkpoint(
    path: Path | str,
    device: str = "cpu",
    strict_features: bool = True,
) -> tuple[LSTMPredictor, Any, CheckpointMetadata, Any]:
    """Load checkpoint and reconstruct model + scaler.

    Returns (model, scaler, metadata, calibration).

    With ``strict_features`` (default), the checkpoint's own saved feature
    schema is validated (see validate_checkpoint_features) and
    FeatureSchemaMismatch is raised if it cannot be served. The schema is NOT
    required to equal the current FEATURE_COLUMNS: callers must compute exactly
    ``metadata.feature_columns`` at inference.
    """
    path = Path(path)
    checkpoint = torch.load(path, map_location=device, weights_only=False)

    meta_dict = checkpoint["metadata"]
    metadata = CheckpointMetadata(**meta_dict)

    # Reconstruct scaler
    scaler = pickle.loads(checkpoint["scaler"])

    # Validate the checkpoint's own feature schema (versioned per checkpoint)
    if strict_features:
        validate_checkpoint_features(metadata, scaler)

    # Reconstruct model — defaults handle pre-architecture-upgrade checkpoints
    model = LSTMPredictor(
        input_size=metadata.input_size,
        hidden_size=metadata.hidden_size,
        num_layers=metadata.num_layers,
        dropout=metadata.dropout,
        num_heads=getattr(metadata, "num_attention_heads", 4),
        num_encoder_blocks=getattr(metadata, "num_encoder_blocks", 2),
    )
    model.load_state_dict(checkpoint["model_state_dict"])
    model.to(device)
    model.eval()

    # Reconstruct calibration
    calibration = None
    if checkpoint.get("calibration"):
        calibration = pickle.loads(checkpoint["calibration"])

    logger.info(f"Loaded checkpoint: {path.name} | {metadata.summary()}")
    return model, scaler, metadata, calibration


def find_latest_checkpoint(
    checkpoint_dir: Path | str = DEFAULT_CHECKPOINT_DIR,
    horizon: int | None = None,
) -> Path | None:
    """Find most recent .pt checkpoint, optionally filtered by horizon."""
    d = Path(checkpoint_dir)
    if not d.exists():
        return None

    pattern = f"*_h{horizon}_*.pt" if horizon is not None else "*.pt"
    files = sorted(d.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def checkpoint_filename(experiment: str, horizon: int) -> str:
    """Generate checkpoint filename with timestamp."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"lstm_{experiment}_h{horizon}_{ts}.pt"
