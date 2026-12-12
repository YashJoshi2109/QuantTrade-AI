"""Tables of the bulk backfill work plan. Research database only.

These models use their own declarative base (``ResearchBase``), not the
application's ``Base``: even if a web module imported this file by mistake,
``Base.metadata.create_all`` at app startup could not create them. They are
created by ``python -m data.research_db create`` (table set ``backfill``).

* ``research_backfill_units``     the work plan: one row per unit of work. This
  is a work queue, so its rows ARE updated (state, attempts, lease); it is the
  only mutable research table.
* ``research_backfill_attempts``  append-only log: one row per attempt of a
  unit, with the outcome and the evidence. Never updated.
* ``research_backfill_control``   key/value switches (the pause switch, the
  pinned end date of a plan).

All datetimes are naive UTC.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Column, Date, DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import declarative_base

ResearchBase = declarative_base()

# Unit states.
PENDING = "pending"          # never attempted, or released
IN_FLIGHT = "in_flight"      # claimed by a worker; has a lease
RETRY = "retry"              # failed or unresolved; eligible again at next_attempt_not_before
BLOCKED = "blocked"          # refused by a rule (unverified rename); re-checked later, never counted as a failure
DONE = "done"                # finished; never attempted again
PARKED = "parked"            # exhausted its bound or needs a person; kept with its evidence
STATES = (PENDING, IN_FLIGHT, RETRY, BLOCKED, DONE, PARKED)
ELIGIBLE_STATES = (PENDING, RETRY, BLOCKED)
OUTSTANDING_STATES = (PENDING, IN_FLIGHT, RETRY)     # work a later stage must wait for


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class BackfillUnit(ResearchBase):
    __tablename__ = "research_backfill_units"

    id = Column(Integer, primary_key=True)
    plan_id = Column(String(64), nullable=False)
    stage = Column(String(32), nullable=False)
    unit_key = Column(String(200), nullable=False)            # identity of the unit inside the plan
    source = Column(String(60), nullable=False)               # sec_13f_list | openfigi | registry | alpaca:sip:raw | ...
    security_id = Column(String(16))                          # raw_bars units
    group_key = Column(String(120))                           # units with the same key may share one vendor request
    payload = Column(Text, nullable=False, default="{}")      # JSON: identifier batch, request symbol, asof ...
    start_date = Column(Date)
    end_date = Column(Date)
    state = Column(String(16), nullable=False, default=PENDING)
    attempts = Column(Integer, nullable=False, default=0)     # failed attempts (error, rate limit)
    unresolved_attempts = Column(Integer, nullable=False, default=0)   # empty answers (empty_200, not listed yet)
    last_outcome = Column(String(40))
    last_detail = Column(Text)
    evidence = Column(Text)                                   # JSON of the last attempt's evidence
    next_attempt_not_before = Column(DateTime)
    lease_owner = Column(String(80))
    lease_expires_at = Column(DateTime)
    calls = Column(Integer, nullable=False, default=0)        # vendor requests spent on this unit, all attempts
    rows_written = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, nullable=False, default=utcnow_naive)
    updated_at = Column(DateTime, nullable=False, default=utcnow_naive)
    finished_at = Column(DateTime)

    __table_args__ = (
        UniqueConstraint("plan_id", "unit_key", name="uq_research_backfill_unit_key"),
        Index("ix_research_backfill_claim", "plan_id", "stage", "state", "next_attempt_not_before"),
    )


class BackfillAttempt(ResearchBase):
    __tablename__ = "research_backfill_attempts"

    id = Column(Integer, primary_key=True)
    unit_id = Column(Integer, nullable=False)
    plan_id = Column(String(64), nullable=False)
    stage = Column(String(32), nullable=False)
    finished_at = Column(DateTime, nullable=False, default=utcnow_naive)
    outcome = Column(String(40), nullable=False)
    state_after = Column(String(16), nullable=False)
    detail = Column(Text)
    evidence = Column(Text)
    calls = Column(Integer, nullable=False, default=0)
    rows_written = Column(Integer, nullable=False, default=0)
    worker = Column(String(80))

    __table_args__ = (
        Index("ix_research_backfill_attempt_unit", "unit_id"),
        Index("ix_research_backfill_attempt_time", "plan_id", "finished_at"),
    )


class BackfillControl(ResearchBase):
    __tablename__ = "research_backfill_control"

    key = Column(String(120), primary_key=True)
    value = Column(Text, nullable=False, default="")
    reason = Column(Text)
    updated_at = Column(DateTime, nullable=False, default=utcnow_naive)


BACKFILL_TABLES = [BackfillUnit, BackfillAttempt, BackfillControl]
