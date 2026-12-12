"""Point-in-time sector of a security: SIC codes as filed, mapped to a coarse sector.

Source and known-at rule
------------------------
The SIC code in an EDGAR filing header is the issuer's assigned code at the
moment the filing was accepted (``data.providers.identifiers.sec_filing_header``).
One header read is one ``IssuerSicObservation``: (CIK, accession, form, SIC,
filing date, known_at). ``known_at`` is the acceptance time (US/Eastern wall
time converted to UTC); a header without a readable acceptance time is known
from 00:00 US/Eastern of the day after the filing date (the repository's
"filed + 1 day" convention for date-only facts). The submissions API's
top-level ``sic`` is current-only and is never read.

From issuer to security
-----------------------
A SIC belongs to the issuer, so every security of the issuer gets it. Which
securities belong to CIK ``C`` on filing date ``F`` (``derive_security_sic``):

* a VALIDATED CIK identifier mapping in the registry valid on ``F`` (all of the
  issuer's securities when there are several; that is expected for an
  issuer-level identifier), known from the mapping's ``known_at``
* a STRONG ``pit_cik_security_links`` row of ``C`` observed on or before ``F`` and at
  most ``DEFAULT_MAX_LINK_AGE_DAYS`` before it, whose pair was not rejected by
  then (the same window ``cik_link.decide_link`` uses)

Weak, inferred, unvalidated and rejected links are never used. The security
row's ``known_at`` is the LATER of the filing's known_at and the link's known
date (a date counts as known at 16:00 US/Eastern that day, the close): a link
learned late makes the sector known late, never early.

Reading (``SectorReader.sector_as_of``)
---------------------------------------
For security ``s`` on market date ``d`` with knowledge time ``K``: among the rows
of ``s`` with ``effective_from <= d`` and ``known_at <= K`` (and, when the reader
is pinned to a snapshot, ``known_at`` no later than the close of its knowledge
date), the latest filing wins. The answer is a sector, or ``unknown`` with one
of these reasons, never a default:

    no_sic_history        no row of this security is knowable at K
    stale                 the latest knowable filing is more than ``max_age_days``
                          (default 400: one annual-report cycle) before d
    no_sic_in_filing      the latest knowable header carried no SIC
    sic_not_classified    the SIC is outside the sector table (for example 9995,
                          non-operating establishments) or malformed

Sector table
------------
``SIC_SECTOR_RANGES`` maps SIC ranges to eleven GICS-like sectors. It is a
fixed table checked into code (``SECTOR_MAP_VERSION``), first match wins, with
narrower ranges listed before the broad division they sit in. It is a coarse,
documented approximation of the GICS sectors from the SIC manual's industry
groups, not a licensed GICS assignment. Change it by adding a new version.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.models.pit_sector import IssuerSicObservation, SecuritySicHistory
from app.models.security_master import Security, SecurityIdentifierMapping
from data.research_db.guard import require_research_bind

SECTOR_MAP_VERSION = "sic-sector:2026-12-11.1"
UNKNOWN_SECTOR = "unknown"
DEFAULT_MAX_AGE_DAYS = 400
DEFAULT_MAX_LINK_AGE_DAYS = 400          # data.security_master.cik_link.DEFAULT_MAX_LINK_AGE_DAYS
EASTERN = ZoneInfo("America/New_York")
DATE_KNOWN_AT = time(16, 0)              # a date-only fact counts as known at the close of that day

ENERGY, MATERIALS, INDUSTRIALS = "energy", "materials", "industrials"
DISCRETIONARY, STAPLES, HEALTH = "consumer_discretionary", "consumer_staples", "health_care"
FINANCIALS, TECH, COMMS, UTILITIES, REAL_ESTATE = (
    "financials", "information_technology", "communication_services", "utilities", "real_estate")
SECTORS = (ENERGY, MATERIALS, INDUSTRIALS, DISCRETIONARY, STAPLES, HEALTH, FINANCIALS, TECH, COMMS, UTILITIES,
           REAL_ESTATE)

# (low, high, sector), inclusive, first match wins. None = not classifiable.
SIC_SECTOR_RANGES: Tuple[Tuple[int, int, Optional[str]], ...] = (
    # A. agriculture, forestry, fishing
    (800, 899, MATERIALS),                    # forestry
    (100, 999, STAPLES),
    # B. mining
    (1000, 1099, MATERIALS),                  # metal mining
    (1200, 1299, ENERGY),                     # coal
    (1300, 1399, ENERGY),                     # oil and gas extraction and services
    (1400, 1499, MATERIALS),                  # nonmetallic minerals
    # C. construction
    (1500, 1799, INDUSTRIALS),
    # D. manufacturing
    (2000, 2199, STAPLES),                    # food, beverages, tobacco
    (2200, 2399, DISCRETIONARY),              # textiles, apparel
    (2400, 2499, MATERIALS),                  # lumber and wood
    (2500, 2599, DISCRETIONARY),              # furniture
    (2600, 2699, MATERIALS),                  # paper
    (2700, 2799, COMMS),                      # printing and publishing
    (2830, 2836, HEALTH),                     # drugs, biologicals
    (2840, 2844, STAPLES),                    # soap, detergents, cosmetics
    (2800, 2899, MATERIALS),                  # other chemicals
    (2900, 2999, ENERGY),                     # petroleum refining
    (3000, 3099, MATERIALS),                  # rubber and plastics
    (3100, 3199, DISCRETIONARY),              # leather
    (3200, 3399, MATERIALS),                  # stone, clay, glass; primary metals
    (3400, 3499, INDUSTRIALS),                # fabricated metal products
    (3570, 3579, TECH),                       # computers and office equipment
    (3500, 3599, INDUSTRIALS),                # industrial machinery
    (3630, 3639, DISCRETIONARY),              # household appliances
    (3650, 3652, DISCRETIONARY),              # household audio and video
    (3660, 3679, TECH),                       # communications equipment, semiconductors, components
    (3600, 3699, INDUSTRIALS),                # other electrical equipment
    (3710, 3716, DISCRETIONARY),              # motor vehicles
    (3750, 3751, DISCRETIONARY),              # motorcycles, bicycles
    (3790, 3799, DISCRETIONARY),              # recreational and other vehicles
    (3700, 3799, INDUSTRIALS),                # aircraft, ships, rail, space
    (3812, 3812, INDUSTRIALS),                # search, detection, navigation
    (3840, 3851, HEALTH),                     # medical instruments and supplies
    (3873, 3873, DISCRETIONARY),              # watches
    (3800, 3899, TECH),                       # measuring and other instruments
    (3900, 3999, DISCRETIONARY),              # miscellaneous manufacturing (jewelry, toys, sporting goods)
    # E. transportation, communications, utilities
    (4600, 4699, ENERGY),                     # pipelines
    (4000, 4799, INDUSTRIALS),                # transportation
    (4800, 4899, COMMS),                      # communications
    (4950, 4959, INDUSTRIALS),                # sanitary and refuse services
    (4900, 4999, UTILITIES),
    # F. wholesale trade
    (5045, 5045, TECH),                       # computers and software, wholesale
    (5122, 5122, HEALTH),                     # drugs, wholesale
    (5140, 5149, STAPLES),                    # groceries, wholesale
    (5000, 5199, INDUSTRIALS),
    # G. retail trade
    (5400, 5499, STAPLES),                    # food stores
    (5912, 5912, STAPLES),                    # drug stores
    (5200, 5999, DISCRETIONARY),
    # H. finance, insurance, real estate
    (6500, 6553, REAL_ESTATE),
    (6798, 6798, REAL_ESTATE),                # real estate investment trusts
    (6000, 6799, FINANCIALS),                 # incl. 6770 blank checks
    # I. services
    (7310, 7319, COMMS),                      # advertising
    (7370, 7379, TECH),                       # computer programming, software, data processing
    (7810, 7849, COMMS),                      # motion pictures
    (7000, 7299, DISCRETIONARY),              # hotels, personal services
    (7300, 7399, INDUSTRIALS),                # other business services
    (7500, 7599, DISCRETIONARY),              # auto repair and rental
    (7900, 7999, DISCRETIONARY),              # amusement and recreation
    (8731, 8731, HEALTH),                     # commercial physical and biological research
    (8000, 8099, HEALTH),                     # health services
    (8200, 8299, DISCRETIONARY),              # educational services
    (8300, 8399, HEALTH),                     # social services
    (8100, 8999, INDUSTRIALS),                # legal, engineering, accounting, management
    # J. public administration, nonclassifiable (incl. 9995 non-operating establishments)
    (9000, 9999, None),
)


def sector_of_sic(sic: str) -> Tuple[Optional[str], str]:
    """(sector, reason). sector None -> unknown; reason is "" when a sector was found."""
    s = (sic or "").strip()
    if not s:
        return None, "no_sic_in_filing"
    if not s.isdigit() or len(s) > 4:
        return None, "sic_not_classified"
    n = int(s)
    for lo, hi, sector in SIC_SECTOR_RANGES:
        if lo <= n <= hi:
            return (sector, "") if sector else (None, "sic_not_classified")
    return None, "sic_not_classified"


def _utc_naive(eastern_wall: datetime) -> datetime:
    return eastern_wall.replace(tzinfo=EASTERN).astimezone(timezone.utc).replace(tzinfo=None)


def date_known_at(d: date) -> datetime:
    """A date-only known_at as naive UTC: 16:00 US/Eastern that day."""
    return _utc_naive(datetime.combine(d, DATE_KNOWN_AT))


def to_utc_naive(ts: datetime) -> datetime:
    """Aware -> naive UTC; naive is taken as UTC already."""
    return ts.astimezone(timezone.utc).replace(tzinfo=None) if ts.tzinfo is not None else ts


# ---------------------------------------------------------------------------
# Issuer-level observations
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SicObservation:
    cik: str
    accession: str
    form: str
    sic: str
    filed: date
    accepted_et: Optional[datetime]       # naive US/Eastern wall time, as EDGAR writes it
    sic_label: str = ""
    source: str = "edgar_filing_header"
    reference: str = ""

    def __post_init__(self) -> None:
        cik = (self.cik or "").strip()
        if not cik.isdigit() or len(cik) > 10:
            raise ValueError(f"CIK must be up to 10 digits: {self.cik!r}")
        object.__setattr__(self, "cik", cik.zfill(10))
        if not (self.accession or "").strip():
            raise ValueError("an observation needs the filing's accession number")
        sic = (self.sic or "").strip()
        if sic and (not sic.isdigit() or len(sic) > 4):
            raise ValueError(f"SIC must be up to 4 digits or empty: {self.sic!r}")
        object.__setattr__(self, "sic", sic.zfill(4) if sic else "")

    @property
    def accepted_at(self) -> Optional[datetime]:
        return _utc_naive(self.accepted_et) if self.accepted_et is not None else None

    @property
    def known_at(self) -> datetime:
        if self.accepted_et is not None:
            return self.accepted_at
        return _utc_naive(datetime.combine(self.filed + timedelta(days=1), time(0, 0)))

    @property
    def known_at_basis(self) -> str:
        return "acceptance_datetime" if self.accepted_et is not None else "filing_date_plus_one_day"


def observation_from_header(header: Any, cik: str, *, index_row: Any = None, reference: str = "") -> Tuple[
        Optional[SicObservation], str]:
    """A parsed ``FilingHeader`` -> the observation of ``cik``, or (None, reason).

    The acceptance time and filing date come from the header; the submissions
    index row fills them only when the header has none (both are EDGAR's)."""
    block = header.company(cik)
    if block is None:
        return None, f"the header names no company with CIK {str(cik).zfill(10)}"
    filed = header.filed or (index_row.filed if index_row is not None else None)
    if filed is None:
        return None, "no filing date in the header or the index"
    accepted = header.accepted_et or (index_row.accepted_et if index_row is not None else None)
    form = header.form or (index_row.form if index_row is not None else "")
    return SicObservation(cik=cik, accession=header.accession, form=form, sic=block.sic, filed=filed,
                          accepted_et=accepted, sic_label=block.sic_label, reference=reference), ""


class SicObservationStore:
    def __init__(self, session: Session) -> None:
        require_research_bind(session)       # never the production database
        self.session = session

    def recorded_accessions(self, cik: str) -> set:
        rows = self.session.query(IssuerSicObservation.accession).filter_by(cik=str(cik).zfill(10)).all()
        return {a for (a,) in rows}

    def record(self, obs: SicObservation) -> bool:
        """Append one observation. False when (CIK, accession) is already stored."""
        exists = self.session.query(IssuerSicObservation.id).filter_by(cik=obs.cik, accession=obs.accession).first()
        if exists is not None:
            return False
        self.session.add(IssuerSicObservation(
            cik=obs.cik, accession=obs.accession, form=obs.form or "", sic=obs.sic, sic_label=obs.sic_label[:160],
            filed=obs.filed, accepted_at=obs.accepted_at, known_at=obs.known_at, known_at_basis=obs.known_at_basis,
            source=obs.source, reference=obs.reference[:240]))
        self.session.flush()
        return True

    def observations(self, cik: str) -> List[IssuerSicObservation]:
        return (self.session.query(IssuerSicObservation).filter_by(cik=str(cik).zfill(10))
                .order_by(IssuerSicObservation.filed, IssuerSicObservation.accession).all())


# ---------------------------------------------------------------------------
# Issuer -> security
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SecurityLinkOnDate:
    security_id: str
    known_on: date
    source: str
    reference: str = ""


def _has_table(session: Session, name: str) -> bool:
    from sqlalchemy import inspect

    return inspect(session.connection()).has_table(name)


def securities_of_issuer(session: Session, cik: str, on: date, *,
                         max_link_age_days: int = DEFAULT_MAX_LINK_AGE_DAYS) -> List[SecurityLinkOnDate]:
    """Securities issuer ``cik`` had on ``on``, by the two link kinds in the module docstring.
    One entry per (security, link kind), the earliest known date of that kind."""
    from data.security_master.identifiers import IdentifierType, ValidationStatus
    from data.security_master.registry import SecurityRegistry

    cik = str(cik).zfill(10)
    out: Dict[Tuple[str, str], SecurityLinkOnDate] = {}
    registry = SecurityRegistry(session)
    rows = (session.query(SecurityIdentifierMapping)
            .filter_by(id_type=IdentifierType.CIK.value, value=cik).all())
    for r in registry._effective(rows, None):
        if r.validation_status != ValidationStatus.VALIDATED.value:
            continue
        if (r.valid_from is not None and r.valid_from > on) or (r.valid_to is not None and r.valid_to < on):
            continue
        key = (r.security_id, "registry_cik_mapping")
        cur = out.get(key)
        if cur is None or r.known_at < cur.known_on:
            out[key] = SecurityLinkOnDate(r.security_id, r.known_at, "registry_cik_mapping", r.source[:160])

    if _has_table(session, "pit_cik_security_links"):
        from app.models.pit_evidence import CikSecurityLink

        links = session.query(CikSecurityLink).filter_by(cik=cik).all()
        rejections: Dict[str, List[date]] = {}
        for link in links:
            if link.confidence == "rejected":
                rejections.setdefault(link.security_id, []).append(link.known_at)
        for link in links:
            if link.confidence != "strong" or link.observed_on > on or (on - link.observed_on).days > max_link_age_days:
                continue
            known = max(link.known_at, link.observed_on)
            # a rejection known no later than this link's own known date withdraws the pair
            if any(rj <= known for rj in rejections.get(link.security_id, [])):
                continue
            key = (link.security_id, f"cik_link:{link.source}")
            cur = out.get(key)
            if cur is None or known < cur.known_on:
                out[key] = SecurityLinkOnDate(link.security_id, known, f"cik_link:{link.source}",
                                              (link.reference or "")[:160])
    return sorted(out.values(), key=lambda x: (x.security_id, x.source))


@dataclass
class DeriveReport:
    recorded: int = 0
    unchanged: int = 0
    unlinked: List[Tuple[str, str, str]] = field(default_factory=list)    # (cik, accession, reason)


def derive_security_sic(session: Session, ciks: Optional[Iterable[str]] = None, *,
                        max_link_age_days: int = DEFAULT_MAX_LINK_AGE_DAYS) -> DeriveReport:
    """Issuer observations -> ``pit_security_sic_history`` rows. Idempotent (``row_key``)."""
    require_research_bind(session)
    report = DeriveReport()
    q = session.query(IssuerSicObservation)
    if ciks is not None:
        wanted = sorted({str(c).zfill(10) for c in ciks})
        if not wanted:
            return report
        q = q.filter(IssuerSicObservation.cik.in_(wanted))
    existing = {k for (k,) in session.query(SecuritySicHistory.row_key)}
    for obs in q.order_by(IssuerSicObservation.cik, IssuerSicObservation.filed, IssuerSicObservation.accession):
        links = securities_of_issuer(session, obs.cik, obs.filed, max_link_age_days=max_link_age_days)
        if not links:
            report.unlinked.append((obs.cik, obs.accession, f"no security is linked to CIK {obs.cik} on {obs.filed}"))
            continue
        for link in links:
            key = f"{link.security_id}|{obs.cik}|{obs.accession}|{link.source}"[:240]
            if key in existing:
                report.unchanged += 1
                continue
            if session.get(Security, link.security_id) is None:
                continue
            known = max(obs.known_at, date_known_at(link.known_on))
            session.add(SecuritySicHistory(
                security_id=link.security_id, cik=obs.cik, accession=obs.accession, form=obs.form, sic=obs.sic,
                effective_from=obs.filed, known_at=known, link_source=link.source,
                link_reference=link.reference, row_key=key,
                note=None if known == obs.known_at else f"known when the link was known ({link.known_on})"))
            existing.add(key)
            report.recorded += 1
    session.flush()
    return report


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SectorAssignment:
    security_id: str
    on: date
    sector: str                         # one of SECTORS, or UNKNOWN_SECTOR
    reason: str                         # "" when known; see the module docstring otherwise
    sic: str = ""
    accession: str = ""
    effective_from: Optional[date] = None
    known_at: Optional[datetime] = None  # naive UTC

    @property
    def known(self) -> bool:
        return self.sector != UNKNOWN_SECTOR

    def to_dict(self) -> Dict[str, Any]:
        return {"security_id": self.security_id, "on": self.on.isoformat(), "sector": self.sector,
                "reason": self.reason, "sic": self.sic, "accession": self.accession,
                "effective_from": self.effective_from.isoformat() if self.effective_from else None,
                "known_at": self.known_at.isoformat() if self.known_at else None}


class SectorReader:
    """Point-in-time sector lookups. ``knowledge_date`` pins the reader to a snapshot: nothing
    known after the close of that date is ever read, whatever knowledge time is asked."""

    def __init__(self, session: Session, *, knowledge_date: Optional[date] = None,
                 max_age_days: int = DEFAULT_MAX_AGE_DAYS) -> None:
        require_research_bind(session)
        if max_age_days < 1:
            raise ValueError("max_age_days must be at least 1")
        self.session = session
        self.knowledge_date = knowledge_date
        self.max_age_days = max_age_days
        self._cap = date_known_at(knowledge_date) if knowledge_date is not None else None
        self._rows: Dict[str, List[SecuritySicHistory]] = {}
        self.used: Dict[Tuple[str, str], Tuple[str, str, str]] = {}   # (sid, accession) -> (sic, known_at, link)

    @staticmethod
    def available(session: Session) -> bool:
        return _has_table(session, SecuritySicHistory.__tablename__)

    def _history(self, security_id: str) -> List[SecuritySicHistory]:
        if security_id not in self._rows:
            q = self.session.query(SecuritySicHistory).filter_by(security_id=security_id)
            if self._cap is not None:
                q = q.filter(SecuritySicHistory.known_at <= self._cap)
            self._rows[security_id] = q.order_by(SecuritySicHistory.effective_from,
                                                 SecuritySicHistory.known_at, SecuritySicHistory.id).all()
        return self._rows[security_id]

    def sector_as_of(self, security_id: str, on: date, knowledge_time: datetime) -> SectorAssignment:
        k = to_utc_naive(knowledge_time)
        if self._cap is not None:
            k = min(k, self._cap)
        rows = [r for r in self._history(security_id) if r.effective_from <= on and r.known_at <= k]
        if not rows:
            return SectorAssignment(security_id, on, UNKNOWN_SECTOR, "no_sic_history")
        latest = max(rows, key=lambda r: (r.effective_from, r.known_at, r.accession))
        common = dict(sic=latest.sic, accession=latest.accession, effective_from=latest.effective_from,
                      known_at=latest.known_at)
        self.used[(security_id, latest.accession)] = (latest.sic, latest.known_at.isoformat(), latest.link_source)
        if (on - latest.effective_from).days > self.max_age_days:
            return SectorAssignment(security_id, on, UNKNOWN_SECTOR, "stale", **common)
        sector, reason = sector_of_sic(latest.sic)
        if sector is None:
            return SectorAssignment(security_id, on, UNKNOWN_SECTOR, reason, **common)
        return SectorAssignment(security_id, on, sector, "", **common)

    def lineage(self) -> Dict[str, Any]:
        """What the lookups so far read: the table version, settings and a hash of the rows used."""
        items = sorted(f"{sid}|{acc}|{sic}|{known}|{link}" for (sid, acc), (sic, known, link) in self.used.items())
        return {"source": "pit_security_sic_history (EDGAR filing-header SIC)", "sector_map_version": SECTOR_MAP_VERSION,
                "max_age_days": self.max_age_days,
                "knowledge_date": self.knowledge_date.isoformat() if self.knowledge_date else None,
                "rows_used": len(items), "rows_sha256": hashlib.sha256("\n".join(items).encode()).hexdigest()}


__all__ = ["DEFAULT_MAX_AGE_DAYS", "DeriveReport", "SECTORS", "SECTOR_MAP_VERSION", "SIC_SECTOR_RANGES",
           "SectorAssignment", "SectorReader", "SecurityLinkOnDate", "SicObservation", "SicObservationStore",
           "UNKNOWN_SECTOR", "date_known_at", "derive_security_sic", "observation_from_header", "sector_of_sic",
           "securities_of_issuer"]
