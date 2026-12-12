"""Walk-forward training on a canonical, authorized dataset.

Input
-----
``WalkForwardInput.from_dataset(dataset, manifest, md)`` takes the modelling
matrix ONLY through ``ml.pit_dataset.training.training_frame``: the integrity
gate runs against the pinned stores first and a dataset that is not
``authorized_for_training`` raises ``DatasetNotAuthorized``. The label is the
dataset's canonical ``next_close`` label; a legacy label is refused there.

Folds (all counts are sessions of the pipeline's exchange calendar)
-------------------------------------------------------------------
Signal dates are ordered. ``gap = purge + embargo``. The first test block
starts at the first signal date that has at least ``min_train_signal_dates``
signal dates more than ``gap`` sessions before it, moved ``offset`` signal
dates later (robustness re-runs). The remaining signal dates are split into
``n_folds`` contiguous test blocks. For a test block starting at ``T``:

* training signal dates are those ``t`` with ``idx(T) - idx(t) > gap``
  (expanding window, strictly earlier than ``T``);
* the purge defaults to ``horizon + 1`` sessions, the length of a label window
  (entry session plus ``horizon`` sessions). A label of ``t`` ends at session
  ``idx(t) + 1 + horizon``, so every training label window ends strictly before
  ``T``: no training label overlaps the test period. A smaller purge is refused;
* embargo: the gap above is widened by ``embargo`` sessions, and a signal date
  within ``embargo`` sessions after the end of an earlier test block is not used
  to train any later fold (the Lopez de Prado embargo after each test block);
* every training row is checked again against its own recorded
  ``exit_session``: a training row whose label window ends on or after ``T``
  raises ``LeakageError`` (it cannot happen with a valid purge; the check makes
  the rule independent of the arithmetic).

Test rows never reach a fit: pre-processing (``ml.research_eval.models``) is
fitted on the training rows only. A test row of fold k is a training row of a
later fold only once it is in that fold's past and its label has ended.

Placebo: ``permute_within_dates`` shuffles the labels within each signal date
(every date keeps exactly its own label values), the model is retrained on the
same folds, and the out-of-sample IC is measured against the TRUE labels.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from ml.research_eval.models import ModelSpec


class LeakageError(RuntimeError):
    """A training row's label window reaches the test period of its fold."""


class InsufficientHistory(ValueError):
    """The dataset has too few signal dates for the requested folds."""


@dataclass(frozen=True)
class WalkForwardInput:
    X: pd.DataFrame                  # features, index (security_id, signal_date)
    y: pd.Series                     # canonical label, same index
    exit_session: pd.Series          # the label window's last session, same index
    horizon: int
    sessions: Tuple[date, ...]       # exchange sessions from the first signal date to the last exit
    manifest_hash: Optional[str] = None
    lineage: Dict[str, Any] = field(default_factory=dict)
    level: str = "training"

    @classmethod
    def from_dataset(cls, dataset, manifest, md, *, classifier=None) -> "WalkForwardInput":
        from ml.pit_dataset.training import training_frame

        frame = training_frame(dataset, manifest, md, classifier=classifier)
        t = dataset.table
        exit_session = pd.Series(list(t["exit_session"]), index=frame.X.index, name="exit_session")
        dates = [d for _, d in frame.X.index]
        last = max(exit_session) if len(exit_session) else max(dates)
        sessions = tuple(md.calendar.sessions(min(dates), last))
        return cls(frame.X, frame.y, exit_session, int(dataset.horizon), sessions, frame.manifest_hash,
                   dict(frame.lineage), frame.level)

    @property
    def signal_dates(self) -> List[date]:
        return sorted({d for _, d in self.X.index})

    def with_labels(self, y: pd.Series) -> "WalkForwardInput":
        if not y.index.equals(self.y.index):
            raise ValueError("replacement labels must have the same index")
        return WalkForwardInput(self.X, y, self.exit_session, self.horizon, self.sessions, self.manifest_hash,
                                self.lineage, self.level)


@dataclass(frozen=True)
class Fold:
    index: int
    train_dates: Tuple[date, ...]
    test_dates: Tuple[date, ...]
    purge_sessions: int
    embargo_sessions: int

    @property
    def test_start(self) -> date:
        return self.test_dates[0]

    @property
    def test_end(self) -> date:
        return self.test_dates[-1]

    @property
    def train_end(self) -> date:
        return self.train_dates[-1]

    def to_dict(self) -> Dict[str, Any]:
        return {"fold": self.index, "train_start": self.train_dates[0].isoformat(),
                "train_end": self.train_end.isoformat(), "test_start": self.test_start.isoformat(),
                "test_end": self.test_end.isoformat(), "n_train_signal_dates": len(self.train_dates),
                "n_test_signal_dates": len(self.test_dates), "purge_sessions": self.purge_sessions,
                "embargo_sessions": self.embargo_sessions}


def _index(sessions: Sequence[date]):
    pos = {d: i for i, d in enumerate(sessions)}

    def idx(d: date) -> int:
        if d in pos:
            return pos[d]
        raise ValueError(f"{d} is not a session of the calendar range")
    return idx


def make_folds(signal_dates: Sequence[date], sessions: Sequence[date], *, n_folds: int,
               min_train_signal_dates: int, purge_sessions: int, embargo_sessions: int,
               offset: int = 0) -> List[Fold]:
    """Ordered expanding-window folds by signal date. See the module docstring for the rule.
    This function applies whatever purge it is given; ``WalkForwardConfig.purge_for`` refuses
    a purge shorter than the label window before it gets here."""
    dates = sorted(set(signal_dates))
    idx = _index(sessions)
    gap = purge_sessions + embargo_sessions
    first = None
    for i, d in enumerate(dates):
        if sum(1 for t in dates[:i] if idx(d) - idx(t) > gap) >= min_train_signal_dates:
            first = i
            break
    if first is None:
        raise InsufficientHistory(f"no signal date has {min_train_signal_dates} training signal dates more than "
                                  f"{gap} sessions before it ({len(dates)} signal dates)")
    first += offset
    test_region = dates[first:]
    if len(test_region) < n_folds:
        raise InsufficientHistory(f"{len(test_region)} signal date(s) left for testing after offset {offset}; "
                                  f"{n_folds} folds need at least {n_folds}")
    blocks =[tuple(b.tolist()) for b in np.array_split(np.array(test_region, dtype=object), n_folds)]
    folds: List[Fold] = []
    ends: List[date] = []
    for k, block in enumerate(blocks):
        T = block[0]
        train = [t for t in dates if idx(T) - idx(t) > gap
                 and not any(0 < idx(t) - idx(e) <= embargo_sessions for e in ends)]
        if not train:
            raise InsufficientHistory(f"fold {k} has no training signal date")
        folds.append(Fold(k, tuple(train), tuple(block), purge_sessions, embargo_sessions))
        ends.append(block[-1])
    return folds


def leaking_rows(inp: WalkForwardInput, fold: Fold) -> int:
    """Training rows of ``fold`` whose label window ends on or after its first test signal
    date, or whose signal date is in or after the test period."""
    dates = inp.X.index.get_level_values("signal_date")
    train = np.isin(np.array(dates, dtype=object), np.array(fold.train_dates, dtype=object))
    late_label = np.array([e >= fold.test_start for e in inp.exit_session], dtype=bool)
    late_signal = np.array([d >= fold.test_start for d in dates], dtype=bool)
    return int((train & (late_label | late_signal)).sum())


def permute_within_dates(y: pd.Series, seed: int) -> pd.Series:
    """The labels shuffled within each signal date; the index (and so every row's date) is unchanged."""
    rng = np.random.default_rng(seed)
    values = y.to_numpy(copy=True)
    groups = pd.Series(np.arange(len(y)), index=y.index).groupby(level="signal_date", sort=True).indices
    for d in sorted(groups):
        pos = np.asarray(groups[d])
        values[pos] = rng.permutation(values[pos])
    return pd.Series(values, index=y.index, name=y.name)


@dataclass(frozen=True)
class WalkForwardRun:
    model: Dict[str, Any]
    seed: int
    permutation_seed: Optional[int]
    folds: List[Dict[str, Any]]
    predictions: pd.DataFrame       # security_id, signal_date, fold, pred, label (the TRUE label)


def walk_forward(inp: WalkForwardInput, folds: Sequence[Fold], model: ModelSpec, *, seed: int,
                 permutation_seed: Optional[int] = None) -> WalkForwardRun:
    """Train on each fold's past, predict its test block, and return the out-of-fold predictions.
    With ``permutation_seed`` the training labels are permuted within each signal date first
    (placebo); predictions are always paired with the true labels."""
    y_fit = permute_within_dates(inp.y, permutation_seed) if permutation_seed is not None else inp.y
    dates = np.array(inp.X.index.get_level_values("signal_date"), dtype=object)
    sids = np.array(inp.X.index.get_level_values("security_id"), dtype=object)
    out, records = [], []
    for f in folds:
        bad = leaking_rows(inp, f)
        if bad:
            raise LeakageError(f"fold {f.index}: {bad} training row(s) have a label window reaching "
                               f"{f.test_start} (purge {f.purge_sessions}, embargo {f.embargo_sessions})")
        tr = np.isin(dates, np.array(f.train_dates, dtype=object))
        te = np.isin(dates, np.array(f.test_dates, dtype=object))
        if not tr.any() or not te.any():
            raise InsufficientHistory(f"fold {f.index} has no training or no test rows")
        pred, used = model.fit_predict(inp.X[tr], y_fit[tr], inp.X[te], seed=seed)
        out.append(pd.DataFrame({"security_id": sids[te], "signal_date": dates[te], "fold": f.index,
                                 "pred": pred, "label": inp.y[te].to_numpy(dtype=float)}))
        max_exit = max(e for e, keep in zip(inp.exit_session, tr) if keep)
        records.append({**f.to_dict(), "n_train_rows": int(tr.sum()), "n_test_rows": int(te.sum()),
                        "features_used": list(used), "max_train_label_exit": max_exit.isoformat()})
    preds = pd.concat(out, ignore_index=True)
    return WalkForwardRun(model.describe(), int(seed), permutation_seed, records, preds)


__all__ = ["Fold", "InsufficientHistory", "LeakageError", "WalkForwardInput", "WalkForwardRun", "leaking_rows",
           "make_folds", "permute_within_dates", "walk_forward"]
