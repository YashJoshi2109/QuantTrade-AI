"""Security lifecycle: ticker rename transitions and their reconciliation.

Offline research data only, like ``app.models.security_master``. This module is
deliberately NOT imported from ``app.models.__init__``: the tables are created
only by ``scripts/create_security_lifecycle_tables.py`` (idempotent, new tables
only), so a deploy does not create them.

Every table is append-only, enforced the same way as the security-master
tables (the ORM refuses UPDATE and DELETE):

* ``security_alias_transitions``        one immutable row per detected rename
* ``security_alias_transition_events``  the audit trail; the state of a
  transition is the ``to_state`` of its last event, never a mutable column
* ``security_alias_quarantined_bars``   bars that failed reconciliation, held
  here and never in ``security_raw_price_bars``

All datetimes are naive UTC.
"""
from __future__ import annotations

from sqlalchemy import (Column, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint,
                        event)

from app.db.database import Base
from app.models.security_master import ImmutableRecordError, utcnow_naive


class AliasTransition(Base):
    """A ticker rename of ONE security: ``old_symbol`` until the session before
    ``effective_date``, ``new_symbol`` from ``effective_date`` on. Registering
    it moves no bar and creates or merges no security."""
    __tablename__ = "security_alias_transitions"

    id = Column(Integer, primary_key=True)
    security_id = Column(String(16), ForeignKey("security_master.security_id"), nullable=False)
    old_symbol = Column(String(32), nullable=False)
    new_symbol = Column(String(32), nullable=False)
    effective_date = Column(Date, nullable=False)             # first trading session of the new alias
    transition_key = Column(String(120), nullable=False)      # security|old|new|effective
    detected_by = Column(String(40), nullable=False)          # registry | vendor_event | manual
    detail = Column(Text)
    created_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (
        UniqueConstraint("transition_key", name="uq_security_alias_transition_key"),
        Index("ix_security_alias_transition_security", "security_id"),
    )


class AliasTransitionEvent(Base):
    """One state change. ``seq`` increases by one per transition; the unique
    constraint makes two writers racing on the same step fail instead of fork."""
    __tablename__ = "security_alias_transition_events"

    id = Column(Integer, primary_key=True)
    transition_id = Column(Integer, ForeignKey("security_alias_transitions.id"), nullable=False)
    seq = Column(Integer, nullable=False)
    from_state = Column(String(16))                           # NULL only for the registration event
    to_state = Column(String(16), nullable=False)
    at = Column(DateTime, nullable=False)
    trigger = Column(String(40), nullable=False)
    attempt = Column(Integer, nullable=False, default=0)      # reconcile attempt within the current cycle
    cycle_started_at = Column(DateTime)                       # first attempt of the current cycle
    next_attempt_not_before = Column(DateTime)                # set while RECONCILING and waiting
    checks = Column(Text)                                     # JSON list of check results
    actor = Column(String(120))                               # who approved (manual approval only)
    detail = Column(Text)

    __table_args__ = (
        UniqueConstraint("transition_id", "seq", name="uq_security_alias_event_seq"),
    )


class AliasQuarantinedBar(Base):
    """A fetched bar of a transition that went to QUARANTINED. Evidence for a
    reviewer; it is never copied into the raw price store from here."""
    __tablename__ = "security_alias_quarantined_bars"

    id = Column(Integer, primary_key=True)
    transition_id = Column(Integer, ForeignKey("security_alias_transitions.id"), nullable=False)
    event_seq = Column(Integer, nullable=False)               # the QUARANTINED event it belongs to
    side = Column(String(8), nullable=False)                  # old | new
    symbol = Column(String(32), nullable=False)
    asof = Column(String(16), nullable=False)
    source = Column(String(40), nullable=False)
    bar_date = Column(Date, nullable=False)
    open = Column(Float, nullable=False)
    high = Column(Float, nullable=False)
    low = Column(Float, nullable=False)
    close = Column(Float, nullable=False)
    volume = Column(Float, nullable=False)
    fetched_at = Column(DateTime, nullable=False)

    __table_args__ = (Index("ix_security_alias_quarantine", "transition_id", "event_seq"),)


SECURITY_LIFECYCLE_TABLES = [AliasTransition, AliasTransitionEvent, AliasQuarantinedBar]


def _refuse(action: str):
    def _listener(mapper, connection, target):
        raise ImmutableRecordError(
            f"{type(target).__name__} rows are append-only; {action} is not allowed. "
            "Record a new event instead."
        )
    return _listener


for _model in SECURITY_LIFECYCLE_TABLES:
    event.listen(_model, "before_update", _refuse("UPDATE"))
    event.listen(_model, "before_delete", _refuse("DELETE"))
