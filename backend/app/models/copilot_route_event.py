"""One row per Copilot request: which lane / model tier / model the router
picked and what it cost (app.services.copilot.route_log).

No question or answer text is stored.  SQLite-compatible column types (tests).
"""
from sqlalchemy import Boolean, Column, DateTime, Float, Index, Integer, String
from sqlalchemy.sql import func

from app.db.database import Base


class CopilotRouteEvent(Base):
    __tablename__ = "copilot_route_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    ts = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    user_id = Column(Integer, nullable=True, index=True)
    conversation_id = Column(String(64), nullable=True)
    request_id = Column(String(64), nullable=True)
    lane = Column(String(32), nullable=False)
    tier = Column(String(16), nullable=True)            # fast | standard | deep | NULL (no model)
    model = Column(String(120), nullable=True)
    provider = Column(String(32), nullable=True)
    reason = Column(String(200), nullable=True)
    latency_ms = Column(Integer, nullable=True)
    input_tokens = Column(Integer, nullable=False, default=0)
    output_tokens = Column(Integer, nullable=False, default=0)
    cost_usd = Column(Float, nullable=True)
    postcheck_ok = Column(Boolean, nullable=True)
    cache_status = Column(String(16), nullable=False, default="none")   # none | hit | miss (answer cache)
    refusal = Column(String(32), nullable=True)
    error = Column(String(64), nullable=True)

    __table_args__ = (
        Index("ix_copilot_route_events_ts_lane", "ts", "lane"),
    )
