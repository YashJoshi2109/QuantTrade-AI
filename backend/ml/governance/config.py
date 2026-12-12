"""Gate configuration: load, validate, hash, and enforce change approval.

``configs/promotion_gates.yaml`` is the only place a promotion threshold is
defined. This module refuses to hand out a configuration that

* does not match the schema (wrong gate count, unknown ids, missing thresholds),
* moves a pinned production minimum (``PRODUCTION_MINIMUMS``), or
* has a content hash with no approval record in
  ``configs/promotion_gates.approvals.json``.

All three raise; nothing falls back to a default. Pure Python + PyYAML: this
module is imported by API code paths and must stay light (no numpy / pandas).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml

SCHEMA_VERSION = 1
FRAMEWORK = "ml.governance"
N_GATES = 11

CONFIG_DIR = Path(__file__).resolve().parents[2] / "configs"
CONFIG_PATH = CONFIG_DIR / "promotion_gates.yaml"
APPROVALS_PATH = CONFIG_DIR / "promotion_gates.approvals.json"

# Gate id -> the evidence section it reads. The order is the report order.
GATE_INPUTS = {
    "G01_walk_forward_validation": "walk_forward",
    "G02_leakage_prevention": "leakage",
    "G03_survivorship_bias_control": "universe",
    "G04_directional_accuracy": "metrics",
    "G05_information_coefficient": "metrics",
    "G06_ic_consistency": "metrics",
    "G07_cost_adjusted_performance": "cost",
    "G08_benchmark_comparison": "benchmark",
    "G09_concentration_limits": "concentration",
    "G10_regime_robustness": "regimes",
    "G11_robustness_reruns": "robustness",
}

# Threshold keys every gate must define (nothing is defaulted in code).
GATE_THRESHOLD_KEYS = {
    "G01_walk_forward_validation": ("min_folds", "min_gap_horizon_multiple"),
    "G02_leakage_prevention": ("max_feature_timing_violations", "max_label_timing_violations",
                               "max_abs_placebo_ic"),
    "G03_survivorship_bias_control": ("require_point_in_time", "min_delisted_securities"),
    "G04_directional_accuracy": ("min_directional_accuracy",),
    "G05_information_coefficient": ("min_information_coefficient",),
    "G06_ic_consistency": ("min_ic_hit_rate",),
    "G07_cost_adjusted_performance": ("required_execution", "min_base_cost_bps_per_side",
                                      "min_net_cumulative_return",
                                      "min_net_sharpe", "required_sensitivity_bps"),
    "G08_benchmark_comparison": ("require_beats_cumulative_return", "require_beats_sharpe",
                                 "require_drawdown_not_deeper", "require_naive_benchmark_edge"),
    "G09_concentration_limits": ("max_symbol_frequency", "max_symbol_return_contribution",
                                 "max_sector_return_contribution"),
    "G10_regime_robustness": ("min_correction_ic", "min_regime_positive_fraction"),
    "G11_robustness_reruns": ("min_runs", "min_run_net_sharpe"),
}

# The production minimums. They were the deployed auto-promote thresholds
# before this framework (infra/ml-pipeline-stack.yaml: PROMOTE_DA_THRESHOLD
# '0.54', PROMOTE_IC_THRESHOLD '0.05'). The config must state exactly these
# values: neither looser nor tighter. Moving one takes a change to this
# constant (code review) AND a new approval record.
PRODUCTION_MINIMUMS = {
    ("G04_directional_accuracy", "min_directional_accuracy"): 0.54,
    ("G05_information_coefficient", "min_information_coefficient"): 0.05,
}


class GateConfigError(ValueError):
    """The gate configuration is malformed."""


class ProductionMinimumViolation(GateConfigError):
    """The config states a production minimum other than the pinned value."""


class UnapprovedThresholdChange(GateConfigError):
    """The config's content hash has no approval record."""


@dataclass(frozen=True)
class GateSpec:
    id: str
    title: str
    rule: str
    input: str
    thresholds: dict


@dataclass(frozen=True)
class GateConfig:
    schema_version: int
    framework_version: str
    pass_policy: str
    gates: tuple
    sha256: str
    approval: Optional[dict]

    @property
    def approved(self) -> bool:
        """True only when a reviewer has recorded an approval for this exact
        content. A "proposed" record lets gates be evaluated, not promoted."""
        return bool(self.approval) and self.approval.get("status") == "approved"

    def gate(self, gate_id: str) -> GateSpec:
        for g in self.gates:
            if g.id == gate_id:
                return g
        raise KeyError(gate_id)

    def threshold(self, gate_id: str, key: str) -> Any:
        return self.gate(gate_id).thresholds[key]

    def thresholds(self) -> dict:
        return {g.id: dict(g.thresholds) for g in self.gates}


def canonical_json(obj: Any) -> str:
    """Deterministic JSON: sorted keys, no whitespace, NaN / inf rejected."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str)


def sha256_json(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def content_hash(raw: dict) -> str:
    """Hash of the parsed config: comments and formatting do not change it,
    any value (threshold, rule text, gate id, version) does."""
    return sha256_json(raw)


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _validate(raw: Any) -> tuple:
    if not isinstance(raw, dict):
        raise GateConfigError("gate config must be a mapping")
    if raw.get("schema_version") != SCHEMA_VERSION:
        raise GateConfigError(
            f"unsupported schema_version {raw.get('schema_version')!r} (supported: {SCHEMA_VERSION})")
    if raw.get("framework") != FRAMEWORK:
        raise GateConfigError(f"framework must be {FRAMEWORK!r}")
    fv = raw.get("framework_version")
    if not isinstance(fv, str) or not fv.strip():
        raise GateConfigError("framework_version must be a non-empty string")
    if raw.get("pass_policy") != "all_gates_required":
        raise GateConfigError("pass_policy must be 'all_gates_required'")
    gates = raw.get("gates")
    if not isinstance(gates, list) or len(gates) != N_GATES:
        n = len(gates) if isinstance(gates, list) else 0
        raise GateConfigError(f"the framework has exactly {N_GATES} gates; the config defines {n}")
    ids = [g.get("id") if isinstance(g, dict) else None for g in gates]
    if ids != list(GATE_INPUTS):
        raise GateConfigError(f"gate ids / order must be {list(GATE_INPUTS)}; got {ids}")
    specs = []
    for g in gates:
        gid = g["id"]
        for k in ("title", "rule"):
            if not isinstance(g.get(k), str) or not g[k].strip():
                raise GateConfigError(f"{gid}: '{k}' must be a non-empty string")
        if g.get("input") != GATE_INPUTS[gid]:
            raise GateConfigError(f"{gid}: input must be {GATE_INPUTS[gid]!r}")
        th = g.get("thresholds")
        if not isinstance(th, dict):
            raise GateConfigError(f"{gid}: thresholds must be a mapping")
        want = set(GATE_THRESHOLD_KEYS[gid])
        if set(th) != want:
            raise GateConfigError(f"{gid}: thresholds must be exactly {sorted(want)}; got {sorted(th)}")
        for k, v in th.items():
            if k.startswith("require_"):
                if v is not True:
                    raise GateConfigError(f"{gid}.{k} must be true (a required check cannot be switched off)")
            elif k == "required_execution":
                if not isinstance(v, str) or not v.strip():
                    raise GateConfigError(f"{gid}.{k} must be a non-empty string")
            elif k == "required_sensitivity_bps":
                if not isinstance(v, list) or not v or not all(_is_number(x) and x > 0 for x in v):
                    raise GateConfigError(f"{gid}.{k} must be a non-empty list of positive numbers")
            elif not _is_number(v):
                raise GateConfigError(f"{gid}.{k} must be a number")
        specs.append(GateSpec(id=gid, title=g["title"].strip(), rule=" ".join(g["rule"].split()),
                              input=g["input"], thresholds=dict(th)))
    for (gid, key), pinned in PRODUCTION_MINIMUMS.items():
        got = next(s for s in specs if s.id == gid).thresholds[key]
        if got != pinned:
            raise ProductionMinimumViolation(
                f"{gid}.{key} is {got!r} in the config but the production minimum is pinned at {pinned!r}. "
                "A production minimum cannot be changed by editing the config: see docs/ML_MODEL_GOVERNANCE.md.")
    return tuple(specs)


def read_raw(path: Path | str = CONFIG_PATH) -> dict:
    p = Path(path)
    if not p.exists():
        raise GateConfigError(f"gate config not found: {p}")
    raw = yaml.safe_load(p.read_text())
    if not isinstance(raw, dict):
        raise GateConfigError(f"gate config {p} is not a mapping")
    return raw


def read_approvals(path: Path | str = APPROVALS_PATH) -> list:
    p = Path(path)
    if not p.exists():
        return []
    data = json.loads(p.read_text())
    if not isinstance(data, dict) or not isinstance(data.get("approvals"), list):
        raise GateConfigError(f"approvals file {p} is malformed")
    return data["approvals"]


def _flat_thresholds(raw: dict) -> dict:
    out = {}
    for g in raw.get("gates") or []:
        if isinstance(g, dict):
            for k, v in (g.get("thresholds") or {}).items():
                out[f"{g.get('id')}.{k}"] = v
    return out


def threshold_diff(old: dict, new: dict) -> dict:
    """{key: [old, new]} for every threshold that differs (None = absent)."""
    return {k: [old.get(k), new.get(k)] for k in sorted(set(old) | set(new)) if old.get(k) != new.get(k)}


def _valid_approval(a: Any) -> bool:
    """A record is "approved" (needs who, when and the review reference) or
    "proposed" (states the content awaiting review; never allows promotion)."""
    if not isinstance(a, dict) or a.get("status") not in ("approved", "proposed"):
        return False
    need = ["config_sha256", "framework_version"]
    if a["status"] == "approved":
        need += ["approved_by", "approved_at", "reference"]
    return all(isinstance(a.get(k), str) and a[k].strip() for k in need)


def find_approval(raw: dict, approvals: list) -> Optional[dict]:
    """The approval record for this exact config content. Only the newest
    record counts: re-instating an older config needs a new approval too."""
    if not approvals:
        return None
    last = approvals[-1]
    if not _valid_approval(last):
        return None
    if last["config_sha256"] != content_hash(raw) or last["framework_version"] != raw.get("framework_version"):
        return None
    return last


def load_config(path: Path | str = CONFIG_PATH, approvals_path: Path | str = APPROVALS_PATH,
                *, require_approval: bool = True) -> GateConfig:
    """Load the gate config. Raises on a malformed config, a moved production
    minimum, or (unless ``require_approval=False``, used only to prepare an
    approval) a content hash without an approval record."""
    raw = read_raw(path)
    specs = _validate(raw)
    digest = content_hash(raw)
    approvals = read_approvals(approvals_path)
    approval = find_approval(raw, approvals)
    if approval is None and require_approval:
        last = approvals[-1] if approvals and isinstance(approvals[-1], dict) else {}
        diff = threshold_diff(last.get("thresholds") or {}, _flat_thresholds(raw))
        raise UnapprovedThresholdChange(
            f"gate config {Path(path).name} (sha256 {digest[:16]}) has no approval record in "
            f"{Path(approvals_path).name}. Last approved sha256: {str(last.get('config_sha256', 'none'))[:16]}. "
            f"Threshold changes since the last approval: "
            f"{diff or 'none (rule text, gate list or version changed)'}. "
            "Record a reviewed approval with `python -m ml.governance approve-config` in the same pull request.")
    return GateConfig(schema_version=raw["schema_version"], framework_version=raw["framework_version"],
                      pass_policy=raw["pass_policy"], gates=specs, sha256=digest, approval=approval)


def approve(*, approved_by: str, reference: str, summary: str, path: Path | str = CONFIG_PATH,
            approvals_path: Path | str = APPROVALS_PATH, now: Optional[datetime] = None) -> dict:
    """Append an approval record for the current config content. The config
    must still be valid (a moved production minimum is refused here too)."""
    for name, v in (("approved_by", approved_by), ("reference", reference), ("summary", summary)):
        if not isinstance(v, str) or not v.strip():
            raise GateConfigError(f"an approval needs a non-empty {name}")
    raw = read_raw(path)
    _validate(raw)
    approvals = read_approvals(approvals_path)
    prev = approvals[-1] if approvals and isinstance(approvals[-1], dict) else {}
    flat = _flat_thresholds(raw)
    if approvals and isinstance(approvals[-1], dict) and approvals[-1].get("status") == "proposed":
        # A proposal is superseded by the decision on it; compare against the last approved content.
        approvals = approvals[:-1]
        prev = next((x for x in reversed(approvals) if isinstance(x, dict) and x.get("status") == "approved"), {})
    entry = {
        "status": "approved",
        "config_sha256": content_hash(raw),
        "framework_version": raw["framework_version"],
        "approved_by": approved_by.strip(),
        "approved_at": (now or datetime.now(timezone.utc)).isoformat(),
        "reference": reference.strip(),
        "summary": summary.strip(),
        "previous_config_sha256": prev.get("config_sha256"),
        "threshold_changes": threshold_diff(prev.get("thresholds") or {}, flat),
        "thresholds": flat,
    }
    approvals.append(entry)
    Path(approvals_path).write_text(json.dumps({"schema_version": 1, "approvals": approvals}, indent=2) + "\n")
    return entry
