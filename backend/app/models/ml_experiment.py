"""ML research tracking: gate-pipeline experiments and the shadow scorer.

* ``ml_experiments``   one row per gate-pipeline run (CI small panel, manual full
                       run, local research): panel sha256, features, seeds,
                       10-point gate vector, metrics. The full JSON artifact is
                       in S3 (``artifact_uri``).
* ``ml_shadow_scores`` daily scores of the best research candidate (never served).
* ``ml_shadow_ic``     realized cross-sectional IC of a score date once its
                       forward window has closed (live, out-of-sample tracking).

New tables only; created by Base.metadata.create_all on startup and by
``scripts/create_ml_experiments_tables.py`` (idempotent).
"""
from sqlalchemy import Boolean, Column, Date, DateTime, Float, Index, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.sql import func

from app.db.database import Base


class MLExperiment(Base):
    __tablename__ = "ml_experiments"

    id = Column(String(64), primary_key=True)                  # gate-<utc ts>-<panel sha[:8]>-<cfg hash>
    kind = Column(String(20), nullable=False, default="gate_run")   # gate_run
    source = Column(String(20), nullable=False, default="local")    # ci_small | manual_full | local
    phase = Column(String(40))
    git_sha = Column(String(40))
    panel_id = Column(String(80))
    panel_sha256 = Column(String(64))
    n_symbols = Column(Integer)
    date_min = Column(String(10))
    date_max = Column(String(10))
    variants = Column(JSON)                 # {variant: {mean_ic, ic_t, placebo_ic, gates_passed, gate_vector}}
    best_variant = Column(String(80))
    gate_vector = Column(JSON)              # 10 booleans, gate order = ml.phase9_ic.GATE_LABELS
    gates_passed = Column(Integer)
    verdict = Column(String(12))            # READY | NOT_READY
    robust = Column(Boolean, default=False)
    mean_ic = Column(Float)
    ic_tstat = Column(Float)
    placebo_ic = Column(Float)
    ff5_residual_ic = Column(Float)
    robustness = Column(JSON)
    metrics = Column(JSON)                  # reported stats (Holm, DSR, ...), backtest summary
    seeds = Column(JSON)
    features = Column(JSON)
    config = Column(JSON)
    artifact_uri = Column(Text)
    runtime_s = Column(Float)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (Index("ix_ml_experiments_created", "created_at"),)


class MLShadowScore(Base):
    __tablename__ = "ml_shadow_scores"

    id = Column(Integer, primary_key=True, autoincrement=True)
    model_id = Column(String(80), nullable=False)               # experiment id + variant
    score_date = Column(Date, nullable=False)
    symbol = Column(String(16), nullable=False)
    score = Column(Float, nullable=False)
    rank_pct = Column(Float)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (UniqueConstraint("model_id", "score_date", "symbol", name="uq_shadow_score"),
                      Index("ix_shadow_scores_date", "model_id", "score_date"))


class MLShadowIC(Base):
    __tablename__ = "ml_shadow_ic"

    id = Column(Integer, primary_key=True, autoincrement=True)
    model_id = Column(String(80), nullable=False)
    score_date = Column(Date, nullable=False)
    horizon = Column(Integer, nullable=False, default=20)
    ic = Column(Float)
    n_names = Column(Integer)
    computed_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (UniqueConstraint("model_id", "score_date", "horizon", name="uq_shadow_ic"),)


ML_EXPERIMENT_TABLES = [MLExperiment, MLShadowScore, MLShadowIC]
