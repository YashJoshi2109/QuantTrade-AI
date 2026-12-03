"""Versioned configuration for the research backtest.

The defaults here and ``backend/configs/research_backtest_v1.yaml`` are kept
identical (a test asserts it). Every result embeds ``to_dict()``,
``config_version`` and ``config_hash()`` so a reader can tell exactly which
assumptions produced a number.

Costs are PROVISIONAL: 10 bps per side is the owner-approved base case, with
sensitivity at 5, 25 and 50 bps per side. They are parameters, not constants.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple, Union

CONFIG_VERSION = "research-backtest/1.0.0"
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "configs" / "research_backtest_v1.yaml"


class ExecutionMode(str, Enum):
    """When an order produced by a signal at the close of session t is filled."""

    NEXT_CLOSE = "next_close"  # close of the next trading session (base methodology)
    NEXT_OPEN = "next_open"    # open of the next trading session (comparison)


@dataclass(frozen=True)
class BacktestConfig:
    config_version: str = CONFIG_VERSION
    status: str = "provisional"
    base_mode: ExecutionMode = ExecutionMode.NEXT_CLOSE
    comparison_modes: Tuple[ExecutionMode, ...] = (ExecutionMode.NEXT_OPEN,)
    costs_provisional: bool = True
    base_cost_bps_per_side: float = 10.0
    sensitivity_cost_bps_per_side: Tuple[float, ...] = (5.0, 25.0, 50.0)
    estimated_failure_loss_scenarios: Tuple[float, ...] = (-0.30, -0.50, -0.75, -1.00)
    headline_failure_loss: float = -1.00
    liquidate_at_end: bool = True
    periods_per_year: int = 252
    risk_free_rate: float = 0.0

    def __post_init__(self) -> None:
        costs = (self.base_cost_bps_per_side, *self.sensitivity_cost_bps_per_side)
        for c in costs:
            if not math.isfinite(c) or c < 0:
                raise ValueError(f"cost level must be a finite number >= 0 bps, got {c!r}")
        if len(set(costs)) != len(costs):
            raise ValueError("cost levels must be distinct")
        if self.base_mode in self.comparison_modes:
            raise ValueError("comparison_modes must not repeat base_mode")
        scen = self.estimated_failure_loss_scenarios
        for s in scen:
            if not math.isfinite(s) or s < -1.0 or s > 0.0:
                raise ValueError(f"failure-loss scenario must be in [-1, 0], got {s!r}")
        if len(set(scen)) < 2:
            # Owner rule: no single assumed loss (in particular not -30% alone).
            raise ValueError(
                "estimated_failure_loss_scenarios needs at least two distinct levels: "
                "a single assumed loss for failed companies is not allowed"
            )
        if self.headline_failure_loss not in scen:
            raise ValueError("headline_failure_loss must be one of estimated_failure_loss_scenarios")
        if self.periods_per_year <= 0:
            raise ValueError("periods_per_year must be positive")

    @property
    def execution_modes(self) -> Tuple[ExecutionMode, ...]:
        """Base mode first, then the comparison modes."""
        return (self.base_mode, *self.comparison_modes)

    @property
    def cost_levels_bps(self) -> Tuple[float, ...]:
        """Base cost first, then the sensitivity levels."""
        return (self.base_cost_bps_per_side, *self.sensitivity_cost_bps_per_side)

    def to_dict(self) -> dict:
        return {
            "config_version": self.config_version,
            "status": self.status,
            "execution": {
                "base_mode": self.base_mode.value,
                "comparison_modes": [m.value for m in self.comparison_modes],
            },
            "costs": {
                "provisional": self.costs_provisional,
                "base_bps_per_side": self.base_cost_bps_per_side,
                "sensitivity_bps_per_side": list(self.sensitivity_cost_bps_per_side),
            },
            "terminal": {
                "estimated_failure_loss_scenarios": list(self.estimated_failure_loss_scenarios),
                "headline_failure_loss": self.headline_failure_loss,
            },
            "portfolio": {"liquidate_at_end": self.liquidate_at_end},
            "metrics": {
                "periods_per_year": self.periods_per_year,
                "risk_free_rate": self.risk_free_rate,
            },
        }

    def config_hash(self) -> str:
        blob = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()[:16]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "BacktestConfig":
        d = cls()
        known = {"config_version", "status", "execution", "costs", "terminal", "portfolio", "metrics"}
        unknown = set(raw) - known
        if unknown:
            raise ValueError(f"unknown config keys: {sorted(unknown)}")
        ex = raw.get("execution") or {}
        co = raw.get("costs") or {}
        te = raw.get("terminal") or {}
        po = raw.get("portfolio") or {}
        me = raw.get("metrics") or {}
        return cls(
            config_version=str(raw.get("config_version", d.config_version)),
            status=str(raw.get("status", d.status)),
            base_mode=ExecutionMode(ex.get("base_mode", d.base_mode.value)),
            comparison_modes=tuple(
                ExecutionMode(m) for m in ex.get("comparison_modes", [m.value for m in d.comparison_modes])
            ),
            costs_provisional=bool(co.get("provisional", d.costs_provisional)),
            base_cost_bps_per_side=float(co.get("base_bps_per_side", d.base_cost_bps_per_side)),
            sensitivity_cost_bps_per_side=tuple(
                float(x) for x in co.get("sensitivity_bps_per_side", d.sensitivity_cost_bps_per_side)
            ),
            estimated_failure_loss_scenarios=tuple(
                float(x) for x in te.get("estimated_failure_loss_scenarios", d.estimated_failure_loss_scenarios)
            ),
            headline_failure_loss=float(te.get("headline_failure_loss", d.headline_failure_loss)),
            liquidate_at_end=bool(po.get("liquidate_at_end", d.liquidate_at_end)),
            periods_per_year=int(me.get("periods_per_year", d.periods_per_year)),
            risk_free_rate=float(me.get("risk_free_rate", d.risk_free_rate)),
        )


def load_config(path: Optional[Union[str, Path]] = None) -> BacktestConfig:
    """Load the versioned YAML config (default: configs/research_backtest_v1.yaml)."""
    import yaml  # already a backend dependency (ML training config)

    with open(Path(path) if path else DEFAULT_CONFIG_PATH) as f:
        raw = yaml.safe_load(f) or {}
    return BacktestConfig.from_dict(raw)
