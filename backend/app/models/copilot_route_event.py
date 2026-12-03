"""One row per Copilot request: which lane / model tier / model the router
picked and what it cost (app.services.copilot.route_log).

No question or answer text is stored.  SQLite-compatible column types (tests).
"""
import logging

from sqlalchemy import Boolean, Column, DateTime, Float, Index, Integer, String
from sqlalchemy.sql import func

from app.db.database import Base


logger = logging.getLogger(__name__)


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
    # plan-aware routing: paid | free_model | free_control (NULL = not routed by plan: eval / system / older rows)
    plan_bucket = Column(String(16), nullable=True)
    fallback_used = Column(Boolean, nullable=True)       # answered by a model other than the chain's first
    truncated = Column(Boolean, nullable=True)           # answer empty or cut by the token cap (plan routing on)

    __table_args__ = (
        Index("ix_copilot_route_events_ts_lane", "ts", "lane"),
    )


NEW_COLUMNS = (("plan_bucket", "VARCHAR(16)"), ("fallback_used", "BOOLEAN"), ("truncated", "BOOLEAN"))


def ensure_copilot_route_event_columns(engine) -> list:
    """Idempotently add the columns introduced after the table was first created
    (create_all never alters an existing table).  Called on startup (app.main)."""
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    if not insp.has_table(CopilotRouteEvent.__tablename__):
        return []
    have = {c["name"] for c in insp.get_columns(CopilotRouteEvent.__tablename__)}
    added = []
    for name, ddl_type in NEW_COLUMNS:
        if name in have:
            continue
        ddl = f"ALTER TABLE {CopilotRouteEvent.__tablename__} ADD COLUMN "
        ddl += f"IF NOT EXISTS {name} {ddl_type}" if engine.dialect.name == "postgresql" else f"{name} {ddl_type}"
        try:
            with engine.begin() as conn:
                if engine.dialect.name == "postgresql":
                    # ADD COLUMN waits for an ACCESS EXCLUSIVE lock behind any long reader: give up after 3 s
                    # (the next start retries) rather than queue every query behind it
                    conn.execute(text("SET LOCAL lock_timeout = '3s'"))
                conn.execute(text(ddl))
            added.append(name)
        except Exception as exc:  # noqa: BLE001
            if "lock" in str(exc).lower() and "timeout" in str(exc).lower():
                logger.warning("copilot_route_events: lock timeout adding %s; will retry on the next start", name)
                continue
            raise
    return added
