"""The canonical entry point a trainer (or a research notebook) takes its data from.

``training_frame`` and ``research_frame`` are the only functions that hand out
the modelling matrix of a ``BuiltDataset``. Each runs the integrity gate against
the pinned stores first and raises ``DatasetNotAuthorized`` (carrying the full
report) unless the dataset holds the required authorization level. A dataset
that fails cannot be trained on through this path.

The target is the dataset's canonical label column. A legacy label
(``legacy_*``), or any other column, is refused as a target.

This module starts no training job and imports no model code. The legacy
trainer (``ml.train``) is unchanged and still reads the ticker-keyed,
non-point-in-time loaders of ``ml.dataset``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

import pandas as pd

from data.security_master.market_data import PointInTimeMarketData
from ml.pit_dataset.adapter import KEY_COLUMNS, BuiltDataset
from ml.pit_dataset.integrity import (LEVEL_RESEARCH, LEVEL_TRAINING, IntegrityReport,
                                      evaluate_dataset_integrity)
from ml.pit_dataset.manifest import DatasetManifest
from ml.pit_dataset.universe import SecurityClassifier


class DatasetNotAuthorized(RuntimeError):
    """The dataset does not hold the authorization level that was asked for."""

    def __init__(self, level: str, report: IntegrityReport) -> None:
        self.level, self.report = level, report
        super().__init__(f"dataset is not authorized for {level}: " + "; ".join(report.blocking(level)))


@dataclass(frozen=True)
class ModellingFrame:
    X: pd.DataFrame                 # features, indexed by (security_id, signal_date)
    y: pd.Series                    # the canonical label, same index
    level: str                      # the level this frame was released at
    manifest_hash: str              # what lineage records
    lineage: Dict[str, Any]
    report: IntegrityReport


def _frame(level: str, dataset: BuiltDataset, manifest: Optional[DatasetManifest],
           md: Optional[PointInTimeMarketData], target: Optional[str],
           classifier: Optional[SecurityClassifier]) -> ModellingFrame:
    target = target or dataset.label_column
    if target.startswith("legacy_"):
        raise ValueError(f"{target!r} is a legacy label kept for comparison only: it assumes a fill at the "
                         "signal bar's own close and is not a training target")
    if target != dataset.label_column:
        raise ValueError(f"the canonical target of this dataset is {dataset.label_column!r}, not {target!r}")
    report = evaluate_dataset_integrity(dataset, manifest, md, classifier=classifier)
    allowed = report.authorized_for_training if level == LEVEL_TRAINING else report.authorized_for_research
    if not allowed or manifest is None:
        raise DatasetNotAuthorized(level, report)
    index = pd.MultiIndex.from_frame(dataset.table[KEY_COLUMNS])
    X = dataset.table[list(dataset.feature_names)].copy()
    X.index = index
    y = dataset.table[dataset.label_column].copy()
    y.index = index
    return ModellingFrame(X, y, level, manifest.manifest_hash, manifest.lineage_reference(), report)


def training_frame(dataset: BuiltDataset, manifest: Optional[DatasetManifest],
                   md: Optional[PointInTimeMarketData], *, target: Optional[str] = None,
                   classifier: Optional[SecurityClassifier] = None) -> ModellingFrame:
    """Features and labels for fitting a model. Requires ``authorized_for_training``."""
    return _frame(LEVEL_TRAINING, dataset, manifest, md, target, classifier)


def research_frame(dataset: BuiltDataset, manifest: Optional[DatasetManifest],
                   md: Optional[PointInTimeMarketData], *, target: Optional[str] = None,
                   classifier: Optional[SecurityClassifier] = None) -> ModellingFrame:
    """Features and labels for exploratory research. Requires ``authorized_for_research``.
    A frame released at this level says so in ``level``; it is not a training release."""
    return _frame(LEVEL_RESEARCH, dataset, manifest, md, target, classifier)


__all__ = ["DatasetNotAuthorized", "ModellingFrame", "research_frame", "training_frame"]
