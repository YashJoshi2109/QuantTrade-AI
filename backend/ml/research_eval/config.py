"""Versioned configuration of the research evaluation (zone 07).

The defaults here and ``backend/configs/research_eval_v1.yaml`` are kept
identical (a test asserts it). Every evaluation records ``to_dict()`` and
``config_hash()``.

Execution timing and transaction costs are NOT configured here: the portfolio
backtest takes them from the research backtest config the dataset's labels were
built with (``BuiltDataset.execution``), so strategy, benchmarks and labels
share one execution convention and one cost model.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple, Union

CONFIG_VERSION = "research-eval/1.0.0"
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "configs" / "research_eval_v1.yaml"
MODEL_FAMILIES = ("ridge", "lightgbm")
MANDATORY_COMPARATOR = "ridge"


@dataclass(frozen=True)
class WalkForwardConfig:
    n_folds: int = 5
    min_train_signal_dates: int = 252
    purge_sessions: Optional[int] = None        # None = horizon + 1
    embargo_sessions: int = 5

    def purge_for(self, horizon: int) -> int:
        """The purge in sessions for a label horizon. Refuses a purge that would let a
        training label window reach the first test signal date."""
        purge = horizon + 1 if self.purge_sessions is None else int(self.purge_sessions)
        if purge < horizon + 1:
            raise ValueError(f"purge_sessions={purge} < horizon + 1 = {horizon + 1}: a training label window "
                             "(entry session + horizon sessions) could reach the test period")
        return purge

    def __post_init__(self) -> None:
        if self.n_folds < 1:
            raise ValueError("n_folds must be >= 1")
        if self.min_train_signal_dates < 1:
            raise ValueError("min_train_signal_dates must be >= 1")
        if self.embargo_sessions < 0:
            raise ValueError("embargo_sessions must be >= 0")


@dataclass(frozen=True)
class ModelsConfig:
    candidate: str = "lightgbm"
    comparators: Tuple[str, ...] = (MANDATORY_COMPARATOR,)
    seed: int = 42
    ridge_alpha: float = 10.0

    def __post_init__(self) -> None:
        for m in (self.candidate, *self.comparators):
            if m not in MODEL_FAMILIES:
                raise ValueError(f"unknown model {m!r}; known: {list(MODEL_FAMILIES)}")
        if MANDATORY_COMPARATOR not in self.comparators:
            raise ValueError("the ridge comparator is mandatory (a linear sanity baseline on the same folds)")


@dataclass(frozen=True)
class EvaluationConfig:
    min_names_per_date: int = 10

    def __post_init__(self) -> None:
        if self.min_names_per_date < 2:
            raise ValueError("min_names_per_date must be >= 2 (a rank correlation needs two names)")


@dataclass(frozen=True)
class PlaceboConfig:
    seeds: Tuple[int, ...] = (101, 102, 103)

    def __post_init__(self) -> None:
        if not self.seeds or len(set(self.seeds)) != len(self.seeds):
            raise ValueError("placebo seeds must be a non-empty list of distinct integers")


@dataclass(frozen=True)
class PortfolioConfig:
    top_fraction: float = 0.2
    min_names: int = 1
    rebalance_every_sessions: Optional[int] = None   # None = horizon

    def __post_init__(self) -> None:
        if not (0 < self.top_fraction <= 1):
            raise ValueError("top_fraction must be in (0, 1]")
        if self.min_names < 1:
            raise ValueError("min_names must be >= 1")
        if self.rebalance_every_sessions is not None and self.rebalance_every_sessions < 1:
            raise ValueError("rebalance_every_sessions must be >= 1")


@dataclass(frozen=True)
class NaiveBenchmarkConfig:
    n_draws: int = 99
    alpha: float = 0.05
    seed: int = 7

    def __post_init__(self) -> None:
        if self.n_draws < 1:
            raise ValueError("n_draws must be >= 1")
        if not (0 < self.alpha < 1) or not math.isfinite(self.alpha):
            raise ValueError("alpha must be in (0, 1)")


@dataclass(frozen=True)
class RobustnessConfig:
    seed_base: int = 1000
    fold_offsets: Tuple[int, ...] = (0, 21, 42)

    def __post_init__(self) -> None:
        if not self.fold_offsets or any(o < 0 for o in self.fold_offsets):
            raise ValueError("fold_offsets must be a non-empty list of non-negative integers")


@dataclass(frozen=True)
class ResearchConfig:
    config_version: str = CONFIG_VERSION
    walk_forward: WalkForwardConfig = field(default_factory=WalkForwardConfig)
    models: ModelsConfig = field(default_factory=ModelsConfig)
    evaluation: EvaluationConfig = field(default_factory=EvaluationConfig)
    placebo: PlaceboConfig = field(default_factory=PlaceboConfig)
    portfolio: PortfolioConfig = field(default_factory=PortfolioConfig)
    naive_benchmark: NaiveBenchmarkConfig = field(default_factory=NaiveBenchmarkConfig)
    robustness: RobustnessConfig = field(default_factory=RobustnessConfig)

    def to_dict(self) -> Dict[str, Any]:
        w, m, p = self.walk_forward, self.models, self.portfolio
        return {
            "config_version": self.config_version,
            "walk_forward": {"n_folds": w.n_folds, "min_train_signal_dates": w.min_train_signal_dates,
                             "purge_sessions": w.purge_sessions, "embargo_sessions": w.embargo_sessions},
            "models": {"candidate": m.candidate, "comparators": list(m.comparators), "seed": m.seed,
                       "ridge_alpha": m.ridge_alpha},
            "evaluation": {"min_names_per_date": self.evaluation.min_names_per_date},
            "placebo": {"seeds": list(self.placebo.seeds)},
            "portfolio": {"top_fraction": p.top_fraction, "min_names": p.min_names,
                          "rebalance_every_sessions": p.rebalance_every_sessions},
            "naive_benchmark": {"n_draws": self.naive_benchmark.n_draws, "alpha": self.naive_benchmark.alpha,
                                "seed": self.naive_benchmark.seed},
            "robustness": {"seed_base": self.robustness.seed_base,
                           "fold_offsets": list(self.robustness.fold_offsets)},
        }

    def config_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def with_changes(self, **sections: Any) -> "ResearchConfig":
        return replace(self, **sections)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "ResearchConfig":
        known = {"config_version", "walk_forward", "models", "evaluation", "placebo", "portfolio",
                 "naive_benchmark", "robustness"}
        unknown = set(raw) - known
        if unknown:
            raise ValueError(f"unknown research config keys: {sorted(unknown)}")

        def section(name: str, klass, tuples: Tuple[str, ...] = ()):
            body = dict(raw.get(name) or {})
            fields = set(klass.__dataclass_fields__)
            bad = set(body) - fields
            if bad:
                raise ValueError(f"unknown keys in research config section {name!r}: {sorted(bad)}")
            for t in tuples:
                if t in body and body[t] is not None:
                    body[t] = tuple(body[t])
            return klass(**body)

        return cls(
            config_version=str(raw.get("config_version", CONFIG_VERSION)),
            walk_forward=section("walk_forward", WalkForwardConfig),
            models=section("models", ModelsConfig, ("comparators",)),
            evaluation=section("evaluation", EvaluationConfig),
            placebo=section("placebo", PlaceboConfig, ("seeds",)),
            portfolio=section("portfolio", PortfolioConfig),
            naive_benchmark=section("naive_benchmark", NaiveBenchmarkConfig),
            robustness=section("robustness", RobustnessConfig, ("fold_offsets",)),
        )


def load_research_config(path: Optional[Union[str, Path]] = None) -> ResearchConfig:
    import yaml  # already a backend dependency

    with open(Path(path) if path else DEFAULT_CONFIG_PATH) as f:
        return ResearchConfig.from_dict(yaml.safe_load(f) or {})


__all__ = ["CONFIG_VERSION", "DEFAULT_CONFIG_PATH", "EvaluationConfig", "MANDATORY_COMPARATOR", "MODEL_FAMILIES",
           "ModelsConfig", "NaiveBenchmarkConfig", "PlaceboConfig", "PortfolioConfig", "ResearchConfig",
           "RobustnessConfig", "WalkForwardConfig", "load_research_config"]
