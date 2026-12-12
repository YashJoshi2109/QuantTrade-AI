"""Point-in-time data foundation: coverage, data quality, action verification, snapshots.

Offline research data only, like ``app.models.security_master``. This module is
deliberately NOT imported from ``app.models.__init__``: the tables are created
only by ``scripts/create_pit_data_tables.py`` (idempotent, new tables only), so
a deploy does not create them.

Every table is append-only (the ORM refuses UPDATE and DELETE, as for the
security-master tables). State that changes over time is a second row, never
an edit:

* ``pit_coverage_intervals``        a date interval of one security and source that is known complete
* ``pit_coverage_retractions``      "that interval is no longer vouched for", by reference
* ``pit_data_quality_events``       a typed problem over a date interval, with evidence
* ``pit_data_quality_resolutions``  the event was closed or superseded, by reference
* ``pit_action_verifications``      an attestation that one version of a corporate action was verified
* ``pit_snapshots``                 immutable snapshot manifests, keyed by content hash

Three kinds of date, never mixed:

* ``start_date`` / ``end_date``  market dates the row is about (inclusive)
* ``known_at`` / ``resolved_on`` / ``retracted_on`` / ``verified_on``  the date the fact became known
* ``recorded_at``                when this system stored the row (naive UTC, bookkeeping only)
"""
from __future__ import annotations

from sqlalchemy import (Boolean, Column, Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint,
                        event)

from app.db.database import Base
from app.models.security_master import ImmutableRecordError, utcnow_naive


class CoverageInterval(Base):
    """[start_date, end_date] of (security, source, kind) is known complete.

    ``kind`` is ``raw_bars`` (every trading session of the interval has a
    stored raw bar from a verified ingest) or ``action_reconciliation`` (the
    corporate actions of the interval were reconciled against the price
    series; unresolved parts are carved out by open quality events)."""
    __tablename__ = "pit_coverage_intervals"

    id = Column(Integer, primary_key=True)
    security_id = Column(String(16), ForeignKey("security_master.security_id"), nullable=False)
    source = Column(String(60), nullable=False)               # raw vendor series, e.g. alpaca:sip:raw
    kind = Column(String(24), nullable=False)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    n_sessions = Column(Integer, nullable=False)
    calendar_version = Column(String(64), nullable=False)     # the calendar the sessions were counted with
    known_at = Column(Date, nullable=False)
    evidence = Column(Text, nullable=False)                   # JSON
    interval_key = Column(String(200), nullable=False)
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (
        UniqueConstraint("interval_key", name="uq_pit_coverage_interval_key"),
        Index("ix_pit_coverage_lookup", "security_id", "source", "kind", "start_date"),
    )


class CoverageRetraction(Base):
    """A coverage interval is withdrawn from ``retracted_on`` on. The interval row stays."""
    __tablename__ = "pit_coverage_retractions"

    id = Column(Integer, primary_key=True)
    coverage_id = Column(Integer, ForeignKey("pit_coverage_intervals.id"), nullable=False)
    retracted_on = Column(Date, nullable=False)
    reason = Column(Text, nullable=False)
    evidence = Column(Text)
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (UniqueConstraint("coverage_id", name="uq_pit_coverage_retraction"),)


class DataQualityEvent(Base):
    """A typed data-quality problem over [start_date, end_date] of one security.

    ``blocking`` events are quality exclusions: consumers must not use the
    interval while the event is open. An event is open on date D when
    ``known_at <= D`` and it has no resolution with ``resolved_on <= D``."""
    __tablename__ = "pit_data_quality_events"

    id = Column(Integer, primary_key=True)
    security_id = Column(String(16), ForeignKey("security_master.security_id"), nullable=False)
    source = Column(String(60), nullable=False)
    event_type = Column(String(40), nullable=False)
    blocking = Column(Boolean, nullable=False)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    known_at = Column(Date, nullable=False)                   # the date the problem was opened
    reason = Column(Text, nullable=False)
    evidence = Column(Text, nullable=False)                   # JSON
    event_key = Column(String(240), nullable=False)
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (
        UniqueConstraint("event_key", name="uq_pit_quality_event_key"),
        Index("ix_pit_quality_event_lookup", "security_id", "start_date"),
    )


class DataQualityResolution(Base):
    """An event was closed (the problem is gone) or superseded (another event
    replaces it). One resolution per event; the event row is never edited."""
    __tablename__ = "pit_data_quality_resolutions"

    id = Column(Integer, primary_key=True)
    event_id = Column(Integer, ForeignKey("pit_data_quality_events.id"), nullable=False)
    resolution = Column(String(16), nullable=False)           # closed | superseded
    resolved_on = Column(Date, nullable=False)
    superseded_by_event_id = Column(Integer)
    reason = Column(Text, nullable=False)
    evidence = Column(Text)
    actor = Column(String(120), nullable=False)
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (UniqueConstraint("event_id", name="uq_pit_quality_resolution"),)


class ActionVerification(Base):
    """The verification status of one version of a corporate action. The latest
    row for (security, action_key, action_version) decides:

    * ``verified``                the prices reproduce the reported action
    * ``reported_unconfirmable``  reported, nothing contradicts it, and its price effect is
                                  too small for the prices to confirm; never called verified.
                                  ``evidence`` holds ``return_error_bound`` and the policy version
    * ``revoked``                 an earlier attestation no longer holds"""
    __tablename__ = "pit_action_verifications"

    id = Column(Integer, primary_key=True)
    security_id = Column(String(16), ForeignKey("security_master.security_id"), nullable=False)
    action_key = Column(String(120), nullable=False)
    action_version = Column(Integer, nullable=False)
    status = Column(String(24), nullable=False)               # verified | reported_unconfirmable | revoked
    verified_on = Column(Date, nullable=False)
    method = Column(String(80), nullable=False)
    evidence = Column(Text, nullable=False)                   # JSON
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (Index("ix_pit_action_verification", "security_id", "action_key", "action_version"),)


class SnapshotRecord(Base):
    """An immutable snapshot manifest. ``snapshot_id`` is the SHA-256 of the manifest."""
    __tablename__ = "pit_snapshots"

    snapshot_id = Column(String(64), primary_key=True)
    knowledge_date = Column(Date, nullable=False)
    manifest = Column(Text, nullable=False)                   # canonical JSON
    created_at = Column(DateTime, nullable=False, default=utcnow_naive)


PIT_DATA_TABLES = [CoverageInterval, CoverageRetraction, DataQualityEvent, DataQualityResolution,
                   ActionVerification, SnapshotRecord]


def _refuse(action: str):
    def _listener(mapper, connection, target):
        raise ImmutableRecordError(
            f"{type(target).__name__} rows are append-only; {action} is not allowed. "
            "Record a new row instead."
        )
    return _listener


for _model in PIT_DATA_TABLES:
    event.listen(_model, "before_update", _refuse("UPDATE"))
    event.listen(_model, "before_delete", _refuse("DELETE"))
