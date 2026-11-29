"""
Nightly end-of-day verification results (app.services.eod_verify).

``eod_verification_runs``    one row per verification run for an NYSE session:
                             status ``running`` while it works, then ``ok`` (no
                             warning or critical issue), ``issues`` or ``failed``
                             (the run itself crashed). ``counts`` holds what was
                             checked and the issue totals per severity / kind.
``eod_verification_issues``  one row per finding: severity critical | warning |
                             info, a kind (missing_bar, close_mismatch,
                             realized_pnl_mismatch, ...), the ticker and/or
                             portfolio it concerns, expected vs actual values
                             (when numeric) and a human-readable detail.

Created by Base.metadata.create_all on startup (new tables, nothing altered), or
by scripts/create_eod_verification_tables.py.
Rollback: DROP TABLE IF EXISTS eod_verification_issues, eod_verification_runs;
"""
from sqlalchemy import JSON, Column, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.sql import func

from app.db.database import Base

RUN_RUNNING, RUN_OK, RUN_ISSUES, RUN_FAILED = "running", "ok", "issues", "failed"
CRITICAL, WARNING, INFO = "critical", "warning", "info"
SEVERITIES = (CRITICAL, WARNING, INFO)


class EodVerificationRun(Base):
    __tablename__ = "eod_verification_runs"

    id = Column(Integer, primary_key=True)
    session_date = Column(Date, nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    finished_at = Column(DateTime(timezone=True), nullable=True)
    # running | ok | issues | failed
    status = Column(String(16), nullable=False, default=RUN_RUNNING)
    counts = Column(JSON, nullable=True)

    __table_args__ = (
        Index("ix_eod_verification_runs_session", "session_date", "started_at"),
    )


class EodVerificationIssue(Base):
    __tablename__ = "eod_verification_issues"

    id = Column(Integer, primary_key=True)
    run_id = Column(Integer, ForeignKey("eod_verification_runs.id", ondelete="CASCADE"), nullable=False)
    severity = Column(String(16), nullable=False)
    kind = Column(String(48), nullable=False)
    ticker = Column(String(16), nullable=True)
    portfolio_id = Column(Integer, nullable=True)
    expected = Column(Float, nullable=True)
    actual = Column(Float, nullable=True)
    detail = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_eod_verification_issues_run", "run_id", "severity"),
    )
