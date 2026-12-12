"""
AI stock briefs: one nightly, cited summary per ticker (app.services.stock_briefs).

``stock_briefs``      one row per (symbol, batch run). Created ``pending`` when the
                      request is submitted to the Message Batches API, holding the
                      exact facts the model was shown (``facts_json``) so the
                      postcheck can validate citations and numbers when results
                      arrive. It becomes ``published`` (passed every check) or
                      ``rejected`` / ``errored``; ``facts_json`` is then cleared and
                      only the cited sources are kept (``citations_json``).
``stock_brief_runs``  one row per nightly batch: status, budget, reserved and real
                      cost, counts. Drives the admin console card.

Created by Base.metadata.create_all on startup (new tables, nothing altered).
Rollback: DROP TABLE IF EXISTS stock_briefs, stock_brief_runs;
"""
from sqlalchemy import JSON, Column, DateTime, Float, Index, Integer, String, Text
from sqlalchemy.sql import func

from app.db.database import Base


class StockBrief(Base):
    __tablename__ = "stock_briefs"

    id = Column(Integer, primary_key=True)
    symbol = Column(String(12), nullable=False)
    run_id = Column(Integer, nullable=True)
    # pending | published | rejected | errored
    status = Column(String(16), nullable=False, default="pending")
    as_of = Column(DateTime(timezone=True), nullable=False)          # when the context pack was built
    model = Column(String(64), nullable=False)
    input_hash = Column(String(64), nullable=False)
    bullets_json = Column(JSON, nullable=True)       # [{topic, text, citations: [id]}]
    changed_json = Column(JSON, nullable=True)       # {text, citations: [id]}
    citations_json = Column(JSON, nullable=True)     # {id: source chip payload} (cited facts only)
    facts_json = Column(JSON, nullable=True)         # facts shown to the model (cleared after the check)
    snapshot_json = Column(JSON, nullable=True)      # key metrics, diffed by the next night's brief
    reject_reason = Column(Text, nullable=True)
    input_tokens = Column(Integer, nullable=False, default=0)
    output_tokens = Column(Integer, nullable=False, default=0)
    cache_read_tokens = Column(Integer, nullable=False, default=0)
    cache_write_tokens = Column(Integer, nullable=False, default=0)
    cost_usd = Column(Float, nullable=False, default=0.0)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    published_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_stock_briefs_symbol_status", "symbol", "status", "as_of"),
        Index("ix_stock_briefs_run", "run_id"),
    )


class StockBriefRun(Base):
    __tablename__ = "stock_brief_runs"

    id = Column(Integer, primary_key=True)
    # submitted | ended | skipped | failed
    status = Column(String(16), nullable=False, default="submitted")
    batch_id = Column(String(128), nullable=True)
    model = Column(String(64), nullable=False)
    budget_usd = Column(Float, nullable=False, default=0.0)
    reserved_usd = Column(Float, nullable=False, default=0.0)
    cost_usd = Column(Float, nullable=False, default=0.0)
    reservation_json = Column(JSON, nullable=True)   # ai_guard counter keys, to reconcile after restarts
    symbols_considered = Column(Integer, nullable=False, default=0)
    submitted = Column(Integer, nullable=False, default=0)
    unchanged = Column(Integer, nullable=False, default=0)
    published = Column(Integer, nullable=False, default=0)
    rejected = Column(Integer, nullable=False, default=0)
    errored = Column(Integer, nullable=False, default=0)
    note = Column(Text, nullable=True)
    started_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("ix_stock_brief_runs_status", "status", "started_at"),)
