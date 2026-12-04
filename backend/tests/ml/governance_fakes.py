"""In-memory fakes for the governance tests: a passing evidence bundle, the
research backtest's gate payload shape, and an approved copy of the gate config."""
from __future__ import annotations

import copy
import shutil
from pathlib import Path

from ml.governance import config as gconfig

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
COMMIT = "0123456789abcdef0123456789abcdef01234567"


def backtest_gate_payload(*, estimated: bool = False, net_total_return: float = 0.42, net_sharpe: float = 1.1,
                          execution_mode: str = "next_close", base_bps: float = 10.0) -> dict:
    """Shape of ``ml.research_backtest.report.BacktestReport.gate_payload()``
    (schema ``research_backtest.gate_payload/1``)."""
    def row(mode, bps, ret, sharpe):
        return {"execution_mode": mode, "cost_bps_per_side": bps, "failure_loss_assumption": -0.5 if estimated else None,
                "gross_total_return": 0.55, "net_total_return": ret, "net_annualized_return": 0.08,
                "net_sharpe": sharpe, "net_max_drawdown": -0.18, "turnover": 12.0, "annualized_turnover": 3.0,
                "total_cost": 0.05, "estimated": estimated}
    base = row(execution_mode, base_bps, net_total_return, net_sharpe)
    return {
        "schema": "research_backtest.gate_payload/1", "config_version": "v1", "config_hash": "f" * 16,
        "costs_provisional": True, "estimated": estimated,
        "estimated_reasons": ["confirmed_failure_outcome_unavailable"] if estimated else [],
        "base": base,
        "execution_comparison": [base, row("next_open", base_bps, 0.40, 1.0)],
        "cost_sensitivity": [base, row(execution_mode, 5.0, 0.47, 1.2), row(execution_mode, 25.0, 0.30, 0.8),
                             row(execution_mode, 50.0, 0.12, 0.3)],
        "failure_loss_sensitivity": [],
        "exposure": {},
    }


def passing_inputs() -> dict:
    """An evidence bundle on which all 11 gates pass."""
    return copy.deepcopy({
        "walk_forward": {
            "out_of_sample": True, "horizon_days": 20, "purge_days": 20, "embargo_days": 5,
            "folds": [{"train_end": "2019-12-31", "test_start": "2020-02-10", "test_end": "2020-05-08"},
                      {"train_end": "2020-03-31", "test_start": "2020-05-11", "test_end": "2020-08-07"},
                      {"train_end": "2020-06-30", "test_start": "2020-08-10", "test_end": "2020-11-06"}]},
        "leakage": {"features_checked": 24, "feature_timing_violations": 0, "label_timing_violations": 0,
                    "placebo_ic": 0.001},
        "universe": {"point_in_time": True, "n_securities": 3000, "n_delisted": 412, "source": "security_master"},
        "metrics": {"directional_accuracy": 0.56, "information_coefficient": 0.06, "ic_hit_rate": 0.60},
        "cost": {"cost_model_id": "research_backtest:v1", "execution": "next_close", "base_cost_bps_per_side": 10,
                 "net_cumulative_return": 0.42, "net_sharpe": 1.1, "gross_cumulative_return": 0.55,
                 "sensitivity": {"5": {"net_cumulative_return": 0.47, "net_sharpe": 1.2},
                                 "25": {"net_cumulative_return": 0.30, "net_sharpe": 0.8},
                                 "50": {"net_cumulative_return": 0.12, "net_sharpe": 0.3}}},
        "benchmark": {"name": "SPY", "strategy_net_cumulative_return": 0.42, "strategy_net_sharpe": 1.1,
                      "strategy_max_drawdown": -0.18, "benchmark_cumulative_return": 0.30, "benchmark_sharpe": 0.9,
                      "benchmark_max_drawdown": -0.25,
                      "naive_benchmark": {"name": "ARIMA(0,1,0)", "edge": True}},
        "concentration": {"max_symbol_frequency": 0.20, "max_symbol_return_contribution": 0.08,
                          "max_sector_return_contribution": 0.25},
        "regimes": {"n_regimes": 5, "correction_ic": 0.02, "positive_fraction": 0.8},
        "robustness": {"n_planned": 9,
                       "runs": [{"information_coefficient": 0.055 + 0.001 * i, "net_sharpe": 0.9} for i in range(9)]},
        "data_flags": {"estimated": False},
    })


def approved_config(tmp_path: Path, *, mutate=None, approve: bool = True):
    """Copy the repo gate config into ``tmp_path`` (optionally edited through
    ``mutate(raw_dict)``) and record a test approval for it. Returns
    (GateConfig or None, config path, approvals path)."""
    import yaml
    cfg_path, appr_path = tmp_path / "promotion_gates.yaml", tmp_path / "promotion_gates.approvals.json"
    shutil.copy(gconfig.CONFIG_PATH, cfg_path)
    if mutate is not None:
        raw = yaml.safe_load(cfg_path.read_text())
        mutate(raw)
        cfg_path.write_text(yaml.safe_dump(raw, sort_keys=False))
    if not approve:
        return None, cfg_path, appr_path
    gconfig.approve(approved_by="test-reviewer", reference="test://review/1", summary="test approval",
                    path=cfg_path, approvals_path=appr_path)
    return gconfig.load_config(cfg_path, appr_path), cfg_path, appr_path


class FakeKV:
    """In-memory stand-in for the edge key-value store (``ml.governance.edge.EdgeKV``).
    ``fail_puts`` = how many of the next writes raise; ``fail_gets`` likewise."""

    def __init__(self, store=None, *, fail_puts: int = 0, fail_gets: int = 0):
        self.store = dict(store or {})
        self.fail_puts, self.fail_gets = fail_puts, fail_gets
        self.puts: list = []

    def get(self, key):
        if self.fail_gets > 0:
            self.fail_gets -= 1
            raise ConnectionError("fake edge store unreachable")
        v = self.store.get(key)
        return copy.deepcopy(v) if v is not None else None

    def put(self, key, value):
        self.puts.append(key)
        if self.fail_puts > 0:
            self.fail_puts -= 1
            raise ConnectionError("fake edge store unreachable")
        self.store[key] = copy.deepcopy(value)
