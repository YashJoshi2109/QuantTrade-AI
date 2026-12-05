"""Security registry: immutable internal IDs and dated identifier resolution.

Rules
-----
* An ID (``QS`` + 9 digits) is issued once from a monotonic allocator, is never
  reused and never changes. The ``security_master`` row holds no ticker, name,
  exchange or CUSIP, so none of those changing can touch the ID.
* Identifiers are dated mapping rows. A change (ticker rename, interval closed,
  mapping rejected) is a new version of a row, never an update.
* ``resolve`` answers (identifier, as-of date) with an explicit outcome:
  ``resolved`` (exactly one security), ``ambiguous`` (more than one; all
  candidates returned, none picked) or ``unknown``. It always states why.
* Only a validated FIGI or CUSIP can create an ID. A ticker, a CIK, a vendor
  asset id, an unvalidated or inferred row or a price fingerprint cannot. There
  is no merge operation.
* A mapping row whose validation status is ``inferred`` was not observed on its
  dates. ``resolve`` never returns it as ``resolved``: by default the answer is
  ``unknown`` (reason code ``only_inferred``), and with ``include_inferred`` it
  is the separate outcome ``inferred``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Dict, Iterable, List, Optional, Tuple, Union

from sqlalchemy.orm import Session

from app.models.security_master import (Security, SecurityIdAllocation, SecurityIdentifierMapping,
                                        SecurityReviewFlag)
from data.security_master.identifiers import (STRONG_IDENTIFIER_TYPES, IdentifierMapping,
                                              IdentifierMappingSource, IdentifierType, ValidationStatus,
                                              normalise_identifier)
from data.research_db.guard import require_research_bind

SECURITY_ID_PREFIX = "QS"

FLAG_MAPPING_CONFLICT = "mapping_conflict"
FLAG_TICKER_OVERLAP = "ticker_interval_overlap"


def format_security_id(n: int) -> str:
    return f"{SECURITY_ID_PREFIX}{n:09d}"


class ResolutionOutcome(str, Enum):
    RESOLVED = "resolved"
    AMBIGUOUS = "ambiguous"
    UNKNOWN = "unknown"
    INFERRED = "inferred"       # one security, but the mapping is inferred on that date, not observed


@dataclass(frozen=True)
class Resolution:
    outcome: ResolutionOutcome
    security_id: Optional[str]          # set only when outcome is RESOLVED or INFERRED
    candidates: Tuple[str, ...]         # every security the identifier could mean
    reason_code: str
    reason: str

    @property
    def resolved(self) -> bool:
        return self.outcome is ResolutionOutcome.RESOLVED

    @property
    def inferred(self) -> bool:
        return self.outcome is ResolutionOutcome.INFERRED


@dataclass
class IngestReport:
    created: List[Tuple[str, str]] = field(default_factory=list)     # (subject_key, security_id)
    attached: List[Tuple[str, str]] = field(default_factory=list)    # (subject_key, security_id)
    deferred: List[Tuple[str, str]] = field(default_factory=list)    # (subject_key, reason)
    conflicts: List[Tuple[str, str]] = field(default_factory=list)   # (subject_key, reason)
    rows_added: int = 0
    rows_unchanged: int = 0
    flags_raised: int = 0


def _row_to_mapping(row: SecurityIdentifierMapping) -> IdentifierMapping:
    return IdentifierMapping(
        subject_key=row.subject_key or row.security_id,
        id_type=IdentifierType(row.id_type),
        value=row.value,
        known_at=row.known_at,
        source=row.source,
        validation_status=ValidationStatus(row.validation_status),
        valid_from=row.valid_from,
        valid_to=row.valid_to,
        exchange=row.exchange or None,
    )


class SecurityRegistry:
    def __init__(self, session: Session) -> None:
        require_research_bind(session)       # never the production database
        self.session = session

    # ------------------------------------------------------------------ IDs

    def create_security(self, origin_source: str, origin_note: Optional[str] = None) -> str:
        """Issue a new ID. Callers other than ``ingest`` take responsibility
        for having security-level evidence that this is a new security."""
        if not (origin_source or "").strip():
            raise ValueError("origin_source is required")
        alloc = SecurityIdAllocation()
        self.session.add(alloc)
        self.session.flush()
        security_id = format_security_id(alloc.id)
        self.session.add(Security(security_id=security_id, origin_source=origin_source, origin_note=origin_note))
        self.session.flush()
        return security_id

    def exists(self, security_id: str) -> bool:
        return self.session.get(Security, security_id) is not None

    def _require(self, security_id: str) -> None:
        if not self.exists(security_id):
            raise KeyError(f"unknown security_id {security_id!r}")

    # ------------------------------------------------------------- mappings

    def add_mapping(self, security_id: str, mapping: IdentifierMapping) -> bool:
        """Append a mapping version. Returns False when the latest version of
        the same mapping already says the same thing (idempotent re-ingest)."""
        self._require(security_id)
        latest = (
            self.session.query(SecurityIdentifierMapping)
            .filter_by(security_id=security_id, mapping_key=mapping.mapping_key)
            .order_by(SecurityIdentifierMapping.version.desc())
            .first()
        )
        if latest is not None:
            if (latest.valid_to == mapping.valid_to
                    and latest.validation_status == mapping.validation_status.value):
                return False
            # Replaying a delivery that holds the whole history of a mapping (open
            # version, then the version that closed it) offers the earlier versions
            # again. A row that is exactly an earlier version, known_at included,
            # is not a new fact.
            replay = (
                self.session.query(SecurityIdentifierMapping)
                .filter_by(security_id=security_id, mapping_key=mapping.mapping_key,
                           valid_to=mapping.valid_to, known_at=mapping.known_at,
                           validation_status=mapping.validation_status.value)
                .first()
            )
            if replay is not None:
                return False
            if mapping.known_at < latest.known_at:
                raise ValueError(
                    f"mapping {mapping.mapping_key} for {security_id}: new version known_at "
                    f"{mapping.known_at} is before version {latest.version} known_at {latest.known_at}"
                )
        self.session.add(SecurityIdentifierMapping(
            security_id=security_id,
            id_type=mapping.id_type.value,
            value=mapping.value,
            exchange=mapping.exchange or "",
            valid_from=mapping.valid_from,
            valid_to=mapping.valid_to,
            known_at=mapping.known_at,
            source=mapping.source,
            validation_status=mapping.validation_status.value,
            subject_key=mapping.subject_key,
            mapping_key=mapping.mapping_key,
            version=(latest.version + 1) if latest is not None else 1,
        ))
        self.session.flush()
        return True

    def _effective(self, rows: Iterable[SecurityIdentifierMapping],
                   knowledge_date: Optional[date]) -> List[SecurityIdentifierMapping]:
        """Latest version of each mapping knowable on ``knowledge_date``."""
        best: Dict[Tuple[str, str], SecurityIdentifierMapping] = {}
        for r in rows:
            if knowledge_date is not None and r.known_at > knowledge_date:
                continue
            k = (r.security_id, r.mapping_key)
            if k not in best or r.version > best[k].version:
                best[k] = r
        return list(best.values())

    def mappings_for(self, security_id: str, as_of: Optional[date] = None,
                     knowledge_date: Optional[date] = None) -> List[IdentifierMapping]:
        """Current (non-rejected) mappings of a security, optionally those valid on ``as_of``."""
        rows = self.session.query(SecurityIdentifierMapping).filter_by(security_id=security_id).all()
        out = []
        for r in self._effective(rows, knowledge_date):
            if r.validation_status == ValidationStatus.REJECTED.value:
                continue
            m = _row_to_mapping(r)
            if as_of is None or m.covers(as_of):
                out.append(m)
        return sorted(out, key=lambda m: (m.id_type.value, m.value, m.valid_from or date.min))

    # ----------------------------------------------------------- resolution

    def resolve(
        self,
        id_type: Union[IdentifierType, str],
        value: str,
        as_of: date,
        *,
        exchange: Optional[str] = None,
        knowledge_date: Optional[date] = None,
        include_unvalidated: bool = False,
        include_inferred: bool = False,
    ) -> Resolution:
        """(identifier, as-of date) -> security ID, with an explicit outcome.

        ``knowledge_date`` restricts the answer to mappings known on or before
        that date (point-in-time resolution). Unvalidated mappings are ignored
        unless ``include_unvalidated``; rejected ones always are.

        A validated mapping on ``as_of`` always decides. When only inferred
        mappings cover the date the outcome is ``unknown`` (``only_inferred``,
        candidates listed) unless ``include_inferred``; then one inferred
        security gives the outcome ``inferred`` and several give ``ambiguous``.
        ``resolved`` is never returned for a date that was not observed."""
        id_type = IdentifierType(id_type)
        try:
            norm = normalise_identifier(id_type, value)
        except ValueError as e:
            return Resolution(ResolutionOutcome.UNKNOWN, None, (), "malformed_identifier", str(e))
        exch = (exchange or "").strip().upper()

        rows = self.session.query(SecurityIdentifierMapping).filter_by(id_type=id_type.value, value=norm).all()
        label = f"{id_type.value} {norm}" + (f" on {exch}" if exch else "")
        if not rows:
            return Resolution(ResolutionOutcome.UNKNOWN, None, (), "no_mapping", f"no mapping recorded for {label}")

        live = [r for r in self._effective(rows, knowledge_date)
                if r.validation_status != ValidationStatus.REJECTED.value]
        if exch:
            live = [r for r in live if r.exchange == exch]
        if not live:
            why = "known by the knowledge date" if knowledge_date else "that is not rejected"
            return Resolution(ResolutionOutcome.UNKNOWN, None, (), "no_usable_mapping",
                              f"no mapping for {label} {why}")

        on_date = [r for r in live if _row_to_mapping(r).covers(as_of)]
        if not on_date:
            return Resolution(ResolutionOutcome.UNKNOWN, None, tuple(sorted({r.security_id for r in live})),
                              "not_valid_on_date",
                              f"{label} is mapped, but no mapping is valid on {as_of.isoformat()}")

        inferred = [r for r in on_date if r.validation_status == ValidationStatus.INFERRED.value]
        on_date = [r for r in on_date if r.validation_status != ValidationStatus.INFERRED.value]
        usable = on_date if include_unvalidated else [
            r for r in on_date if r.validation_status == ValidationStatus.VALIDATED.value]
        if not usable and inferred:
            cands = tuple(sorted({r.security_id for r in inferred}))
            spans = "; ".join(f"{r.security_id} {r.valid_from}..{r.valid_to} ({r.source})" for r in inferred)
            if not include_inferred:
                return Resolution(ResolutionOutcome.UNKNOWN, None, cands, "only_inferred",
                                  f"{label} was not observed on {as_of.isoformat()}; inferred only: {spans}")
            if len(cands) > 1:
                return Resolution(ResolutionOutcome.AMBIGUOUS, None, cands, "multiple_inferred",
                                  f"{label} is inferred for {len(cands)} securities on {as_of.isoformat()}: {spans}")
            return Resolution(ResolutionOutcome.INFERRED, cands[0], cands, "inferred_mapping",
                              f"{label} was not observed on {as_of.isoformat()}; inferred: {spans}")
        if not usable:
            return Resolution(ResolutionOutcome.UNKNOWN, None, tuple(sorted({r.security_id for r in on_date})),
                              "only_unvalidated",
                              f"{label} has only unvalidated mappings on {as_of.isoformat()}")

        candidates = tuple(sorted({r.security_id for r in usable}))
        if len(candidates) > 1:
            code = "issuer_level_identifier" if id_type is IdentifierType.CIK else "multiple_securities"
            return Resolution(ResolutionOutcome.AMBIGUOUS, None, candidates, code,
                              f"{label} maps to {len(candidates)} securities on {as_of.isoformat()}: "
                              f"{', '.join(candidates)}")

        note = ""
        if any(r.valid_from is None for r in usable):
            note = " (matched mapping has no recorded start date)"
        return Resolution(ResolutionOutcome.RESOLVED, candidates[0], candidates, "single_mapping",
                          f"{label} maps to one security on {as_of.isoformat()}{note}")

    # --------------------------------------------------------------- ingest

    def _flag(self, security_id: Optional[str], kind: str, detail: str, source: str) -> None:
        self.session.add(SecurityReviewFlag(security_id=security_id, kind=kind, detail=detail, source=source))
        self.session.flush()

    def _securities_matching(self, m: IdentifierMapping) -> set:
        rows = self.session.query(SecurityIdentifierMapping).filter_by(id_type=m.id_type.value, value=m.value).all()
        hits = set()
        for r in self._effective(rows, None):
            if r.validation_status in (ValidationStatus.REJECTED.value, ValidationStatus.INFERRED.value):
                continue                 # an inferred interval is not an observation: it raises no overlap
            if m.id_type is IdentifierType.TICKER and (r.exchange or "") != (m.exchange or ""):
                continue
            if m.overlaps(r.valid_from, r.valid_to):
                hits.add(r.security_id)
        return hits

    def ingest(self, source: Union[IdentifierMappingSource, Iterable[IdentifierMapping]]) -> IngestReport:
        """Attach a delivery of mappings, grouped by ``subject_key``.

        Per group: the validated/unvalidated FIGI and CUSIP rows are looked up
        among existing mappings with overlapping validity.

        * exactly one existing security matches -> rows are attached to it
        * none matches -> a new ID is created only if the group has at least
          one VALIDATED FIGI or CUSIP; otherwise the group is deferred
        * more than one matches -> nothing is attached, a review flag is raised
          (two IDs are never merged)

        A ticker row whose interval overlaps another security's interval for
        the same ticker and exchange is stored and flagged; ``resolve`` then
        reports that ticker as ambiguous over the overlap."""
        rows = list(source.iter_mappings()) if hasattr(source, "iter_mappings") else list(source)
        groups: Dict[str, List[IdentifierMapping]] = {}
        for m in rows:
            groups.setdefault(m.subject_key, []).append(m)

        report = IngestReport()
        for subject_key, group in groups.items():
            strong = [m for m in group
                      if m.id_type in STRONG_IDENTIFIER_TYPES and m.validation_status is not ValidationStatus.REJECTED]
            matched: set = set()
            for m in strong:
                matched |= self._securities_matching(m)

            if len(matched) > 1:
                reason = (f"FIGI/CUSIP rows of {subject_key} match {len(matched)} existing securities "
                          f"({', '.join(sorted(matched))}); not attached, IDs are never merged")
                self._flag(None, FLAG_MAPPING_CONFLICT, reason, group[0].source)
                report.conflicts.append((subject_key, reason))
                report.flags_raised += 1
                continue

            if matched:
                security_id = next(iter(matched))
                report.attached.append((subject_key, security_id))
            else:
                if not any(m.validation_status is ValidationStatus.VALIDATED for m in strong):
                    report.deferred.append((
                        subject_key,
                        "no validated FIGI or CUSIP: a ticker, a CIK or an unvalidated row cannot create an ID",
                    ))
                    continue
                security_id = self.create_security(group[0].source, f"subject_key={subject_key}")
                report.created.append((subject_key, security_id))

            for m in group:
                if m.id_type is IdentifierType.TICKER and m.validation_status is not ValidationStatus.REJECTED:
                    others = self._securities_matching(m) - {security_id}
                    if others:
                        self._flag(
                            security_id, FLAG_TICKER_OVERLAP,
                            f"ticker {m.value} ({m.exchange or 'no exchange'}) "
                            f"{m.valid_from}..{m.valid_to} overlaps {', '.join(sorted(others))}",
                            m.source,
                        )
                        report.flags_raised += 1
                if self.add_mapping(security_id, m):
                    report.rows_added += 1
                else:
                    report.rows_unchanged += 1
        return report
