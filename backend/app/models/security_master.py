"""Security master: immutable internal security IDs and append-only history.

Offline research data only (``backend/data/security_master``). Nothing in the
web request path reads these tables, and this module is deliberately NOT
imported from ``app.models.__init__``: the tables are created only by
``scripts/create_security_master_tables.py`` (idempotent, new tables only), so
a deploy does not create them as a side effect of ``Base.metadata.create_all``.

Why not the existing ``symbols`` table: ``symbols.symbol`` is UNIQUE, so one
row is one ticker string. A ticker that is renamed gets a second row for the
same company, and a ticker that is reused by a different company keeps the old
row. It identifies a ticker, not a security over time. ``security_master`` is
keyed by an ID that carries no ticker, name, exchange or CUSIP; those live in
``security_identifier_mappings`` as dated rows.

Every table here is append-only. Corrections are new versions, never updates:

* ``security_identifier_mappings``  version per (security, identifier, valid_from)
* ``security_raw_price_bars``       version per (security, source, bar_date)
* ``security_corporate_actions``    version per (security, action_key)
* ``security_history_status``       one row per piece of evidence

The ORM refuses UPDATE and DELETE on all of them (``ImmutableRecordError``).
That guard is at the ORM layer; raw SQL bypasses it, so production use should
add database-level protection (revoke UPDATE/DELETE or a trigger).

All ``recorded_at`` / ``created_at`` columns are naive UTC.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (Boolean, Column, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text,
                        UniqueConstraint, event)

from app.db.database import Base


class ImmutableRecordError(RuntimeError):
    """Raised when code tries to UPDATE or DELETE an append-only row."""


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class SecurityIdAllocation(Base):
    """Monotonic allocator for security IDs. One row per ID ever issued.

    AUTOINCREMENT on SQLite and a sequence on PostgreSQL never hand out a
    number twice, even if a later row is removed by raw SQL."""
    __tablename__ = "security_id_allocations"
    __table_args__ = {"sqlite_autoincrement": True}

    id = Column(Integer, primary_key=True, autoincrement=True)
    allocated_at = Column(DateTime, nullable=False, default=utcnow_naive)


class Security(Base):
    """One row per security for its whole life. Carries no mutable attribute."""
    __tablename__ = "security_master"

    security_id = Column(String(16), primary_key=True)        # QS000000001
    origin_source = Column(String(120), nullable=False)       # who caused the ID to be created
    origin_note = Column(Text)
    created_at = Column(DateTime, nullable=False, default=utcnow_naive)


class SecurityIdentifierMapping(Base):
    """Dated identifier -> security mapping (FIGI, CUSIP, SEC CIK, ticker).

    ``valid_from`` / ``valid_to`` are inclusive market dates; NULL means the
    bound is open. ``known_at`` is the date the mapping became known. A
    correction (closing an interval, rejecting a mapping) is a new ``version``
    of the same ``mapping_key``."""
    __tablename__ = "security_identifier_mappings"

    id = Column(Integer, primary_key=True)
    security_id = Column(String(16), ForeignKey("security_master.security_id"), nullable=False)
    id_type = Column(String(16), nullable=False)              # figi | cusip | cik | ticker
    value = Column(String(64), nullable=False)
    exchange = Column(String(32), nullable=False, default="")  # tickers only; "" = not stated
    valid_from = Column(Date)
    valid_to = Column(Date)
    known_at = Column(Date, nullable=False)
    source = Column(String(120), nullable=False)
    validation_status = Column(String(16), nullable=False)    # validated | unvalidated | rejected
    subject_key = Column(String(160))                         # producer's grouping key
    mapping_key = Column(String(180), nullable=False)         # id_type|value|exchange|valid_from
    version = Column(Integer, nullable=False, default=1)
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (
        UniqueConstraint("security_id", "mapping_key", "version", name="uq_security_mapping_version"),
        Index("ix_security_mapping_lookup", "id_type", "value"),
        Index("ix_security_mapping_security", "security_id"),
    )


class RawPriceBar(Base):
    """Vendor raw (unadjusted) daily bar. Never rewritten: a vendor restatement
    is a new ``version`` for the same (security, source, bar_date)."""
    __tablename__ = "security_raw_price_bars"

    id = Column(Integer, primary_key=True)
    security_id = Column(String(16), ForeignKey("security_master.security_id"), nullable=False)
    source = Column(String(40), nullable=False)               # vendor
    bar_date = Column(Date, nullable=False)
    open = Column(Float, nullable=False)
    high = Column(Float, nullable=False)
    low = Column(Float, nullable=False)
    close = Column(Float, nullable=False)
    volume = Column(Float, nullable=False)
    version = Column(Integer, nullable=False, default=1)
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (
        UniqueConstraint("security_id", "source", "bar_date", "version", name="uq_security_raw_bar_version"),
        Index("ix_security_raw_bar_series", "security_id", "source", "bar_date"),
    )


class CorporateAction(Base):
    """Corporate action, stored apart from prices and versioned.

    ``effective_date`` is the ex-date / effective date. ``known_at`` is the
    date the action (or this revision of it) became public. ``version``
    increments per (security, action_key); ``cancelled`` marks a withdrawal."""
    __tablename__ = "security_corporate_actions"

    id = Column(Integer, primary_key=True)
    security_id = Column(String(16), ForeignKey("security_master.security_id"), nullable=False)
    action_key = Column(String(120), nullable=False)          # stable identity of the event
    version = Column(Integer, nullable=False, default=1)
    action_type = Column(String(20), nullable=False)
    effective_date = Column(Date, nullable=False)
    known_at = Column(Date, nullable=False)
    cancelled = Column(Boolean, nullable=False, default=False)
    ratio = Column(Float)                                     # split: new per old; stock dividend: extra per share
    cash_amount = Column(Float)                               # per share
    distribution_value = Column(Float)                        # spin-off: value received per parent share
    currency = Column(String(8))
    old_symbol = Column(String(32))
    new_symbol = Column(String(32))
    counterparty_security_id = Column(String(16))             # spin-off child / acquirer
    source = Column(String(120), nullable=False)
    note = Column(Text)
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (
        UniqueConstraint("security_id", "action_key", "version", name="uq_security_action_version"),
        Index("ix_security_action_effective", "security_id", "effective_date"),
    )


class SecurityStatusEvidence(Base):
    """One piece of evidence about a security's history status.

    The status as of a date is the latest evidence dated on or before it; with
    no evidence the status is ``unresolved``. Nothing is inferred from silence."""
    __tablename__ = "security_history_status"

    id = Column(Integer, primary_key=True)
    security_id = Column(String(16), ForeignKey("security_master.security_id"), nullable=False)
    status = Column(String(20), nullable=False)
    evidence_source = Column(String(200), nullable=False)
    evidence_date = Column(Date, nullable=False)
    effective_date = Column(Date)                             # date of the terminal event
    # delisted only: the evidence establishes a failure, not a voluntary
    # delisting, a going-private deal or a move to another venue
    failure_confirmed = Column(Boolean, nullable=False, default=False)
    terminal_basis = Column(String(32), nullable=False)
    terminal_return = Column(Float)                           # verified delisting return
    terminal_value_per_share = Column(Float)                  # final trading price or recovery value
    successor_security_id = Column(String(16))
    note = Column(Text)
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (Index("ix_security_status_lookup", "security_id", "evidence_date"),)


class SecurityPriceFingerprint(Base):
    """First-20-raw-bars fingerprint of one vendor series. Secondary validation
    only: it is registered against an existing security and never resolves,
    creates or merges an ID (see data/security_master/fingerprint.py)."""
    __tablename__ = "security_price_fingerprints"

    id = Column(Integer, primary_key=True)
    security_id = Column(String(16), ForeignKey("security_master.security_id"), nullable=False)
    source = Column(String(40), nullable=False)
    algo = Column(String(16), nullable=False)
    digest = Column(String(64), nullable=False)
    n_bars = Column(Integer, nullable=False)
    first_bar_date = Column(Date, nullable=False)
    last_bar_date = Column(Date, nullable=False)
    payload = Column(Text, nullable=False)                    # the canonical lines that were hashed
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (UniqueConstraint("security_id", "source", "algo", name="uq_security_fingerprint"),)


class SecurityReviewFlag(Base):
    """Something a person must look at (fingerprint mismatch, mapping conflict)."""
    __tablename__ = "security_review_flags"

    id = Column(Integer, primary_key=True)
    security_id = Column(String(16))
    kind = Column(String(40), nullable=False)
    detail = Column(Text, nullable=False)
    source = Column(String(120), nullable=False)
    created_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (Index("ix_security_review_flag_security", "security_id"),)


SECURITY_MASTER_TABLES = [
    SecurityIdAllocation, Security, SecurityIdentifierMapping, RawPriceBar, CorporateAction,
    SecurityStatusEvidence, SecurityPriceFingerprint, SecurityReviewFlag,
]


def _refuse(action: str):
    def _listener(mapper, connection, target):
        raise ImmutableRecordError(
            f"{type(target).__name__} rows are append-only; {action} is not allowed. "
            "Record a new version instead."
        )
    return _listener


for _model in SECURITY_MASTER_TABLES:
    event.listen(_model, "before_update", _refuse("UPDATE"))
    event.listen(_model, "before_delete", _refuse("DELETE"))
