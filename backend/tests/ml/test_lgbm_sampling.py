"""Regression tests: LightGBM baseline samples across the whole train set.

Bug: lightgbm_baseline trained on the first ``max_train`` windows in order. The
train set is a concatenation of symbols, so a large universe only contributed
its first symbols.
"""

from __future__ import annotations

import numpy as np
import pytest

from ml.baselines import _last_bar, _sample_indices, lightgbm_baseline, make_lgbm_regressor
from ml.dataset import StockDataset

SEQ = 5


def _concat_symbols(n_symbols: int, rows_per_symbol: int, n_feat: int = 3) -> StockDataset:
    """Train set like build_datasets: symbols stacked; feature 0 = symbol id."""
    feats, tgts = [], []
    for s in range(n_symbols):
        f = np.zeros((rows_per_symbol, n_feat), dtype=np.float32)
        f[:, 0] = s
        f[:, 1:] = np.random.default_rng(s).normal(size=(rows_per_symbol, n_feat - 1))
        feats.append(f)
        tgts.append(np.full(rows_per_symbol, s, dtype=np.float32))
    return StockDataset(np.concatenate(feats), np.concatenate(tgts), seq_len=SEQ)


def test_sample_indices_all_when_fits():
    np.testing.assert_array_equal(_sample_indices(10, 20), np.arange(10))


def test_sample_indices_spread_and_deterministic():
    a = _sample_indices(10_000, 500)
    b = _sample_indices(10_000, 500)
    np.testing.assert_array_equal(a, b)
    assert len(np.unique(a)) == 500
    assert np.all(np.diff(a) > 0)
    assert a.min() < 1_000 and a.max() > 9_000


def test_last_bar_covers_all_symbols_when_capped():
    ds = _concat_symbols(n_symbols=20, rows_per_symbol=200)
    X, y = _last_bar(ds, max_samples=200)  # 200 << 3900 windows
    assert len(X) == 200
    seen = set(np.unique(X[:, 0]).astype(int))
    # A prefix of 200 windows would only cover symbol 0.
    assert len(seen) >= 18, f"only saw symbols {sorted(seen)}"


def test_lightgbm_baseline_trains_on_all_symbols():
    pytest.importorskip("lightgbm")
    ds = _concat_symbols(n_symbols=10, rows_per_symbol=100)
    small = _concat_symbols(n_symbols=2, rows_per_symbol=30)
    res = lightgbm_baseline(ds, small, small, feature_names=["sym", "a", "b"],
                            n_estimators=20, max_train=100)
    assert res.n_train == 100
    # Model saw targets from late symbols, so it can predict above symbol 0-1.
    assert res.val_preds.max() > 2.0


def test_shared_factory_enables_bagging():
    pytest.importorskip("lightgbm")
    params = make_lgbm_regressor().get_params()
    assert params["subsample"] == 0.8
    assert params["subsample_freq"] == 1
    assert make_lgbm_regressor(n_estimators=7).get_params()["n_estimators"] == 7


def test_free_data_experiment_uses_shared_factory():
    pytest.importorskip("lightgbm")
    from ml.free_data_experiment import _fit_lgbm

    rng = np.random.default_rng(0)
    model = _fit_lgbm(rng.normal(size=(200, 3)), rng.normal(size=200), ["a", "b", "c"])
    assert model.get_params() == {**make_lgbm_regressor().get_params()}
