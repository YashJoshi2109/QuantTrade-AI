"""Point-in-time tradable universe, keyed by security ID, inactive members included.

``PointInTimeUniverse(md, config).on(t)`` answers: which securities of the
pinned snapshot were identified, tradable members on signal date ``t``, using
only what was dated and known on or before ``t``? A security that was delisted,
acquired or failed AFTER ``t`` is a member on ``t`` like any other: nothing
about its later fate is read. What became of the members is reported
separately (``outcome_snapshot``), as the evidence the survivorship gate needs.

Every candidate of the snapshot that is not a member is listed with a reason:

    identity_not_known_on_date   no mapping of a membership identifier type was known by ``t``
    no_valid_identifier_on_date  such mappings were known, none valid on ``t`` (not listed that day)
    identity_unresolved          a mapping is valid on ``t`` but none of them is validated
    identity_ambiguous           a validated identifier valid on ``t`` also maps to another security
    history_ended                a terminal status (delisted / acquired / bankrupt) known and effective by ``t``
    no_bar_on_signal_date        no raw bar on ``t``
    insufficient_history         fewer raw bars up to ``t`` than ``min_history_sessions``
    below_min_price              raw close on ``t`` under ``min_price``
    below_min_dollar_volume      median raw dollar volume under ``min_median_dollar_volume``
    security_class_unknown       a class filter is configured and the classifier has no answer
    security_class_not_eligible  the class is not in ``security_classes``

An ambiguous or unresolved identity is never guessed in.

Thin adapter over #240 (``PinnedIdentity``): ``PinnedData.mappings`` filters by
the snapshot's knowledge date, not by a per-date knowledge cutoff, and the
registry's ``resolve`` does not read through the snapshot's high-water mark.
Membership needs both, so the pinned mapping rows are read here, by row id
first and by ``known_at <= t`` second. Ambiguity is assessed among the
snapshot's own securities: rows of a security outside the snapshot are not
pinned and are not read.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import date
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from app.models.security_master import SecurityIdentifierMapping
from data.security_master.identifiers import ValidationStatus
from data.security_master.market_data import PointInTimeMarketData, PredictiveView
from data.security_master.status import HistoryStatus, UniverseSnapshot
from ml.pit_dataset.config import UniverseConfig

# (security_id, as_of) -> security class, or None when it is not known on that date.
SecurityClassifier = Callable[[str, date], Optional[str]]

REASON_NOT_KNOWN = "identity_not_known_on_date"
REASON_NOT_VALID = "no_valid_identifier_on_date"
REASON_UNRESOLVED = "identity_unresolved"
REASON_AMBIGUOUS = "identity_ambiguous"
REASON_ENDED = "history_ended"
REASON_NO_BAR = "no_bar_on_signal_date"
REASON_HISTORY = "insufficient_history"
REASON_PRICE = "below_min_price"
REASON_VOLUME = "below_min_dollar_volume"
REASON_CLASS_UNKNOWN = "security_class_unknown"
REASON_CLASS = "security_class_not_eligible"
IDENTITY_REASONS = (REASON_NOT_KNOWN, REASON_UNRESOLVED, REASON_AMBIGUOUS)


@dataclass(frozen=True)
class MappingRow:
    security_id: str
    id_type: str
    value: str
    exchange: str
    valid_from: Optional[date]
    valid_to: Optional[date]
    known_at: date
    validation_status: str
    version: int
    source: str
    mapping_key: str

    def covers(self, on: date) -> bool:
        return (self.valid_from is None or self.valid_from <= on) and (self.valid_to is None or on <= self.valid_to)

    @property
    def validated(self) -> bool:
        return self.validation_status == ValidationStatus.VALIDATED.value


class PinnedIdentity:
    """Identifier mappings of the snapshot's securities, exactly as pinned, with a
    knowledge cutoff per question."""

    def __init__(self, md: PointInTimeMarketData) -> None:
        pinned = md.pinned
        mark = pinned.high_water[SecurityIdentifierMapping.__tablename__]
        ids = list(pinned.manifest.universe.security_ids)
        rows = (pinned.session.query(SecurityIdentifierMapping)
                .filter(SecurityIdentifierMapping.id <= mark, SecurityIdentifierMapping.security_id.in_(ids))
                .order_by(SecurityIdentifierMapping.id).all())
        self._rows: Tuple[MappingRow, ...] = tuple(MappingRow(
            r.security_id, r.id_type, r.value, r.exchange or "", r.valid_from, r.valid_to, r.known_at,
            r.validation_status, r.version, r.source, r.mapping_key) for r in rows)
        self._known: Dict[date, Tuple[MappingRow, ...]] = {}

    def known(self, known_by: date) -> Tuple[MappingRow, ...]:
        """Latest version of each mapping among the versions known on or before
        ``known_by``; rejected mappings dropped."""
        if known_by not in self._known:
            best: Dict[Tuple[str, str], MappingRow] = {}
            for r in self._rows:
                if r.known_at > known_by:
                    continue
                k = (r.security_id, r.mapping_key)
                if k not in best or r.version > best[k].version:
                    best[k] = r
            self._known[known_by] = tuple(
                r for r in best.values() if r.validation_status != ValidationStatus.REJECTED.value)
        return self._known[known_by]

    def of(self, security_id: str, known_by: date, id_types: Sequence[str],
           sources: Optional[Sequence[str]] = None) -> List[MappingRow]:
        return [r for r in self.known(known_by) if r.security_id == security_id and r.id_type in id_types
                and (sources is None or r.source in sources)]

    def holders(self, row: MappingRow, on: date, known_by: date) -> List[str]:
        """Every security with a validated mapping of the same identifier valid on ``on``."""
        return sorted({r.security_id for r in self.known(known_by)
                       if r.id_type == row.id_type and r.value == row.value and r.exchange == row.exchange
                       and r.validated and r.covers(on)})

    def issuer_cik(self, security_id: str, on: date) -> Tuple[Optional[str], str]:
        """(CIK, "") when exactly one validated CIK mapping is valid on ``on`` and
        was known by ``on``; (None, why) otherwise."""
        rows = [r for r in self.of(security_id, on, ("cik",)) if r.validated and r.covers(on)]
        values = sorted({r.value for r in rows})
        if len(values) == 1:
            return values[0], ""
        return None, "no validated CIK known on the date" if not values else f"{len(values)} CIKs valid on the date"


@dataclass(frozen=True)
class UniverseMember:
    security_id: str
    status: str                              # history status on the signal date
    identifiers: Tuple[Tuple[str, str], ...]  # the validated identifiers that make it a member


@dataclass(frozen=True)
class UniverseExclusion:
    security_id: str
    reason: str
    detail: str


@dataclass(frozen=True)
class UniverseOnDate:
    signal_date: date
    config_version: str
    members: Tuple[UniverseMember, ...]
    excluded: Tuple[UniverseExclusion, ...]
    status_counts: Dict[str, int]            # members by status ON the signal date; every status present

    @property
    def member_ids(self) -> Tuple[str, ...]:
        return tuple(m.security_id for m in self.members)

    @property
    def excluded_counts(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for e in self.excluded:
            out[e.reason] = out.get(e.reason, 0) + 1
        return dict(sorted(out.items()))

    def reason_for(self, security_id: str) -> Optional[str]:
        return next((e.reason for e in self.excluded if e.security_id == security_id), None)


class PointInTimeUniverse:
    def __init__(self, md: PointInTimeMarketData, config: Optional[UniverseConfig] = None, *,
                 classifier: Optional[SecurityClassifier] = None) -> None:
        self.md = md
        self.config = config or UniverseConfig()
        if self.config.security_classes is not None and classifier is None:
            raise ValueError("security_classes is configured but no point-in-time classifier was supplied: "
                             "the security master stores no security class")
        self.classifier = classifier
        self.identity = PinnedIdentity(md)
        self._cache: Dict[date, UniverseOnDate] = {}

    @property
    def candidates(self) -> Tuple[str, ...]:
        return tuple(self.md.manifest.universe.security_ids)

    # ------------------------------------------------------------------ one date

    def _identity(self, security_id: str, t: date) -> Tuple[Optional[Tuple[Tuple[str, str], ...]], str, str]:
        cfg = self.config
        known = self.identity.of(security_id, t, cfg.identifier_types, cfg.identifier_sources)
        kinds = "/".join(cfg.identifier_types)
        if not known:
            return None, REASON_NOT_KNOWN, f"no {kinds} mapping was known on or before {t}"
        valid = [r for r in known if r.covers(t)]
        if not valid:
            return None, REASON_NOT_VALID, f"{len(known)} {kinds} mapping(s) known by {t}, none valid on it"
        validated = [r for r in valid if r.validated]
        if not validated:
            return None, REASON_UNRESOLVED, (f"{len(valid)} {kinds} mapping(s) valid on {t}, none validated "
                                             f"({', '.join(sorted({r.source for r in valid}))})")
        for r in validated:
            others = [s for s in self.identity.holders(r, t, t) if s != security_id]
            if others:
                return None, REASON_AMBIGUOUS, (f"{r.id_type} {r.value} is also a validated identifier of "
                                                f"{', '.join(others)} on {t}")
        return tuple(sorted({(r.id_type, r.value) for r in validated})), "", ""

    def _eligibility(self, security_id: str, t: date, view: PredictiveView) -> Tuple[str, str]:
        cfg = self.config
        bars = view.bars
        on_date = bars[-1] if bars and bars[-1].bar_date == t else None
        if cfg.require_bar_on_signal_date and on_date is None:
            last = bars[-1].bar_date if bars else None
            return REASON_NO_BAR, f"no raw bar on {t} (last bar: {last})"
        if len(bars) < cfg.min_history_sessions:
            return REASON_HISTORY, f"{len(bars)} raw bar(s) up to {t} < {cfg.min_history_sessions}"
        if cfg.min_price is not None:
            if on_date is None or on_date.close < cfg.min_price:
                return REASON_PRICE, (f"raw close {on_date.close if on_date else None} on {t} < {cfg.min_price}")
        if cfg.min_median_dollar_volume is not None:
            window = bars[-cfg.dollar_volume_lookback_sessions:]
            median = statistics.median(b.close * b.volume for b in window) if window else 0.0
            if len(window) < cfg.dollar_volume_lookback_sessions or median < cfg.min_median_dollar_volume:
                return REASON_VOLUME, (f"median dollar volume {median:.2f} over {len(window)} bar(s) < "
                                       f"{cfg.min_median_dollar_volume}")
        if cfg.security_classes is not None:
            cls = self.classifier(security_id, t)
            if cls is None:
                return REASON_CLASS_UNKNOWN, f"the classifier has no class for {security_id} on {t}"
            if cls not in cfg.security_classes:
                return REASON_CLASS, f"class {cls!r} is not in {list(cfg.security_classes)}"
        return "", ""

    def on(self, signal_date: date) -> UniverseOnDate:
        """Members and exclusions on ``signal_date``, from what was known on it."""
        t = signal_date
        if t in self._cache:
            return self._cache[t]
        if t > self.md.knowledge_date:
            raise ValueError(f"signal date {t} is after the snapshot's knowledge date {self.md.knowledge_date}")
        members: List[UniverseMember] = []
        excluded: List[UniverseExclusion] = []
        for sid in self.candidates:
            identifiers, reason, detail = self._identity(sid, t)
            if identifiers is None:
                excluded.append(UniverseExclusion(sid, reason, detail))
                continue
            status = self.md.pinned.status_as_of(sid, t)
            ended_on = status.effective_date or status.evidence_date
            if status.is_terminal and ended_on is not None and ended_on <= t:
                excluded.append(UniverseExclusion(
                    sid, REASON_ENDED, f"{status.status.value} effective {ended_on} "
                                       f"(evidence {status.evidence_source}, {status.evidence_date})"))
                continue
            reason, detail = self._eligibility(sid, t, self.md.predictive(sid, t))
            if reason:
                excluded.append(UniverseExclusion(sid, reason, detail))
                continue
            members.append(UniverseMember(sid, status.status.value, identifiers))
        counts = {s.value: 0 for s in HistoryStatus}
        for m in members:
            counts[m.status] += 1
        out = UniverseOnDate(t, self.config.version, tuple(members), tuple(excluded), counts)
        self._cache[t] = out
        return out

    # ------------------------------------------------------------- survivorship

    def outcome_snapshot(self, signal_date: date, status_as_of: Optional[date] = None) -> UniverseSnapshot:
        """The members of ``signal_date`` with their status on a LATER date
        (default: the snapshot's knowledge date): how many of the securities
        that were in the universe then have since been delisted, acquired or
        gone bankrupt. This reads later knowledge on purpose and is evidence
        for the survivorship gate only; it never feeds membership or features."""
        as_of = status_as_of or self.md.knowledge_date
        if as_of < signal_date:
            raise ValueError(f"status_as_of {as_of} is before the membership date {signal_date}")
        members = tuple(self.md.pinned.status_as_of(sid, as_of) for sid in self.on(signal_date).member_ids)
        counts = {s.value: 0 for s in HistoryStatus}
        for m in members:
            counts[m.status.value] += 1
        return UniverseSnapshot(signal_date, as_of, members, counts)


__all__ = ["IDENTITY_REASONS", "MappingRow", "PinnedIdentity", "PointInTimeUniverse", "SecurityClassifier",
           "UniverseExclusion", "UniverseMember", "UniverseOnDate"] + [n for n in dir() if n.startswith("REASON_")]
