"""Point-in-time industry classification: SIC codes as filed, and their history per security.

Offline research data only, like ``app.models.security_master``. This module is
deliberately NOT imported from ``app.models.__init__``: the tables are created
only by the research schema command (table set ``pit_sector``), so a deploy
does not create them.

Both tables are append-only (the ORM refuses UPDATE and DELETE). A correction is
another row:

* ``pit_issuer_sic_observations``    one row per EDGAR filing header read: the SIC
                                     code the issuer (CIK) carried in that header
                                     when the filing was accepted. Issuer level,
                                     keyed by (CIK, accession)
* ``pit_security_sic_history``       one row per (security, filing, link) saying the
                                     security's issuer filed with that SIC; this is
                                     the effective-dated sector history keyed by
                                     ``security_id`` that the dataset reads

Times: ``filed`` / ``effective_from`` are the filing date (a market date),
``known_at`` is the first moment the fact was public (naive UTC: the EDGAR
acceptance time converted from US/Eastern, or later when the issuer-to-security
link was learned later), ``recorded_at`` is when this system stored the row
(naive UTC, bookkeeping only). ``sic`` is "" when the header carried no SIC:
that is stored, so a reader can say "the issuer had no SIC at that time"
instead of silently falling back to an older code.
"""
from __future__ import annotations

from sqlalchemy import Column, Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, event

from app.db.database import Base
from app.models.security_master import ImmutableRecordError, utcnow_naive


class IssuerSicObservation(Base):
    """The SIC code issuer ``cik`` carried in the header of filing ``accession``."""
    __tablename__ = "pit_issuer_sic_observations"

    id = Column(Integer, primary_key=True)
    cik = Column(String(10), nullable=False)
    accession = Column(String(25), nullable=False)
    form = Column(String(20), nullable=False)
    sic = Column(String(4), nullable=False, default="")          # "" = the header carried no SIC
    sic_label = Column(String(160), nullable=False, default="")   # the header's words, when present
    filed = Column(Date, nullable=False)
    accepted_at = Column(DateTime)                                # naive UTC; NULL when no acceptance time was read
    known_at = Column(DateTime, nullable=False)                   # naive UTC
    known_at_basis = Column(String(40), nullable=False)           # acceptance_datetime | filing_date_plus_one_day
    source = Column(String(60), nullable=False)                   # edgar_filing_header
    reference = Column(String(240), nullable=False, default="")   # URL or file name of the header read
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (
        UniqueConstraint("cik", "accession", name="uq_pit_issuer_sic_obs"),
        Index("ix_pit_issuer_sic_cik", "cik", "filed"),
    )


class SecuritySicHistory(Base):
    """``security_id``'s issuer filed with SIC ``sic`` on ``effective_from``, public from ``known_at``."""
    __tablename__ = "pit_security_sic_history"

    id = Column(Integer, primary_key=True)
    security_id = Column(String(16), ForeignKey("security_master.security_id"), nullable=False)
    cik = Column(String(10), nullable=False)
    accession = Column(String(25), nullable=False)
    form = Column(String(20), nullable=False)
    sic = Column(String(4), nullable=False, default="")
    effective_from = Column(Date, nullable=False)                 # the filing date
    known_at = Column(DateTime, nullable=False)                   # max(acceptance, link known), naive UTC
    link_source = Column(String(80), nullable=False)              # registry_cik_mapping | cik_link:<source>
    link_reference = Column(String(160), nullable=False, default="")
    note = Column(Text)
    row_key = Column(String(240), nullable=False)
    recorded_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (
        UniqueConstraint("row_key", name="uq_pit_security_sic_row"),
        Index("ix_pit_security_sic_lookup", "security_id", "effective_from"),
    )


PIT_SECTOR_TABLES = [IssuerSicObservation, SecuritySicHistory]


def _refuse(action: str):
    def _listener(mapper, connection, target):
        raise ImmutableRecordError(
            f"{type(target).__name__} rows are append-only; {action} is not allowed. "
            "Record a new row instead."
        )
    return _listener


for _model in PIT_SECTOR_TABLES:
    event.listen(_model, "before_update", _refuse("UPDATE"))
    event.listen(_model, "before_delete", _refuse("DELETE"))
