"""Training configuration — YAML-driven, explicit, no magic."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional

import yaml

from ml.constants import (
    FEATURE_COLUMNS, SYMBOL_TIERS, TIER_1_SYMBOLS,
    DEFAULT_SEQ_LEN, DEFAULT_HIDDEN_SIZE, DEFAULT_NUM_LAYERS, DEFAULT_DROPOUT,
    DEFAULT_CHECKPOINT_DIR, DEFAULT_CACHE_DIR, DEFAULT_HORIZONS,
)


@dataclass
class TrainConfig:
    # ── Data ───────────────────────────────────────────────────────────
    symbols: list[str] = field(default_factory=list)
    symbol_tier: str = "tier_1"
    data_period: str = "max"
    cache_dir: str = str(DEFAULT_CACHE_DIR)

    # ── Features ───────────────────────────────────────────────────────
    feature_columns: list[str] = field(default_factory=lambda: list(FEATURE_COLUMNS))
    target_mode: str = "log_return"  # log_return | binary_direction
    seq_len: int = DEFAULT_SEQ_LEN
    horizons: list[int] = field(default_factory=lambda: list(DEFAULT_HORIZONS))

    # ── Model ──────────────────────────────────────────────────────────
    hidden_size: int = DEFAULT_HIDDEN_SIZE
    num_layers: int = DEFAULT_NUM_LAYERS
    dropout: float = DEFAULT_DROPOUT
    num_attention_heads: int = 4
    num_encoder_blocks: int = 2      # Transformer encoder blocks after LSTM

    # ── Loss ───────────────────────────────────────────────────────────
    use_hybrid_loss: bool = True      # alpha*MSE + (1-alpha)*BCE(direction)
    hybrid_loss_alpha: float = 0.6   # weight on MSE component
    hybrid_loss_scale: float = 20.0  # sigmoid scale for BCE component

    # ── Scaler ─────────────────────────────────────────────────────────
    scaler_type: str = "robust"  # standard | minmax | robust

    # ── Training ───────────────────────────────────────────────────────
    epochs: int = 100
    batch_size: int = 64
    learning_rate: float = 1e-3
    weight_decay: float = 1e-4
    grad_clip_norm: float = 1.0
    early_stopping_patience: int = 15
    early_stopping_min_epochs: int = 10  # warmup: don't allow early stop before this epoch
    lr_scheduler: str = "one_cycle"  # one_cycle | cosine | reduce_on_plateau

    # ── Validation ─────────────────────────────────────────────────────
    val_days: int = 63    # ~3 months
    test_days: int = 63

    # ── Walk-forward ───────────────────────────────────────────────────
    walk_forward: bool = False
    wf_train_days: int = 1260   # 5 years
    wf_retrain_every: int = 252  # 1 year
    wf_expanding: bool = True

    # ── Phase 1: Thresholded direction / neutral-zone filtering ────────
    use_thresholded_direction: bool = False
    direction_threshold_bps: dict = field(default_factory=lambda: {7: 50})
    drop_neutral_samples: bool = True

    # ── Phase 1: Validation mode ───────────────────────────────────────
    validation_mode: str = "days"   # days | ratio
    train_ratio: float = 0.70
    val_ratio: float = 0.15
    test_ratio: float = 0.15

    # ── Phase 1: Composite early stopping ─────────────────────────────
    early_stopping_metric: str = "composite"  # composite | directional_accuracy | spearman_ic
    composite_da_weight: float = 0.30
    composite_ic_weight: float = 0.50
    composite_precision_weight: float = 0.20

    # ── Phase 2: LightGBM baseline ─────────────────────────────────────
    use_lightgbm_baseline: bool = False
    lgbm_n_estimators: int = 300
    lgbm_max_depth: int = 6
    lgbm_learning_rate: float = 0.05
    lgbm_num_leaves: int = 31
    lgbm_max_train_samples: int = 200_000

    # ── Output ─────────────────────────────────────────────────────────
    checkpoint_dir: str = str(DEFAULT_CHECKPOINT_DIR)
    experiment_name: str = "default"

    # ── Portfolio / evaluation ─────────────────────────────────────────
    transaction_cost_bps: float = 10.0  # basis points per trade
    slippage_bps: float = 5.0
    top_k_long: int = 20               # long-only portfolio size

    # ── Phase 3: Walk-forward parameters ──────────────────────────────
    wf_test_days: int = 63             # test window per fold (trading days)
    promo_min_ic: float = 0.03         # minimum mean fold Spearman IC for promotion
    promo_min_ic_hit_rate: float = 0.55  # minimum IC > 0 day fraction for promotion

    # ── Phase 4: Risk control parameters ──────────────────────────────
    max_sector_weight: float = 0.25       # max fraction of portfolio in one GICS sector
    max_industry_weight: float = 0.15     # max fraction of portfolio in one GICS industry
    min_sector_count: int = 4             # min symbols per sector for sector-neutral backtest
    promo_max_symbol_freq: float = 0.40   # max fraction of periods a single symbol appears in top-K
    promo_max_sector_contribution: float = 0.35  # max fraction of return from one sector

    # ── Phase 5: Symbol concentration control ─────────────────────────
    max_symbol_rebalance_frequency: float = 0.40
    max_consecutive_rebalances_per_symbol: int = 3
    max_slots_per_symbol_rolling_window: int = 3
    max_slots_per_symbol_rolling_periods: int = 6

    # ── Phase 5: Regime-aware features ────────────────────────────────
    use_regime_features: bool = False
    use_vix_features: bool = False

    # ── Phase 5: Regime halt ───────────────────────────────────────────
    enable_regime_halt: bool = False
    regime_halt_spy_20d_return_threshold: float = -0.05
    regime_halt_vol_threshold: float = 0.30
    regime_halt_action: str = "skip_new_entries"

    # ── Phase 6: Overlay parameters ────────────────────────────────────────
    overlay_vol_scale_high_vol: float = 0.75
    overlay_vol_scale_correction: float = 0.50
    overlay_dd_scale_threshold_mild: float = -0.08
    overlay_dd_scale_threshold_severe: float = -0.12
    overlay_dd_scale_mild: float = 0.50
    run_feature_ablation: bool = False
    rebuild_max_period_cache: bool = False
    min_symbols_for_7y_wf: int = 150

    # ── Phase 7: Final targeted research ──────────────────────────────────────
    p7_strict_max_consecutive: int = 2
    p7_strict_max_rolling_9: int = 3
    p7_min_sector_count: int = 5
    p7_run_history_check: bool = False

    # ── Phase 8: Final confirmation ────────────────────────────────────────────
    max_single_symbol_weight: float = 0.05  # max position weight; rest to cash

    def get_threshold_bps(self, horizon: int) -> int:
        """Return neutral-zone threshold in bps for a given horizon. 0 = disabled."""
        if not self.use_thresholded_direction:
            return 0
        thresholds = self.direction_threshold_bps or {}
        # Support both int and string keys (YAML may load either)
        return int(thresholds.get(horizon) or thresholds.get(str(horizon)) or 0)

    def resolve_symbols(self) -> list[str]:
        """Return final symbol list: explicit symbols override tier."""
        if self.symbols:
            return self.symbols
        return SYMBOL_TIERS.get(self.symbol_tier, TIER_1_SYMBOLS)

    def config_hash(self) -> str:
        """SHA256 of config for reproducibility tracking."""
        d = asdict(self)
        return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()[:16]

    @classmethod
    def from_yaml(cls, path: str | Path) -> TrainConfig:
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"Config not found: {path}")
        with open(path) as f:
            raw = yaml.safe_load(f) or {}
        # Flatten nested sections if present
        flat: dict = {}
        for k, v in raw.items():
            if isinstance(v, dict):
                flat.update(v)
            else:
                flat[k] = v
        # Only pass known fields
        known = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in flat.items() if k in known}
        return cls(**filtered)

    def to_yaml(self, path: str | Path) -> None:
        with open(path, "w") as f:
            yaml.dump(asdict(self), f, default_flow_style=False, sort_keys=False)
