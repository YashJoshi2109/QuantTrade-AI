"""Training loop — LSTM training with proper validation.

Writes checkpoints and metrics only. It computes no promotion gate, registers
nothing as production and moves no serving pointer: a checkpoint becomes
servable only through the 11-gate framework in ``ml.governance``
(docs/ML_MODEL_GOVERNANCE.md).

Usage:
    python -m ml.train --config configs/train_default.yaml
    python -m ml.train --config configs/train_default.yaml --horizons 1
    python -m ml.train --symbols AAPL MSFT --epochs 20
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
from torch.utils.data import DataLoader

from ml.config import TrainConfig
from ml.constants import DEFAULT_CONFIG_PATH, FEATURE_COLUMNS, SYMBOL_TIERS
from ml.dataset import build_datasets, precompute_features, build_datasets_from_cache, build_datasets_with_metadata
from ml.model import LSTMPredictor
from ml.evaluate import compute_metrics, print_report
from ml.baselines import run_all_baselines, lightgbm_baseline, LightGBMResult
from ml.calibration import build_calibration
from ml.checkpoint import save_checkpoint, checkpoint_filename
from ml.structured_logger import LogContext, StructuredLogger, reset_structured_logger
from ml.metrics import compute_ranking_metrics, compute_composite_score, RankingMetrics

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("ml.train")


# ── Device selection ───────────────────────────────────────────────────

def get_device() -> str:
    """Auto-detect best available device: CUDA > MPS > CPU."""
    num_threads = int(os.environ.get("OMP_NUM_THREADS", "2"))
    torch.set_num_threads(num_threads)
    if hasattr(torch, "set_num_interop_threads"):
        try:
            torch.set_num_interop_threads(max(1, num_threads // 2))
        except RuntimeError:
            pass  # Can't set after parallel work started (multi-horizon training)

    if torch.cuda.is_available():
        return "cuda"
    if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


# ── Hybrid directional loss ────────────────────────────────────────────

class HybridDirectionalLoss(nn.Module):
    """alpha*MSE + (1-alpha)*BCE(sigmoid(pred*scale), direction).

    Optimizes return magnitude (MSE) AND directional accuracy (BCE) jointly.
    scale=20 maps predicted_return of ±0.05 to sigmoid ≈ 0.73/0.27 — enough separation
    for gradient signal without saturating the sigmoid on typical log-return values.
    """

    def __init__(self, alpha: float = 0.6, scale: float = 20.0):
        super().__init__()
        self.alpha = alpha
        self.scale = scale
        self.mse = nn.MSELoss()
        self.bce = nn.BCELoss()

    def forward(self, pred: torch.Tensor, target: torch.Tensor) -> torch.Tensor:
        mse_loss = self.mse(pred, target)
        direction = (target > 0).float()
        # Label smoothing: prevents overconfident directional predictions (reduces val→test overfit)
        direction = direction * 0.9 + 0.05
        pred_prob = torch.sigmoid(pred * self.scale)
        bce_loss = self.bce(pred_prob, direction)
        return self.alpha * mse_loss + (1.0 - self.alpha) * bce_loss


# ── Early stopping ─────────────────────────────────────────────────────

class EarlyStopping:
    """Composite early stopping: 0.50*Spearman_IC + 0.30*DA + 0.20*Precision@10.

    Falls back to raw DA when spearman_ic / precision_at_10 are not passed.

    min_epochs: don't allow early stop until this many epochs have passed.
    Prevents saving near-random epoch-1 weights when val metrics fluctuate high
    before the model has actually learned anything.

    best_da: always tracks raw val DA (backward compat with tests and logging).
    """

    def __init__(
        self,
        patience: int = 10,
        min_delta: float = 1e-4,
        min_epochs: int = 5,
        metric: str = "composite",
        da_weight: float = 0.30,
        ic_weight: float = 0.50,
        prec_weight: float = 0.20,
    ):
        self.patience = patience
        self.min_delta = min_delta
        self.min_epochs = min_epochs
        self.metric = metric
        self.da_weight = da_weight
        self.ic_weight = ic_weight
        self.prec_weight = prec_weight
        self.best_da = -float("inf")     # raw DA at best epoch (logged + tested)
        self._best_score = -float("inf") # composite score used for comparison
        self.counter = 0
        self._epoch = 0
        self.best_state: dict | None = None

    def _score(self, val_da: float, spearman_ic: float, precision_at_10: float) -> float:
        if self.metric == "composite":
            return compute_composite_score(
                val_da, spearman_ic, precision_at_10,
                da_weight=self.da_weight,
                ic_weight=self.ic_weight,
                prec_weight=self.prec_weight,
            )
        elif self.metric == "spearman_ic":
            return float(spearman_ic)
        else:  # directional_accuracy (default fallback)
            return float(val_da)

    def step(
        self,
        val_da: float,
        model: nn.Module,
        spearman_ic: float = 0.0,
        precision_at_10: float = 0.5,
    ) -> bool:
        self._epoch += 1
        score = self._score(val_da, spearman_ic, precision_at_10)
        if score > self._best_score + self.min_delta:
            self._best_score = score
            self.best_da = val_da  # keep raw DA for logging
            self.counter = 0
            self.best_state = {k: v.cpu().clone() for k, v in model.state_dict().items()}
            return False
        if self._epoch <= self.min_epochs:
            return False
        self.counter += 1
        return self.counter >= self.patience

    def restore_best(self, model: nn.Module):
        if self.best_state is not None:
            model.load_state_dict(self.best_state)


# ── Training loop primitives ───────────────────────────────────────────

def train_one_epoch(
    model: nn.Module,
    loader: DataLoader,
    optimizer: torch.optim.Optimizer,
    scheduler: torch.optim.lr_scheduler._LRScheduler | None,
    criterion: nn.Module,
    grad_clip: float,
    device: str,
) -> float:
    model.train()
    total_loss = 0.0
    n_batches = 0
    for x, y in loader:
        x, y = x.to(device), y.to(device).unsqueeze(-1)
        optimizer.zero_grad()
        pred = model(x)
        loss = criterion(pred, y)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), grad_clip)
        optimizer.step()
        if scheduler is not None and isinstance(scheduler, torch.optim.lr_scheduler.OneCycleLR):
            scheduler.step()
        total_loss += float(loss.item())
        n_batches += 1
    return total_loss / max(n_batches, 1)


def evaluate_epoch(
    model: nn.Module,
    loader: DataLoader,
    criterion: nn.Module,
    device: str,
) -> tuple[float, np.ndarray, np.ndarray]:
    """Returns (avg_loss, predictions, actuals)."""
    model.eval()
    total_loss = 0.0
    n_batches = 0
    preds_all, acts_all = [], []
    with torch.no_grad():
        for x, y in loader:
            x = x.to(device)
            y_cpu = y.numpy()
            y_gpu = y.to(device).unsqueeze(-1)
            pred = model(x)
            loss = criterion(pred, y_gpu)
            total_loss += float(loss.item())
            n_batches += 1
            preds_all.append(pred.squeeze(-1).cpu().numpy())
            acts_all.append(y_cpu)
    return (
        total_loss / max(n_batches, 1),
        np.concatenate(preds_all) if preds_all else np.array([]),
        np.concatenate(acts_all) if acts_all else np.array([]),
    )


# ── Full training pipeline ─────────────────────────────────────────────

def train_single_horizon(config: TrainConfig, horizon: int, cached_features=None) -> dict:
    """Train one model for one horizon. Returns metrics dict.

    Args:
        cached_features: PrecomputedFeatures from precompute_features().
            If provided, skips expensive download+feature computation.
    """
    device = get_device()
    symbols = config.resolve_symbols()
    logger.info(f"Training h={horizon} on {len(symbols)} symbols ({symbols[:5]}{'...' if len(symbols) > 5 else ''})")
    logger.info(f"Device: {device}")

    # Build datasets — use cache if available (avoids recomputing features per horizon)
    split_meta: dict = {}
    if cached_features is not None:
        train_ds, val_ds, test_ds, scaler, split_meta = build_datasets_with_metadata(
            cached=cached_features,
            horizon=horizon,
            target_mode=config.target_mode,
            scaler_type=config.scaler_type,
            seq_len=config.seq_len,
            val_days=config.val_days,
            test_days=config.test_days,
            threshold_bps=config.get_threshold_bps(horizon),
            drop_neutral=getattr(config, "drop_neutral_samples", True),
            validation_mode=getattr(config, "validation_mode", "days"),
            train_ratio=getattr(config, "train_ratio", 0.70),
            val_ratio=getattr(config, "val_ratio", 0.15),
            test_ratio=getattr(config, "test_ratio", 0.15),
        )
    else:
        train_ds, val_ds, test_ds, scaler = build_datasets(
            symbols=symbols,
            horizon=horizon,
            target_mode=config.target_mode,
            scaler_type=config.scaler_type,
            seq_len=config.seq_len,
            val_days=config.val_days,
            test_days=config.test_days,
            data_period=config.data_period,
            cache_dir=config.cache_dir,
        )

    if len(train_ds) == 0:
        raise ValueError(f"Empty training dataset for h={horizon}")

    # DataLoaders — use num_workers=2 for CPU prefetching on CI runners
    dl_workers = 2 if device == "cpu" and len(train_ds) > 10000 else 0
    train_loader = DataLoader(train_ds, batch_size=config.batch_size, shuffle=True, num_workers=dl_workers, persistent_workers=dl_workers > 0)
    val_loader = DataLoader(val_ds, batch_size=config.batch_size, shuffle=False, num_workers=dl_workers, persistent_workers=dl_workers > 0)
    test_loader = DataLoader(test_ds, batch_size=config.batch_size, shuffle=False, num_workers=0)

    # Model
    model = LSTMPredictor(
        input_size=len(FEATURE_COLUMNS),
        hidden_size=config.hidden_size,
        num_layers=config.num_layers,
        dropout=config.dropout,
        num_heads=getattr(config, "num_attention_heads", 4),
        num_encoder_blocks=getattr(config, "num_encoder_blocks", 2),
    ).to(device)
    logger.info(f"Model: {sum(p.numel() for p in model.parameters()):,} parameters")

    # torch.compile for CPU op fusion (PyTorch 2.0+, ~10-20% speedup, ~30s compile)
    if hasattr(torch, "compile") and device == "cpu":
        try:
            model = torch.compile(model)
            logger.info("Model compiled with torch.compile()")
        except Exception as e:
            logger.warning(f"torch.compile failed, continuing without: {e}")

    # Loss
    if config.target_mode == "binary_direction":
        criterion = nn.BCEWithLogitsLoss()
    elif getattr(config, "use_hybrid_loss", False):
        criterion = HybridDirectionalLoss(
            alpha=getattr(config, "hybrid_loss_alpha", 0.6),
            scale=getattr(config, "hybrid_loss_scale", 20.0),
        )
    else:
        criterion = nn.MSELoss()

    # Optimizer
    optimizer = torch.optim.AdamW(
        model.parameters(),
        lr=config.learning_rate,
        weight_decay=config.weight_decay,
    )

    # Scheduler
    scheduler: torch.optim.lr_scheduler._LRScheduler | None = None
    if config.lr_scheduler == "one_cycle":
        scheduler = torch.optim.lr_scheduler.OneCycleLR(
            optimizer,
            max_lr=config.learning_rate,
            total_steps=config.epochs * max(len(train_loader), 1),
            pct_start=0.3,
        )
    elif config.lr_scheduler == "cosine":
        scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=config.epochs)
    elif config.lr_scheduler == "reduce_on_plateau":
        scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(
            optimizer, mode="min", patience=5, factor=0.5
        )

    early_stopper = EarlyStopping(
        patience=config.early_stopping_patience,
        min_epochs=min(
            getattr(config, "early_stopping_min_epochs", 5),
            max(1, config.epochs // 3),
        ),
        metric=getattr(config, "early_stopping_metric", "composite"),
        da_weight=getattr(config, "composite_da_weight", 0.30),
        ic_weight=getattr(config, "composite_ic_weight", 0.50),
        prec_weight=getattr(config, "composite_precision_weight", 0.20),
    )

    val_raw = split_meta.get("val_raw_targets")
    val_dates = split_meta.get("val_dates")

    # Training loop
    for epoch in range(1, config.epochs + 1):
        train_loss = train_one_epoch(
            model, train_loader, optimizer, scheduler, criterion,
            config.grad_clip_norm, device,
        )
        val_loss, val_preds, val_acts = evaluate_epoch(model, val_loader, criterion, device)

        # Step plateau scheduler on val loss
        if isinstance(scheduler, torch.optim.lr_scheduler.ReduceLROnPlateau):
            scheduler.step(val_loss)
        elif isinstance(scheduler, torch.optim.lr_scheduler.CosineAnnealingLR):
            scheduler.step()

        # Ranking metrics against raw log-returns (more meaningful for signal quality)
        eval_acts = val_raw if (val_raw is not None and len(val_raw) == len(val_preds)) else val_acts
        val_metrics = compute_metrics(val_preds, eval_acts, config.transaction_cost_bps)
        val_ranking = compute_ranking_metrics(val_preds, eval_acts, dates=val_dates)
        composite = compute_composite_score(
            val_metrics.directional_accuracy,
            val_ranking.spearman_ic,
            val_ranking.precision_at_10,
            da_weight=getattr(config, "composite_da_weight", 0.30),
            ic_weight=getattr(config, "composite_ic_weight", 0.50),
            prec_weight=getattr(config, "composite_precision_weight", 0.20),
        )
        lr_now = optimizer.param_groups[0]["lr"]
        logger.info(
            f"[h={horizon}] Epoch {epoch:3d}/{config.epochs} | "
            f"train={train_loss:.6f} val={val_loss:.6f} | "
            f"DA={val_metrics.directional_accuracy:.1%} "
            f"IC={val_ranking.spearman_ic:.3f} "
            f"ICIR={val_ranking.icir:.3f} "
            f"P@10={val_ranking.precision_at_10:.2f} | "
            f"composite={composite:.4f} | "
            f"lr={lr_now:.2e}"
        )

        if early_stopper.step(
            val_metrics.directional_accuracy, model,
            spearman_ic=val_ranking.spearman_ic,
            precision_at_10=val_ranking.precision_at_10,
        ):
            logger.info(
                f"Early stopping at epoch {epoch} "
                f"(best val DA={early_stopper.best_da:.1%}, composite={early_stopper._best_score:.4f})"
            )
            break

    # Restore best weights
    early_stopper.restore_best(model)

    # Final evaluation on val + test
    _, val_preds, val_acts = evaluate_epoch(model, val_loader, criterion, device)
    _, test_preds, test_acts = evaluate_epoch(model, test_loader, criterion, device)

    test_raw = split_meta.get("test_raw_targets")
    test_dates = split_meta.get("test_dates")
    val_eval_acts = val_raw if (val_raw is not None and len(val_raw) == len(val_preds)) else val_acts
    test_eval_acts = test_raw if (test_raw is not None and len(test_raw) == len(test_preds)) else test_acts

    val_metrics = compute_metrics(val_preds, val_eval_acts, config.transaction_cost_bps)
    test_metrics = compute_metrics(test_preds, test_eval_acts, config.transaction_cost_bps)
    val_ranking = compute_ranking_metrics(val_preds, val_eval_acts, dates=val_dates)
    test_ranking = compute_ranking_metrics(test_preds, test_eval_acts, dates=test_dates)

    print_report(val_metrics, f"h={horizon} Validation")
    print_report(test_metrics, f"h={horizon} Test")
    logger.info(
        f"[h={horizon}] Val  ranking: "
        f"spearman_ic={val_ranking.spearman_ic:.4f} "
        f"icir={val_ranking.icir:.4f} "
        f"P@10={val_ranking.precision_at_10:.3f} "
        f"spread={val_ranking.top_bottom_spread:.6f}"
    )
    logger.info(
        f"[h={horizon}] Test ranking: "
        f"spearman_ic={test_ranking.spearman_ic:.4f} "
        f"icir={test_ranking.icir:.4f} "
        f"P@10={test_ranking.precision_at_10:.3f} "
        f"spread={test_ranking.top_bottom_spread:.6f}"
    )

    # Baselines
    logger.info("Running baselines for comparison...")
    baselines = run_all_baselines(train_ds, test_ds, config.transaction_cost_bps)
    for name, m in baselines.items():
        logger.info(
            f"  {name:20s}: DA={m.directional_accuracy:.1%} "
            f"IC={m.information_coefficient:.3f} "
            f"Sharpe={m.hypothetical_sharpe:.2f}"
        )

    # LightGBM baseline (Phase 2 — config-gated)
    lgbm_result: LightGBMResult | None = None
    lgbm_val_metrics = None
    lgbm_test_metrics = None
    lgbm_val_ranking: RankingMetrics | None = None
    lgbm_test_ranking: RankingMetrics | None = None

    if getattr(config, "use_lightgbm_baseline", False):
        try:
            logger.info(f"[h={horizon}] Running LightGBM baseline...")
            lgbm_result = lightgbm_baseline(
                train_ds, val_ds, test_ds,
                feature_names=list(FEATURE_COLUMNS),
                n_estimators=getattr(config, "lgbm_n_estimators", 300),
                max_depth=getattr(config, "lgbm_max_depth", 6),
                learning_rate=getattr(config, "lgbm_learning_rate", 0.05),
                num_leaves=getattr(config, "lgbm_num_leaves", 31),
                max_train=getattr(config, "lgbm_max_train_samples", 200_000),
            )
            if len(lgbm_result.test_preds) > 0:
                # Align to LSTM eval actuals (same windowed length)
                n_val = len(lgbm_result.val_preds)
                n_test = len(lgbm_result.test_preds)
                lgbm_val_metrics = compute_metrics(
                    lgbm_result.val_preds, val_eval_acts[:n_val], config.transaction_cost_bps
                )
                lgbm_test_metrics = compute_metrics(
                    lgbm_result.test_preds, test_eval_acts[:n_test], config.transaction_cost_bps
                )
                _vd = val_dates[:n_val] if val_dates is not None and len(val_dates) >= n_val else None
                _td = test_dates[:n_test] if test_dates is not None and len(test_dates) >= n_test else None
                lgbm_val_ranking = compute_ranking_metrics(
                    lgbm_result.val_preds, val_eval_acts[:n_val], dates=_vd
                )
                lgbm_test_ranking = compute_ranking_metrics(
                    lgbm_result.test_preds, test_eval_acts[:n_test], dates=_td
                )
                logger.info(
                    f"[h={horizon}] LightGBM — "
                    f"val DA={lgbm_val_metrics.directional_accuracy:.1%} "
                    f"test DA={lgbm_test_metrics.directional_accuracy:.1%} | "
                    f"test IC={lgbm_test_ranking.spearman_ic:.4f} "
                    f"ICIR={lgbm_test_ranking.icir:.4f} "
                    f"P@10={lgbm_test_ranking.precision_at_10:.3f}"
                )
        except Exception as exc:
            logger.warning(f"[h={horizon}] LightGBM baseline failed (non-fatal): {exc}")

    # Build calibration from val predictions
    calibration = build_calibration(val_preds, val_acts, n_bins=10)

    # Save checkpoint
    ckpt_path = Path(config.checkpoint_dir) / checkpoint_filename(config.experiment_name, horizon)
    save_checkpoint(
        model=model,
        scaler=scaler,
        config=config,
        metrics=test_metrics.to_dict(),
        path=ckpt_path,
        calibration=calibration,
        trained_symbols=symbols,
        horizon=horizon,
        feature_columns=list(FEATURE_COLUMNS),
    )

    # Save training artifacts (non-fatal)
    _save_training_artifacts(
        ckpt_path=ckpt_path,
        horizon=horizon,
        val_preds=val_preds,
        val_acts=val_eval_acts,
        test_preds=test_preds,
        test_acts=test_eval_acts,
        val_metrics=val_metrics,
        test_metrics=test_metrics,
        val_ranking=val_ranking,
        test_ranking=test_ranking,
        baselines=baselines,
        split_meta=split_meta,
        lgbm_result=lgbm_result,
        lgbm_val_metrics=lgbm_val_metrics,
        lgbm_test_metrics=lgbm_test_metrics,
        lgbm_val_ranking=lgbm_val_ranking,
        lgbm_test_ranking=lgbm_test_ranking,
    )

    return {
        "horizon": horizon,
        "val_metrics": val_metrics.to_dict(),
        "test_metrics": test_metrics.to_dict(),
        "val_ranking": val_ranking.to_dict(),
        "test_ranking": test_ranking.to_dict(),
        "baselines": {k: v.to_dict() for k, v in baselines.items()},
        "checkpoint_path": str(ckpt_path),
    }


def _save_training_artifacts(
    ckpt_path: Path,
    horizon: int,
    val_preds: np.ndarray,
    val_acts: np.ndarray,
    test_preds: np.ndarray,
    test_acts: np.ndarray,
    val_metrics,
    test_metrics,
    val_ranking: RankingMetrics,
    test_ranking: RankingMetrics,
    baselines: dict,
    split_meta: dict,
    lgbm_result: "LightGBMResult | None" = None,
    lgbm_val_metrics=None,
    lgbm_test_metrics=None,
    lgbm_val_ranking: "RankingMetrics | None" = None,
    lgbm_test_ranking: "RankingMetrics | None" = None,
) -> None:
    """Save training artifacts alongside checkpoint. Non-fatal — never aborts training."""
    import csv
    import json as _json

    artifact_dir = ckpt_path.parent / "artifacts" / f"h{horizon}"
    try:
        artifact_dir.mkdir(parents=True, exist_ok=True)

        # metrics.json
        metrics_payload: dict = {
            "horizon": horizon,
            "val": {**val_metrics.to_dict(), "ranking": val_ranking.to_dict()},
            "test": {**test_metrics.to_dict(), "ranking": test_ranking.to_dict()},
            "baselines": {k: v.to_dict() for k, v in baselines.items()},
        }
        if lgbm_test_metrics is not None and lgbm_test_ranking is not None:
            metrics_payload["lgbm"] = {
                "val": {**lgbm_val_metrics.to_dict(), "ranking": lgbm_val_ranking.to_dict()},
                "test": {**lgbm_test_metrics.to_dict(), "ranking": lgbm_test_ranking.to_dict()},
                "n_train": lgbm_result.n_train if lgbm_result else 0,
                "n_features": lgbm_result.n_features if lgbm_result else 0,
            }
        (artifact_dir / "metrics.json").write_text(_json.dumps(metrics_payload, indent=2, default=str))

        # split_summary.json
        if split_meta.get("split_summary"):
            (artifact_dir / "split_summary.json").write_text(
                _json.dumps(split_meta["split_summary"], indent=2, default=str)
            )

        # validation_predictions.csv
        _write_predictions_csv(artifact_dir / "validation_predictions.csv", val_preds, val_acts)
        # test_predictions.csv
        _write_predictions_csv(artifact_dir / "test_predictions.csv", test_preds, test_acts)

        # signal_report.md
        _write_signal_report(artifact_dir / "signal_report.md", horizon, test_metrics, test_ranking, baselines)

        # LightGBM-specific artifacts
        if lgbm_result is not None and lgbm_result.feature_importance:
            (artifact_dir / "feature_importance.json").write_text(
                _json.dumps(lgbm_result.feature_importance, indent=2)
            )
        if lgbm_test_metrics is not None and lgbm_test_ranking is not None:
            _write_model_comparison(
                artifact_dir / "model_comparison.md",
                horizon,
                val_metrics, test_metrics, val_ranking, test_ranking,
                lgbm_val_metrics, lgbm_test_metrics, lgbm_val_ranking, lgbm_test_ranking,
                baselines,
                lgbm_result.feature_importance if lgbm_result else {},
            )

        logger.info("Artifacts saved to %s", artifact_dir)
    except Exception as exc:
        logger.warning("Artifact save failed (non-fatal): %s", exc)


def _write_predictions_csv(path: Path, preds: np.ndarray, acts: np.ndarray) -> None:
    import csv
    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["predicted_return", "actual_return", "correct_direction"])
        for p, a in zip(preds.flatten(), acts.flatten()):
            correct = int(np.sign(p) == np.sign(a)) if a != 0 else ""
            writer.writerow([f"{p:.8f}", f"{a:.8f}", correct])


def _write_signal_report(
    path: Path,
    horizon: int,
    test_metrics,
    test_ranking: RankingMetrics,
    baselines: dict,
) -> None:
    lines = [
        f"# Signal Report — h={horizon}",
        "",
        "## Test Metrics",
        f"| Metric | Value |",
        f"|--------|-------|",
        f"| Directional Accuracy | {test_metrics.directional_accuracy:.1%} |",
        f"| Spearman IC          | {test_ranking.spearman_ic:.4f} |",
        f"| ICIR                 | {test_ranking.icir:.4f} |",
        f"| Precision@5          | {test_ranking.precision_at_5:.3f} |",
        f"| Precision@10         | {test_ranking.precision_at_10:.3f} |",
        f"| Precision@20         | {test_ranking.precision_at_20:.3f} |",
        f"| Top-Decile Return    | {test_ranking.top_decile_return:.6f} |",
        f"| Bottom-Decile Return | {test_ranking.bottom_decile_return:.6f} |",
        f"| Top-Bottom Spread    | {test_ranking.top_bottom_spread:.6f} |",
        f"| Hypothetical Sharpe  | {test_metrics.hypothetical_sharpe:.3f} |",
        f"| N Samples            | {test_ranking.n_samples} |",
        "",
        "## Baseline Comparison",
        "| Baseline | DA | IC | Sharpe |",
        "|----------|----|----|--------|",
    ]
    for name, m in baselines.items():
        lines.append(
            f"| {name} | {m.directional_accuracy:.1%} | "
            f"{m.information_coefficient:.3f} | {m.hypothetical_sharpe:.2f} |"
        )
    path.write_text("\n".join(lines) + "\n")


def _write_model_comparison(
    path: Path,
    horizon: int,
    val_metrics, test_metrics,
    val_ranking: RankingMetrics, test_ranking: RankingMetrics,
    lgbm_val_metrics, lgbm_test_metrics,
    lgbm_val_ranking: RankingMetrics, lgbm_test_ranking: RankingMetrics,
    baselines: dict,
    feature_importance: dict,
) -> None:
    import datetime

    def _row(name, tm, tr):
        return (
            f"| {name:<22} | {tm.directional_accuracy:.1%} | "
            f"{tr.spearman_ic:+.4f} | {tr.icir:+.4f} | "
            f"{tr.precision_at_5:.3f} | {tr.precision_at_10:.3f} | {tr.precision_at_20:.3f} | "
            f"{tr.top_bottom_spread:+.6f} | {tm.hypothetical_sharpe:+.3f} |"
        )

    def _baseline_row(name, m):
        return (
            f"| {name:<22} | {m.directional_accuracy:.1%} | "
            f"{m.information_coefficient:+.4f} | {'—':^8} | "
            f"{'—':^5} | {'—':^5} | {'—':^5} | {'—':^11} | {m.hypothetical_sharpe:+.3f} |"
        )

    header = (
        "| Model                  | DA     | Spearman IC | ICIR     "
        "| P@5   | P@10  | P@20  | Spread      | Sharpe  |"
    )
    sep = "|" + "|".join(["-" * w for w in [24, 8, 13, 10, 7, 7, 7, 13, 9]]) + "|"

    lines = [
        f"# Model Comparison — h={horizon}",
        "",
        "## Test Metrics",
        "",
        header, sep,
        _row("LSTM+Transformer", test_metrics, test_ranking),
        _row("LightGBM", lgbm_test_metrics, lgbm_test_ranking),
    ]
    for name, m in baselines.items():
        lines.append(_baseline_row(name, m))

    lines += [
        "",
        "## Validation Metrics",
        "",
        header, sep,
        _row("LSTM+Transformer", val_metrics, val_ranking),
        _row("LightGBM", lgbm_val_metrics, lgbm_val_ranking),
        "",
    ]

    if feature_importance:
        lines += [
            "## LightGBM Feature Importance (Top 20, by Gain)",
            "",
            "| Rank | Feature | Importance |",
            "|------|---------|------------|",
        ]
        for rank, (feat, imp) in enumerate(list(feature_importance.items())[:20], 1):
            lines.append(f"| {rank:4d} | {feat:<30} | {imp:>10.1f} |")

    lines += ["", f"---", f"*Phase 2 — {datetime.date.today()}*", ""]
    path.write_text("\n".join(lines))


def train(config: TrainConfig) -> list[dict]:
    """Train models for all horizons in config.

    Precomputes features ONCE then reuses across all horizons.
    This avoids 3× redundant download + feature computation.
    """
    # Initialize structured logging context from environment
    slog = reset_structured_logger(LogContext(
        run_id=os.environ.get("ML_RUN_ID", ""),
        shard_name=os.environ.get("ML_SHARD_NAME", ""),
        trigger_source=os.environ.get("ML_TRIGGER_SOURCE", "cli"),
    ))

    symbols = config.resolve_symbols()

    with slog.timed("feature_precompute") as feat_metrics:
        logger.info(f"Precomputing features for {len(symbols)} symbols (one-time)...")
        cached = precompute_features(
            symbols=symbols,
            data_period=config.data_period,
            cache_dir=config.cache_dir,
        )
        feat_metrics["symbols_requested"] = len(symbols)
        feat_metrics["symbols_valid"] = len(cached.symbols)
        logger.info(f"Feature precomputation complete: {len(cached.symbols)} symbols ready")
        config._symbol_count_trained = len(cached.symbols)

    if len(cached.symbols) == 0:
        logger.error(
            f"Feature precomputation returned 0 valid symbols out of {len(symbols)} requested. "
            f"This usually means yfinance is rate-limited or down. "
            f"Cached data will be used on next run if available."
        )
        slog.error("feature_precompute", "data", f"0/{len(symbols)} symbols had valid data")
        return [{"horizon": h, "error": "No valid symbols after feature precomputation"} for h in config.horizons]

    results = []
    for h in config.horizons:
        try:
            with slog.timed("train_horizon", horizon=h) as h_metrics:
                result = train_single_horizon(config, h, cached_features=cached)
                if "test_metrics" in result:
                    h_metrics["directional_accuracy"] = result["test_metrics"].get("directional_accuracy", 0)
                    h_metrics["information_coefficient"] = result["test_metrics"].get("information_coefficient", 0)
                if "test_ranking" in result:
                    h_metrics["spearman_ic"] = result["test_ranking"].get("spearman_ic", 0)
                    h_metrics["precision_at_10"] = result["test_ranking"].get("precision_at_10", 0)
                results.append(result)
        except Exception as e:
            logger.exception(f"Training failed for h={h}: {e}")
            results.append({"horizon": h, "error": str(e)})

    # Log final summary
    successes = sum(1 for r in results if "error" not in r)
    slog.info("train_summary", "completed", metrics={
        "horizons_total": len(config.horizons),
        "horizons_success": successes,
        "horizons_failed": len(config.horizons) - successes,
        "symbols_trained": len(cached.symbols),
    })

    # Upload artifacts to S3 if credentials are available
    _upload_artifacts_to_s3(results, config, slog)

    return results


def _upload_artifacts_to_s3(results: list[dict], config: TrainConfig, slog: StructuredLogger):
    """Upload checkpoints and metrics to S3 after training. Best-effort — never fails the run."""
    run_id = os.environ.get("ML_RUN_ID", "")
    shard_name = os.environ.get("ML_SHARD_NAME", "local")

    # Skip if no AWS credentials configured
    has_creds = any(os.environ.get(k) for k in ("AWS_ACCESS_KEY_ID", "ML_S3_ACCESS_KEY", "S3_ACCESS_KEY"))
    if not has_creds:
        logger.info("S3 upload skipped — no AWS credentials configured")
        return

    try:
        from ml.s3_artifacts import upload_checkpoint as s3_upload_ckpt, upload_metrics, upload_shard_summary
    except ImportError:
        logger.warning("S3 upload skipped — boto3 not installed")
        return

    uploaded = 0
    for r in results:
        if "error" in r or "checkpoint_path" not in r:
            continue
        horizon = r["horizon"]
        ckpt_path = Path(r["checkpoint_path"])
        try:
            # Upload checkpoint
            if ckpt_path.exists():
                s3_upload_ckpt(ckpt_path, run_id, shard_name, config.symbol_tier or "manual", horizon)
                uploaded += 1
            # Upload metrics
            if "test_metrics" in r:
                upload_metrics(r["test_metrics"], run_id, shard_name, config.symbol_tier or "manual", horizon)
        except Exception as e:
            logger.warning(f"S3 upload failed for h={horizon}: {e}")

    # Upload shard summary
    if uploaded > 0:
        try:
            summary = {
                "run_id": run_id,
                "shard_name": shard_name,
                "symbol_tier": config.symbol_tier,
                "symbols_trained": len(config.resolve_symbols()),
                "horizons": [r.get("horizon") for r in results],
                "successes": sum(1 for r in results if "error" not in r),
                "failures": sum(1 for r in results if "error" in r),
            }
            upload_shard_summary(summary, run_id, shard_name)
        except Exception as e:
            logger.warning(f"S3 shard summary upload failed: {e}")

    slog.info("s3_upload", "completed" if uploaded > 0 else "skipped", metrics={"artifacts_uploaded": uploaded})


def _write_train_summary(
    results: list,
    config,
    run_id: str,
    shard_name: str,
    output_dir=None,
) -> None:
    """Write training results to train_summary.json for the CI callback step. Non-fatal."""
    import json
    from pathlib import Path

    if output_dir is None:
        output_dir = Path(__file__).parent  # backend/ml/

    summary = {
        "run_id": run_id,
        "shard_name": shard_name,
        "symbol_tier": getattr(config, "symbol_tier", None),
        "symbol_count": getattr(config, "_symbol_count_trained", None) or len(config.resolve_symbols()),
        "results": [
            {
                "horizon": r["horizon"],
                "test_metrics": r.get("test_metrics", {}),
                "val_metrics": r.get("val_metrics", {}),
                "status": "failed" if "error" in r else "completed",
                "error": r.get("error"),
            }
            for r in results
        ],
    }
    try:
        out_path = Path(output_dir) / "train_summary.json"
        out_path.write_text(json.dumps(summary, default=str))
        logger.info("Wrote train summary to %s (%d horizons)", out_path, len(results))
    except Exception as e:
        logger.warning("Failed to write train_summary.json: %s", e)


# ── CLI ────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Train LSTM predictors")
    parser.add_argument("--config", type=str, default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--symbols", nargs="+", default=None, help="Override symbols (actual tickers like AAPL MSFT)")
    parser.add_argument("--symbol-tier", type=str, default=None, help="Symbol tier: tier_1 | tier_2 | tier_3 | all")
    parser.add_argument("--horizons", type=int, nargs="+", default=None, help="Override horizons")
    parser.add_argument("--epochs", type=int, default=None, help="Override epochs")
    parser.add_argument("--experiment", type=str, default=None, help="Override experiment name")
    args = parser.parse_args()

    config_path = Path(args.config)
    if config_path.exists():
        config = TrainConfig.from_yaml(config_path)
        logger.info(f"Loaded config: {config_path}")
    else:
        logger.warning(f"Config not found, using defaults: {config_path}")
        config = TrainConfig()

    # CLI overrides
    if args.symbols:
        config.symbols = args.symbols
    if args.symbol_tier:
        config.symbol_tier = args.symbol_tier
        config.symbols = []  # clear explicit symbols so tier is used
    if args.horizons:
        config.horizons = args.horizons
    if args.epochs:
        config.epochs = args.epochs
    if args.experiment:
        config.experiment_name = args.experiment

    logger.info(f"Config hash: {config.config_hash()}")
    logger.info(f"Horizons: {config.horizons}")

    resolved = config.resolve_symbols()
    if not resolved:
        logger.error(f"No symbols resolved for tier '{config.symbol_tier}'. Available tiers: {list(SYMBOL_TIERS.keys())}")
        sys.exit(1)

    logger.info(f"Symbol tier: {config.symbol_tier}")
    logger.info(f"Training on {len(resolved)} symbols ({resolved[:10]}{'...' if len(resolved) > 10 else ''})")

    results = train(config)

    # Summary
    print("\n" + "=" * 50)
    print("  TRAINING SUMMARY")
    print("=" * 50)
    for r in results:
        if "error" in r:
            print(f"  h={r['horizon']}: FAILED — {r['error']}")
        else:
            m = r["test_metrics"]
            rk = r.get("test_ranking", {})
            print(
                f"  h={r['horizon']}: "
                f"DA={m['directional_accuracy']:.1%} "
                f"IC={rk.get('spearman_ic', m.get('information_coefficient', 0)):.3f} "
                f"ICIR={rk.get('icir', 0):.3f} "
                f"P@10={rk.get('precision_at_10', 0):.3f} "
                f"spread={rk.get('top_bottom_spread', 0):.6f} "
                f"Sharpe={m['hypothetical_sharpe']:.2f} "
                f"-> {Path(r['checkpoint_path']).name}"
            )
    print("=" * 50)

    # Write summary JSON for CI callback step (non-fatal)
    _run_id = os.environ.get("ML_RUN_ID", "")
    _shard_name = os.environ.get("ML_SHARD_NAME", "local")
    _write_train_summary(results, config, _run_id, _shard_name)

    # Exit non-zero if all horizons failed
    if all("error" in r for r in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
