"""Model evaluator — reads train_summary.json, produces model_card.json.

This module defines no thresholds. The per-horizon checks use the production
minimums from the 11-gate framework (backend/configs/promotion_gates.yaml:
G04 directional accuracy, G05 information coefficient, G07 Sharpe), and
``floor_passed`` is the framework's verdict on the evidence a training summary
carries. A training summary alone has no walk-forward, leakage, universe, cost,
benchmark, concentration, regime or robustness evidence, so those gates are
"not_evaluated" and the verdict is FAIL: this card never clears a model for
production by itself.

Run standalone:
    python -m ml.model_evaluator [--summary ml/train_summary.json]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("ml.model_evaluator")

SUMMARY_PATH = Path("ml/train_summary.json")
CARD_PATH = Path("ml/model_card.json")



def _floors() -> tuple[float, float, float]:
    """(DA minimum, IC minimum, Sharpe minimum) from the gate config."""
    from ml.governance import load_config
    cfg = load_config()
    return (cfg.threshold("G04_directional_accuracy", "min_directional_accuracy"),
            cfg.threshold("G05_information_coefficient", "min_information_coefficient"),
            cfg.threshold("G07_cost_adjusted_performance", "min_net_sharpe"))


@dataclass
class HorizonEval:
    horizon: int
    da: float
    ic: float
    sharpe: float
    da_ok: bool
    ic_ok: bool
    sharpe_ok: bool
    grade: str      # A B C D F

    @property
    def pass_floor(self) -> bool:
        return self.da_ok and self.ic_ok and self.sharpe_ok


def _grade(da: float, ic: float) -> str:
    if da >= 0.56 and ic >= 0.05:
        return "A"
    if da >= 0.53 and ic >= 0.00:
        return "B"
    if da >= 0.51 and ic >= -0.05:
        return "C"
    if da >= 0.50:
        return "D"
    return "F"


def evaluate(summary_path: Path = SUMMARY_PATH) -> tuple[dict[str, Any], bool]:
    """
    Read train_summary.json, evaluate each horizon, return (card, passed).
    `passed` is True only when the 11-gate framework passes on this evidence.
    """
    from ml.governance import adapters, evaluate as evaluate_gates, summary as gate_summary
    da_floor, ic_floor, sharpe_floor = _floors()
    if not summary_path.exists():
        logger.error("train_summary.json not found at %s", summary_path)
        return {}, False

    with open(summary_path) as f:
        summary = json.load(f)

    run_id = summary.get("run_id", "unknown")
    shard = summary.get("shard_name", "unknown")
    tier = summary.get("symbol_tier", "unknown")
    results = summary.get("results", [])

    horizon_evals: list[HorizonEval] = []
    for r in results:
        if r.get("status") != "completed":
            continue
        m = r.get("test_metrics", {})
        da = float(m.get("directional_accuracy") or 0.0)
        ic = float(m.get("information_coefficient") or 0.0)
        sharpe = float(m.get("hypothetical_sharpe") or 0.0)
        h = int(r["horizon"])
        horizon_evals.append(HorizonEval(
            horizon=h,
            da=round(da, 4),
            ic=round(ic, 4),
            sharpe=round(sharpe, 4),
            da_ok=da >= da_floor,
            ic_ok=ic >= ic_floor,
            sharpe_ok=sharpe > sharpe_floor,
            grade=_grade(da, ic),
        ))

    gate_report = evaluate_gates(adapters.from_train_summary(summary))
    passed = gate_report["verdict"] == "PASS"
    overall_grade = min((e.grade for e in horizon_evals), key=lambda g: "ABCDF".index(g)) if horizon_evals else "F"

    card: dict[str, Any] = {
        "run_id": run_id,
        "shard": shard,
        "tier": tier,
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "overall_grade": overall_grade,
        "floor_passed": passed,
        "horizons": [asdict(e) for e in horizon_evals],
        "thresholds": {
            "da_floor": da_floor,
            "ic_floor": ic_floor,
            "sharpe_floor": sharpe_floor,
            "source": "backend/configs/promotion_gates.yaml",
        },
        "promotion_gate": gate_summary(gate_report),
        "failures": [
            {
                "horizon": e.horizon,
                "da": e.da,
                "ic": e.ic,
                "sharpe": e.sharpe,
                "reason": (
                    (f"DA {e.da:.3f} < floor {da_floor}" if not e.da_ok else "") + " " +
                    (f"IC {e.ic:.3f} < floor {ic_floor}" if not e.ic_ok else "") + " " +
                    (f"Sharpe {e.sharpe:.3f} <= floor {sharpe_floor}" if not e.sharpe_ok else "")
                ).strip()
            }
            for e in horizon_evals if not e.pass_floor
        ],
    }

    return card, passed


def _print_card(card: dict) -> None:
    evals = card.get("horizons", [])
    print("")
    print("╔══════════════════════════════════════════════════╗")
    print("║           MODEL EVALUATION CARD                 ║")
    print("╠══════════════════════════════════════════════════╣")
    print(f"║  Run:    {card.get('run_id', 'n/a')[:36]:<40}  ║")
    print(f"║  Shard:  {card.get('shard', 'n/a'):<40}  ║")
    print(f"║  Grade:  {card.get('overall_grade', '?'):<40}  ║")
    print(f"║  Floor:  {'PASSED ✓' if card.get('floor_passed') else 'FAILED ✗':<40}  ║")
    print("╠══════════════════════════════════════════════════╣")
    print(f"║  {'Horizon':<8}  {'DA':<8}  {'IC':<8}  {'Sharpe':<8}  {'Grade':<5}  ║")
    print("╠══════════════════════════════════════════════════╣")
    for e in evals:
        da_flag = "✓" if e["da_ok"] else "✗"
        ic_flag = "✓" if e["ic_ok"] else "✗"
        sh_flag = "✓" if e["sharpe_ok"] else "✗"
        print(
            f"║  h={e['horizon']:<6}  "
            f"{e['da']:.4f}{da_flag}  "
            f"{e['ic']:+.4f}{ic_flag}  "
            f"{e['sharpe']:+.4f}{sh_flag}  "
            f"{e['grade']:<5}  ║"
        )
    if card.get("failures"):
        print("╠══════════════════════════════════════════════════╣")
        print("║  FAILURES:                                       ║")
        for f in card["failures"]:
            reason = f.get("reason", "")[:44]
            print(f"║  h={f['horizon']}: {reason:<44}  ║")
    print("╚══════════════════════════════════════════════════╝")
    print("")


def run(summary_path: Path = SUMMARY_PATH, card_path: Path = CARD_PATH) -> int:
    """Returns 0 only if the 11-gate framework passes on this evidence, else 1."""
    card, passed = evaluate(summary_path)
    if not card:
        logger.error("No model card produced — train_summary.json missing or empty")
        return 1

    card_path.parent.mkdir(parents=True, exist_ok=True)
    with open(card_path, "w") as f:
        json.dump(card, f, indent=2, default=str)
    logger.info("Model card written to %s", card_path)

    _print_card(card)

    if not passed:
        gate = card.get("promotion_gate", {})
        logger.error(
            "PROMOTION GATE NOT PASSED: %s/%s gates pass (%d horizon(s) below the DA/IC/Sharpe minimums). "
            "Blocking gates: %s. Model will NOT be promoted to production.",
            gate.get("gates_passed"), gate.get("gates_total"), len(card.get("failures", [])),
            ", ".join(gate.get("blocking_gates") or []),
        )
        return 1

    logger.info("EVAL GATE PASSED: grade=%s", card.get("overall_grade"))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--summary", default=str(SUMMARY_PATH))
    parser.add_argument("--card", default=str(CARD_PATH))
    args = parser.parse_args()
    sys.exit(run(Path(args.summary), Path(args.card)))
