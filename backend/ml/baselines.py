"""Baseline models for comparison against LSTM.

All baselines accept flattened feature windows and return predictions.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
from sklearn.linear_model import LinearRegression

from ml.evaluate import EvalMetrics, compute_metrics
from ml.constants import LOG_RETURN_COL

logger = logging.getLogger(__name__)


@dataclass
class LightGBMResult:
    """Predictions and feature importance from the LightGBM baseline."""
    val_preds: np.ndarray
    test_preds: np.ndarray
    feature_importance: dict[str, float] = field(default_factory=dict)
    n_train: int = 0
    n_features: int = 0


def _flatten_windows(dataset, max_samples: int = 50000) -> tuple[np.ndarray, np.ndarray]:
    """Extract flattened feature windows and targets from a StockDataset."""
    n = min(len(dataset), max_samples)
    X_list, y_list = [], []
    for i in range(n):
        x, y = dataset[i]
        X_list.append(x.numpy().flatten())
        y_list.append(y.item())
    return np.array(X_list), np.array(y_list)


SAMPLE_SEED = 42


def _sample_indices(n_total: int, max_samples: int, seed: int = SAMPLE_SEED) -> np.ndarray:
    """Indices to use when capping a dataset at *max_samples*.

    Returns all indices when the dataset fits. Otherwise draws *max_samples*
    indices uniformly without replacement across the WHOLE dataset with a
    fixed seed, sorted to keep time order. Training sets are built by
    concatenating symbols, so taking a contiguous prefix would only ever
    see the first symbols of a large universe.
    """
    if n_total <= max_samples:
        return np.arange(n_total)
    rng = np.random.default_rng(seed)
    return np.sort(rng.choice(n_total, size=max_samples, replace=False))


def _last_bar(dataset, max_samples: int, seed: int = SAMPLE_SEED) -> tuple[np.ndarray, np.ndarray]:
    """Extract last-bar features and targets. Feature space = n_features (not seq_len * n_features).

    When ``len(dataset) > max_samples`` the rows are sampled evenly across the
    dataset with a fixed seed (see _sample_indices), not taken as a prefix.

    Returns float64 arrays — required for LightGBM on Python 3.14 (float32 triggers a crash
    in lgb.Dataset.__init_from_np2d with that Python/LightGBM combination).
    """
    X, y = [], []
    for i in _sample_indices(len(dataset), max_samples, seed):
        x, label = dataset[int(i)]
        X.append(x.numpy()[-1])
        y.append(label.item())
    return np.array(X, dtype=np.float64), np.array(y, dtype=np.float64)


def make_lgbm_regressor(
    n_estimators: int = 300,
    max_depth: int = 6,
    learning_rate: float = 0.05,
    num_leaves: int = 31,
    **overrides,
):
    """Shared LGBMRegressor configuration for every LightGBM model in ml/.

    ``subsample`` only takes effect with ``subsample_freq > 0``; it is set to 1
    so row bagging actually happens every iteration.
    """
    import lightgbm as lgb

    params = dict(
        n_estimators=n_estimators,
        max_depth=max_depth,
        learning_rate=learning_rate,
        num_leaves=num_leaves,
        subsample=0.8,
        subsample_freq=1,
        colsample_bytree=0.8,
        reg_alpha=0.1,
        reg_lambda=0.1,
        min_child_samples=20,
        importance_type="gain",
        random_state=42,
        verbose=-1,
        n_jobs=1,  # avoid dual-OpenMP crash (torch libomp vs system libomp)
    )
    params.update(overrides)
    return lgb.LGBMRegressor(**params)


def persistence_baseline(actuals: np.ndarray) -> np.ndarray:
    """Predict no change (return 0). Simplest possible baseline."""
    return np.zeros_like(actuals)


def always_up_baseline(n: int, return_magnitude: float = 0.001) -> np.ndarray:
    """Always predict a small positive return — naive bull market assumption."""
    return np.full(n, return_magnitude)


def prev_day_sign_baseline(dataset) -> np.ndarray:
    """Predict same direction as previous day's log return (momentum)."""
    preds = []
    for i in range(len(dataset)):
        x, _ = dataset[i]
        prev_return = float(x.numpy()[-1, LOG_RETURN_COL])
        preds.append(prev_return)
    return np.array(preds)


def five_day_momentum_baseline(dataset) -> np.ndarray:
    """Predict mean of last 5 days' log returns (short-term momentum)."""
    return momentum_baseline(dataset, lookback=5)


def momentum_baseline(dataset, lookback: int = 10) -> np.ndarray:
    """Predict continuation of recent trend (mean of last `lookback` returns)."""
    preds = []
    for i in range(len(dataset)):
        x, _ = dataset[i]
        returns = x.numpy()[-lookback:, LOG_RETURN_COL]
        preds.append(float(np.mean(returns)))
    return np.array(preds)


def linear_regression_baseline(
    train_dataset, test_dataset, max_train: int = 5000
) -> np.ndarray:
    """sklearn LinearRegression on last-bar features."""
    X_train, y_train = _last_bar(train_dataset, max_train)
    X_test, _ = _last_bar(test_dataset, len(test_dataset))
    model = LinearRegression()
    model.fit(X_train, y_train)
    return model.predict(X_test)


def xgboost_baseline(
    train_dataset, test_dataset, max_train: int = 5000
) -> np.ndarray:
    """XGBoost regressor on flattened feature windows.

    Uses LAST-BAR features only (not full flattened window) to avoid
    memory/segfault issues with large sequences. max_train kept low for speed.
    """
    try:
        from xgboost import XGBRegressor
    except ImportError:
        logger.warning("XGBoost not installed, skipping baseline")
        return np.array([])

    # Use only the last bar of each window (much smaller feature space)
    X_train, y_train = _last_bar(train_dataset, max_train)
    X_test, _ = _last_bar(test_dataset, len(test_dataset))

    model = XGBRegressor(
        n_estimators=100,
        max_depth=5,
        learning_rate=0.1,
        subsample=0.8,
        colsample_bytree=0.8,
        random_state=42,
        verbosity=0,
        n_jobs=1,
    )
    model.fit(X_train, y_train)
    return model.predict(X_test)


def lightgbm_baseline(
    train_dataset,
    val_dataset,
    test_dataset,
    feature_names: list[str] | None = None,
    n_estimators: int = 300,
    max_depth: int = 6,
    learning_rate: float = 0.05,
    num_leaves: int = 31,
    max_train: int = 200_000,
) -> LightGBMResult:
    """LightGBM regressor baseline on last-bar features.

    Uses only the last bar of each sliding window (n_features, not seq_len×n_features)
    so the feature space is identical to FEATURE_COLUMNS.  Fitted on train only;
    predicts val and test for apples-to-apples comparison with the neural model.
    If the train set exceeds ``max_train`` windows, a fixed-seed sample spread
    across the whole set (all symbols) is used.
    """
    try:
        import lightgbm  # noqa: F401
    except ImportError:
        logger.warning("lightgbm not installed — skipping LightGBM baseline")
        empty = np.array([], dtype=np.float32)
        return LightGBMResult(val_preds=empty, test_preds=empty)

    X_train, y_train = _last_bar(train_dataset, max_train)
    X_val, _ = _last_bar(val_dataset, len(val_dataset))
    X_test, _ = _last_bar(test_dataset, len(test_dataset))

    names = feature_names or [f"f{i}" for i in range(X_train.shape[1])]

    model = make_lgbm_regressor(
        n_estimators=n_estimators,
        max_depth=max_depth,
        learning_rate=learning_rate,
        num_leaves=num_leaves,
    )
    model.fit(X_train, y_train, feature_name=names)

    importance = dict(sorted(
        zip(names, model.feature_importances_.tolist()),
        key=lambda kv: -kv[1],
    ))

    logger.info(
        f"LightGBM trained: {len(X_train)} samples, {X_train.shape[1]} features, "
        f"top feature: {next(iter(importance))}"
    )

    return LightGBMResult(
        val_preds=model.predict(X_val).astype(np.float32),
        test_preds=model.predict(X_test).astype(np.float32),
        feature_importance=importance,
        n_train=len(X_train),
        n_features=X_train.shape[1],
    )


def run_all_baselines(
    train_dataset, test_dataset, transaction_cost_bps: float = 10.0,
    include_xgboost: bool = False,
) -> dict[str, EvalMetrics]:
    """Run all baselines and return metrics dict for comparison.

    XGBoost is disabled by default due to Python 3.14 stability issues.
    Enable via include_xgboost=True.
    """
    results: dict[str, EvalMetrics] = {}

    # Get test actuals
    _, test_actuals = _flatten_windows(test_dataset, max_samples=len(test_dataset))
    n = len(test_actuals)

    # Persistence
    preds = persistence_baseline(test_actuals)
    results["persistence"] = compute_metrics(preds, test_actuals, transaction_cost_bps)
    logger.info(f"Persistence:      DA={results['persistence'].directional_accuracy:.1%}")

    # Always-up
    try:
        preds = always_up_baseline(n)
        results["always_up"] = compute_metrics(preds, test_actuals, transaction_cost_bps)
        logger.info(f"Always-up:        DA={results['always_up'].directional_accuracy:.1%}")
    except Exception as e:
        logger.warning(f"Always-up baseline failed: {e}")

    # Previous-day sign
    try:
        preds = prev_day_sign_baseline(test_dataset)
        results["prev_day_sign"] = compute_metrics(preds, test_actuals[:len(preds)], transaction_cost_bps)
        logger.info(f"Prev-day sign:    DA={results['prev_day_sign'].directional_accuracy:.1%}")
    except Exception as e:
        logger.warning(f"Prev-day sign baseline failed: {e}")

    # 5-day momentum
    try:
        preds = five_day_momentum_baseline(test_dataset)
        results["momentum_5d"] = compute_metrics(preds, test_actuals[:len(preds)], transaction_cost_bps)
        logger.info(f"Momentum (5d):    DA={results['momentum_5d'].directional_accuracy:.1%}")
    except Exception as e:
        logger.warning(f"5-day momentum baseline failed: {e}")

    # 10-day momentum
    try:
        preds = momentum_baseline(test_dataset)
        results["momentum_10d"] = compute_metrics(preds, test_actuals[:len(preds)], transaction_cost_bps)
        logger.info(f"Momentum (10d):   DA={results['momentum_10d'].directional_accuracy:.1%}")
    except Exception as e:
        logger.warning(f"Momentum baseline failed: {e}")

    # Linear regression
    try:
        preds = linear_regression_baseline(train_dataset, test_dataset)
        results["linear_regression"] = compute_metrics(preds, test_actuals, transaction_cost_bps)
        logger.info(f"Linear Reg:       DA={results['linear_regression'].directional_accuracy:.1%}")
    except Exception as e:
        logger.warning(f"Linear regression baseline failed: {e}")

    # XGBoost (optional)
    if include_xgboost:
        try:
            preds = xgboost_baseline(train_dataset, test_dataset)
            if len(preds) > 0:
                results["xgboost"] = compute_metrics(preds, test_actuals, transaction_cost_bps)
                logger.info(f"XGBoost:          DA={results['xgboost'].directional_accuracy:.1%}")
        except Exception as e:
            logger.warning(f"XGBoost baseline failed: {e}")

    return results
