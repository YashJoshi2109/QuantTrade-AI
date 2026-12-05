"""A small interface over the existing model code.

No new model is written here. The fitters are the ones the legacy research
already uses (``ml.phase9_ic``):

    ridge      ``_fit_predict_ridge``  (sklearn Ridge, alpha from the config): the mandatory
               linear sanity comparator
    lightgbm   ``_fit_predict_lgbm``   (the Phase 9 LightGBM regressor, its own fixed params),
               run single-threaded so a seed fully determines the result

Pre-processing is fitted on the training rows only: a feature with no value in
the training rows is dropped; for ridge, missing values are filled with the
training median and features are standardised with the training mean and
standard deviation. LightGBM reads missing values natively. Nothing about the
test rows is used to fit anything.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Tuple

import numpy as np
import pandas as pd

from ml import phase9_ic as p9


@dataclass(frozen=True)
class ModelSpec:
    family: str                 # "ridge" | "lightgbm"
    ridge_alpha: float = 10.0

    @property
    def name(self) -> str:
        return self.family

    def describe(self) -> dict:
        if self.family == "ridge":
            return {"family": "ridge", "implementation": "ml.phase9_ic._fit_predict_ridge",
                    "alpha": self.ridge_alpha, "preprocessing": "train-median impute + train z-score"}
        return {"family": "lightgbm", "implementation": "ml.phase9_ic._fit_predict_lgbm", "n_jobs": 1,
                "preprocessing": "none (native missing values)"}

    def fit_predict(self, X_train: pd.DataFrame, y_train: pd.Series, X_test: pd.DataFrame, *,
                    seed: int) -> Tuple[np.ndarray, List[str]]:
        """Fit on the training rows, predict the test rows. Returns (predictions, features used)."""
        used = [c for c in X_train.columns if X_train[c].notna().any()]
        if not used:
            raise ValueError("no feature has a value in the training rows")
        Xtr = X_train[used].astype(float)
        Xte = X_test[used].astype(float)
        y = np.asarray(y_train, dtype=np.float64)
        if self.family == "ridge":
            med = Xtr.median()
            Xtr, Xte = Xtr.fillna(med), Xte.fillna(med)
            mu, sd = Xtr.mean(), Xtr.std(ddof=0).replace(0.0, 1.0)
            Xtr, Xte = (Xtr - mu) / sd, (Xte - mu) / sd
            return np.asarray(p9._fit_predict_ridge(Xtr.to_numpy(), y, Xte.to_numpy(), alpha=self.ridge_alpha)), used
        if self.family == "lightgbm":
            return np.asarray(p9._fit_predict_lgbm(Xtr.to_numpy(), y, Xte.to_numpy(), n_jobs=1, seed=int(seed))), used
        raise ValueError(f"unknown model family {self.family!r}")


def model_spec(family: str, *, ridge_alpha: float = 10.0) -> ModelSpec:
    if family not in ("ridge", "lightgbm"):
        raise ValueError(f"unknown model family {family!r}")
    return ModelSpec(family, ridge_alpha)


__all__ = ["ModelSpec", "model_spec"]
