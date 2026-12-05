"""Point-in-time evidence: issuer-to-security links and terminal value evidence.

Offline research data only, like ``app.models.security_master``. This module is
deliberately NOT imported from ``app.models.__init__``: the tables are created
only by ``scripts/create_pit_evidence_tables.py`` (idempotent, new tables only),
so a deploy does not create them.

Both tables are append-only (the ORM refuses UPDATE and DELETE, as for the
security-master tables). A correction is another row:

* ``pit_cik_security_links``        one row per dated observation that an issuer (SEC CIK)
                                  had a given security outstanding, or a reviewer's
                                  rejection of such a link
* ``pit_terminal_evidence``        one row per statement of what holders of an ended
                                  security received, whether or not it was applied

Dates: ``observed_on`` / ``effective_date`` are market dates the row is about,
``known_at`` is the first date the fact was publicly knowable, ``recorded_at``
is when this system stored the row (naive UTC, bookkeeping only).
"""
from __future__ import annotations

from sqlalchemy import Column, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, event

from app.db.database import Base
from app.models.security_master import ImmutableRecordError, utcnow_naive


class CikSecurityLink(Base):
    """On ``observed_on`` the issuer ``cik`` had ``security_id`` outstanding, per ``source``."""
    __tablename__ = "pit_cik_security_links"

    id = Column(Integer, primary_key=True)
    cik = Column(String(10), nullable=False)
    security_id = Column(String(16), ForeignKey("security_master.security_id"), nullable=False)
    source = Column(String(60), nullable=False)               # edgar_cover_page | sec_company_tickers_exchange | manual ...
    confidence = Column(String(16), nullable=False)           # strong | weak | rejected
    basis = Column(String(40), nullable=False)                # how the link was made
    observed_on = Column(Date, nullable=False)                # the date the source shows the link holding
    known_at = Column(Date, nullable=False)
    class_text = Column(Text, nullable=False, default="")     # the class as the source words it
    class_kind = Column(String(16), nullable=False, default="unknown")
    class_designator = Column(String(8), nullable=False, default="")
    ticker = Column(String(32), nullable=False, default="")
    exchange = Column(String(32), nullable=False, default="")
    reference = Column(String(120), nullable=False, default="")   # accession, file name or reviewer
    detail = Column(Text)
    link_key = Column(String(220), nullable=False)
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (
        UniqueConstraint("link_key", name="uq_pit_cik_link_key"),
        Index("ix_pit_cik_link_cik", "cik", "observed_on"),
        Index("ix_pit_cik_link_security", "security_id"),
    )


class TerminalEvidenceRow(Base):
    """A dated statement of what a holder of an ended security received."""
    __tablename__ = "pit_terminal_evidence"

    id = Column(Integer, primary_key=True)
    security_id = Column(String(16), ForeignKey("security_master.security_id"), nullable=False)
    source = Column(String(120), nullable=False)
    basis = Column(String(32), nullable=False)                # a TerminalReturnBasis value
    status = Column(String(20), nullable=False)               # the terminal status the evidence belongs to
    verification = Column(String(24), nullable=False)
    known_at = Column(Date, nullable=False)
    effective_date = Column(Date)
    value_per_share = Column(Float)                           # price or recovery value; NULL for a stated return
    stated_return = Column(Float)                             # verified delisting return only
    reference_price = Column(Float)                           # last raw close when the row was made (information)
    reference_date = Column(Date)
    cash_per_share = Column(Float)                            # components of value_per_share
    stock_ratio = Column(Float)
    stock_reference_price = Column(Float)
    counterparty = Column(String(64))                         # acquirer symbol or security id
    reference = Column(String(160), nullable=False, default="")
    note = Column(Text)
    evidence_key = Column(String(260), nullable=False)
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (
        UniqueConstraint("evidence_key", name="uq_pit_terminal_evidence_key"),
        Index("ix_pit_terminal_evidence_security", "security_id", "known_at"),
    )


PIT_EVIDENCE_TABLES = [CikSecurityLink, TerminalEvidenceRow]


def _refuse(action: str):
    def _listener(mapper, connection, target):
        raise ImmutableRecordError(
            f"{type(target).__name__} rows are append-only; {action} is not allowed. "
            "Record a new row instead."
        )
    return _listener


for _model in PIT_EVIDENCE_TABLES:
    event.listen(_model, "before_update", _refuse("UPDATE"))
    event.listen(_model, "before_delete", _refuse("DELETE"))
