"""Snapshot pinning: an immutable manifest of exactly what a computation read.

Every store a computation reads is append-only and versioned, so a snapshot is
not a copy of the data. It is a compact description from which the same view
is rebuilt exactly:

* ``knowledge_date``  the market-knowledge cutoff: no bar dated after it, no
  action, mapping, status evidence, quality event or coverage interval that
  became known after it
* per store, a **high-water mark** (the highest row id that existed) plus the
  row count and a SHA-256 of the pinned rows of the universe
* ``calendar_version``  the trading calendar's hash for [epoch, knowledge_date]
* the universe definition (name, the security IDs, how they were chosen) and
  the raw price series (``price_source``)

``snapshot_id`` is the SHA-256 of the canonical manifest. The same data and the
same parameters always give the same id.

Why a row-id high-water mark and not ``recorded_at``: ``recorded_at`` is set by
the writer (an ingest stores the vendor fetch time, which can be earlier than a
row written before it), so it cannot bound "what existed". Row ids of an
append-only table only grow. Reads through ``PinnedData`` filter every table by
``id <= mark`` first and by knowledge date second, so later appends, vendor
restatements, action revisions, cancellations, new evidence and resolved
events are invisible to the snapshot whatever dates they carry.

Integrity: opening a snapshot recomputes the per-store hashes and the calendar
version and raises ``SnapshotIntegrityError`` on any difference. That detects
the two ways the guarantee can be broken from outside: a row changed or removed
with raw SQL (the ORM refuses it), and, on PostgreSQL, a transaction that was
open while the snapshot was taken and committed a lower id afterwards. Take
snapshots when no ingest is running.

Stores pinned: raw price bars, corporate actions, action verifications,
identifier mappings (registry), history-status evidence, quality events and
their resolutions, coverage intervals and their retractions.
"""
from __future__ import annotations

import hashlib
import json
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.pit_data import (ActionVerification, CoverageInterval, CoverageRetraction, DataQualityEvent,
                                 DataQualityResolution, SnapshotRecord)
from app.models.security_master import (CorporateAction, RawPriceBar, Security, SecurityIdentifierMapping,
                                        SecurityStatusEvidence)
from data.research_db.guard import require_research_bind
from data.security_master.corporate_actions import CorporateActionRecord, _to_record
from data.security_master.quality import QualityStore
from data.security_master.raw_prices import RawBar
from data.security_master.status import SecurityHistoryStatus, StatusStore
from data.security_master.trading_calendar import (CALENDAR_EPOCH, RULESET, TradingCalendar,
                                                    pinned_cache_securities)

MANIFEST_SCHEMA = 1


class SnapshotIntegrityError(RuntimeError):
    """The stores no longer reproduce what the snapshot pinned."""


@dataclass(frozen=True)
class UniverseDefinition:
    name: str
    security_ids: Tuple[str, ...]
    definition: str = ""                 # how the members were chosen, in words

    def __post_init__(self) -> None:
        ids = tuple(sorted(set(self.security_ids)))
        if not ids:
            raise ValueError("a universe needs at least one security")
        if not (self.name or "").strip():
            raise ValueError("a universe needs a name")
        object.__setattr__(self, "security_ids", ids)


@dataclass(frozen=True)
class StoreMark:
    table: str
    max_id: int          # highest row id of the table when the snapshot was taken (0: empty)
    rows: int            # pinned rows of the universe
    sha256: str          # over those rows, in id order


@dataclass(frozen=True)
class SnapshotManifest:
    knowledge_date: date
    price_source: str
    universe: UniverseDefinition
    calendar_version: str
    stores: Tuple[StoreMark, ...]
    schema: int = MANIFEST_SCHEMA

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": self.schema, "knowledge_date": self.knowledge_date.isoformat(),
            "price_source": self.price_source,
            "universe": {"name": self.universe.name, "security_ids": list(self.universe.security_ids),
                         "definition": self.universe.definition},
            "calendar": {"ruleset": RULESET, "epoch": CALENDAR_EPOCH.isoformat(), "version": self.calendar_version},
            "stores": {m.table: {"max_id": m.max_id, "rows": m.rows, "sha256": m.sha256} for m in self.stores},
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @property
    def snapshot_id(self) -> str:
        return hashlib.sha256(self.to_json().encode()).hexdigest()

    @property
    def high_water(self) -> Dict[str, int]:
        return {m.table: m.max_id for m in self.stores}

    @classmethod
    def from_json(cls, text: str) -> "SnapshotManifest":
        d = json.loads(text)
        if d.get("schema") != MANIFEST_SCHEMA:
            raise SnapshotIntegrityError(f"unknown manifest schema {d.get('schema')!r}")
        u = d["universe"]
        return cls(
            knowledge_date=date.fromisoformat(d["knowledge_date"]), price_source=d["price_source"],
            universe=UniverseDefinition(u["name"], tuple(u["security_ids"]), u.get("definition", "")),
            calendar_version=d["calendar"]["version"],
            stores=tuple(StoreMark(t, m["max_id"], m["rows"], m["sha256"]) for t, m in sorted(d["stores"].items())))


def _security_filter(model, ids: Sequence[str], price_source: str, session: Session):
    """The pinned rows of one store that belong to the universe (a SQLAlchemy criterion)."""
    if model is RawPriceBar:
        return (RawPriceBar.security_id.in_(ids)) & (RawPriceBar.source == price_source)
    if model is DataQualityResolution:
        return DataQualityResolution.event_id.in_(
            session.query(DataQualityEvent.id).filter(DataQualityEvent.security_id.in_(ids)))
    if model is CoverageRetraction:
        return CoverageRetraction.coverage_id.in_(
            session.query(CoverageInterval.id).filter(CoverageInterval.security_id.in_(ids)))
    return model.security_id.in_(ids)


PINNED_MODELS = (RawPriceBar, CorporateAction, ActionVerification, SecurityIdentifierMapping,
                 SecurityStatusEvidence, DataQualityEvent, DataQualityResolution, CoverageInterval,
                 CoverageRetraction)


MARK_PAGE_ROWS = 2000


def _mark(session: Session, model, max_id: int, ids: Sequence[str], price_source: str) -> StoreMark:
    cols = [c.name for c in model.__table__.columns]
    h = hashlib.sha256(model.__tablename__.encode())
    n = 0
    q = (session.query(model).filter(model.id <= max_id, _security_filter(model, ids, price_source, session))
         .order_by(model.id))
    # Keyset pages by id (same rows, same order as one ordered scan) instead of a server-side
    # cursor: a cursor needs an open transaction, and the long zone 06/07 phases read with none
    # open (data.research_db.session.reads_outside_transactions). Each page is a short statement.
    last = None
    while True:
        page = (q if last is None else q.filter(model.id > last)).limit(MARK_PAGE_ROWS).all()
        for row in page:
            h.update(("\n" + "|".join(repr(getattr(row, c)) for c in cols)).encode())
            n += 1
        if len(page) < MARK_PAGE_ROWS:
            break
        last = page[-1].id
    return StoreMark(model.__tablename__, max_id, n, h.hexdigest())


class SnapshotStore:
    def __init__(self, session: Session, *, calendar: Optional[TradingCalendar] = None) -> None:
        require_research_bind(session)       # never the production database
        self.session = session
        self.calendar = calendar or TradingCalendar()

    def _calendar_version(self, knowledge_date: date) -> str:
        return self.calendar.version(CALENDAR_EPOCH, knowledge_date)

    def create(self, *, knowledge_date: date, price_source: str, universe: UniverseDefinition) -> SnapshotManifest:
        """Pin the current state of every store for ``universe``. Idempotent: the
        same state and parameters return the manifest already stored."""
        if not (price_source or "").strip():
            raise ValueError("price_source (the raw vendor series) is required")
        for sid in universe.security_ids:
            if self.session.get(Security, sid) is None:
                raise KeyError(f"unknown security_id {sid!r}")
        self.session.flush()
        marks = []
        for model in PINNED_MODELS:
            max_id = self.session.query(func.max(model.id)).scalar() or 0
            marks.append(_mark(self.session, model, max_id, universe.security_ids, price_source))
        manifest = SnapshotManifest(knowledge_date, price_source, universe,
                                    self._calendar_version(knowledge_date),
                                    tuple(sorted(marks, key=lambda m: m.table)))
        if self.session.get(SnapshotRecord, manifest.snapshot_id) is None:
            self.session.add(SnapshotRecord(snapshot_id=manifest.snapshot_id, knowledge_date=knowledge_date,
                                            manifest=manifest.to_json()))
            self.session.flush()
        return manifest

    def load(self, snapshot_id: str) -> SnapshotManifest:
        row = self.session.get(SnapshotRecord, snapshot_id)
        if row is None:
            raise KeyError(f"no snapshot {snapshot_id!r}")
        manifest = SnapshotManifest.from_json(row.manifest)
        if manifest.snapshot_id != snapshot_id:
            raise SnapshotIntegrityError(f"stored manifest of {snapshot_id} hashes to {manifest.snapshot_id}")
        return manifest

    def verify(self, manifest: SnapshotManifest) -> None:
        """Raise unless the stores and the calendar still reproduce the manifest."""
        problems: List[str] = []
        by_table = {m.__tablename__: m for m in PINNED_MODELS}
        for mark in manifest.stores:
            model = by_table.get(mark.table)
            if model is None:
                problems.append(f"{mark.table}: not a pinned store")
                continue
            now = _mark(self.session, model, mark.max_id, manifest.universe.security_ids, manifest.price_source)
            if (now.rows, now.sha256) != (mark.rows, mark.sha256):
                problems.append(f"{mark.table}: {now.rows} pinned rows (manifest {mark.rows}), content hash differs")
        if set(by_table) != {m.table for m in manifest.stores}:
            problems.append("the manifest does not pin every store")
        if self._calendar_version(manifest.knowledge_date) != manifest.calendar_version:
            problems.append("the trading calendar for the snapshot's range has changed since it was taken")
        if problems:
            raise SnapshotIntegrityError(f"snapshot {manifest.snapshot_id[:12]}: " + "; ".join(problems))


@dataclass(frozen=True)
class PinnedAction:
    record: CorporateActionRecord
    status: Optional[str]                    # verified | reported_unconfirmable | revoked | None
    return_error_bound: Optional[float]      # set for reported_unconfirmable when recorded
    policy_version: Optional[str]


class _PinnedStatusStore(StatusStore):
    def __init__(self, session: Session, pinned: "PinnedData") -> None:
        super().__init__(session)
        self._pinned = pinned

    def _rows(self, security_id: str, as_of: date):
        rows = self._pinned.pinned_rows(SecurityStatusEvidence, security_id)
        return sorted((r for r in rows if r.evidence_date <= as_of), key=lambda r: (r.evidence_date, r.id))

    def _reference_bar(self, security_id: str, price_source: str, as_of: date):
        bars = self._pinned.raw_bars(security_id, end=as_of)
        return bars[-1] if bars else None


class PinnedData:
    """Read-only access to exactly the rows a snapshot pinned. Keyed by security ID."""

    def __init__(self, session: Session, manifest: SnapshotManifest, *,
                 calendar: Optional[TradingCalendar] = None, verify: bool = True) -> None:
        self.session = session
        self.manifest = manifest
        self.calendar = calendar or TradingCalendar()
        self.high_water = manifest.high_water
        if verify:
            SnapshotStore(session, calendar=self.calendar).verify(manifest)
        self.quality = QualityStore(session, calendar=self.calendar, high_water=self.high_water)

    @property
    def knowledge_date(self) -> date:
        return self.manifest.knowledge_date

    @property
    def price_source(self) -> str:
        return self.manifest.price_source

    def _member(self, security_id: str) -> None:
        if security_id not in self.manifest.universe.security_ids:
            raise KeyError(f"{security_id!r} is not in the snapshot's universe {self.manifest.universe.name!r}")

    def _bound(self, as_of: Optional[date]) -> date:
        if as_of is None:
            return self.knowledge_date
        if as_of > self.knowledge_date:
            raise ValueError(f"{as_of} is after the snapshot's knowledge date {self.knowledge_date}")
        return as_of

    def raw_bars(self, security_id: str, *, start: Optional[date] = None,
                 end: Optional[date] = None) -> List[RawBar]:
        """Pinned version of each raw bar dated in [start, min(end, knowledge date)], oldest first."""
        self._member(security_id)
        end = min(end, self.knowledge_date) if end is not None else self.knowledge_date
        dates, bars = self._pinned_series(security_id)
        lo = bisect_left(dates, start) if start is not None else 0
        return bars[lo:bisect_right(dates, end)]

    # Pinned rows are immutable (ids at or below the high-water mark never change), so the whole
    # pinned series of a security is read once and sliced. The dataset builder asks for the same
    # series once per signal date; reading it from the database each time cost ~10 ms a call.
    BAR_CACHE_SECURITIES = pinned_cache_securities()

    def pinned_rows(self, model, security_id: str) -> List[Any]:
        """Every pinned row of ``model`` for one security (id at or below the high-water mark),
        read once per security and kept (bounded): pinned rows never change."""
        cache: "OrderedDict[Tuple[str, str], List[Any]]" = self.__dict__.setdefault("_row_cache", OrderedDict())
        key = (model.__tablename__, security_id)
        hit = cache.get(key)
        if hit is not None:
            cache.move_to_end(key)
            return hit
        rows = self.session.query(model).filter(model.id <= self.high_water[model.__tablename__],
                                                model.security_id == security_id).all()
        cache[key] = rows
        if len(cache) > 4 * self.BAR_CACHE_SECURITIES:
            cache.popitem(last=False)
        return rows

    def _pinned_series(self, security_id: str) -> Tuple[List[date], List[RawBar]]:
        cache: "OrderedDict[str, Tuple[List[date], List[RawBar]]]" = self.__dict__.setdefault(
            "_bar_cache", OrderedDict())
        hit = cache.get(security_id)
        if hit is not None:
            cache.move_to_end(security_id)
            return hit
        q = self.session.query(RawPriceBar.bar_date, RawPriceBar.version, RawPriceBar.open, RawPriceBar.high,
                               RawPriceBar.low, RawPriceBar.close, RawPriceBar.volume).filter(
            RawPriceBar.id <= self.high_water[RawPriceBar.__tablename__],
            RawPriceBar.security_id == security_id, RawPriceBar.source == self.price_source,
            RawPriceBar.bar_date <= self.knowledge_date)
        best: Dict[date, Any] = {}
        for r in q.all():
            if r.bar_date not in best or r.version > best[r.bar_date].version:
                best[r.bar_date] = r
        ordered = sorted(best.items())
        series = ([d for d, _ in ordered], [RawBar(d, r.open, r.high, r.low, r.close, r.volume) for d, r in ordered])
        cache[security_id] = series
        if len(cache) > self.BAR_CACHE_SECURITIES:
            cache.popitem(last=False)
        return series

    def _latest_actions(self, security_id: str, known_by: date) -> List[CorporateAction]:
        best: Dict[str, CorporateAction] = {}
        for r in self.pinned_rows(CorporateAction, security_id):
            if r.known_at > known_by:
                continue
            if r.action_key not in best or r.version > best[r.action_key].version:
                best[r.action_key] = r
        return [r for r in best.values() if not r.cancelled]

    def actions_known_as_of(self, security_id: str, as_of: date) -> List[CorporateActionRecord]:
        """Per action the latest pinned version with ``known_at <= as_of``; withdrawn ones dropped."""
        self._member(security_id)
        out = [_to_record(r) for r in self._latest_actions(security_id, self._bound(as_of))]
        return sorted(out, key=lambda a: (a.effective_date, a.action_key))

    def effective_actions(self, security_id: str, after: date, through: date
                          ) -> List[Tuple[CorporateActionRecord, bool]]:
        """(action, verified) for every action effective in (after, through], as
        finally known by the snapshot's knowledge date, whenever it became known.
        ``verified`` is True when the pinned attestation of that exact version is 'verified'
        (and only then: 'reported_unconfirmable' is not verified)."""
        return [(a.record, a.status == "verified")
                for a in self.effective_actions_with_status(security_id, after, through)]

    def effective_actions_with_status(self, security_id: str, after: date, through: date
                                      ) -> List["PinnedAction"]:
        """Like ``effective_actions`` with the pinned verification status of each
        action's exact version (``verified``, ``reported_unconfirmable``,
        ``revoked`` or None) and, for an unconfirmable one, the recorded bound on
        the return error it can introduce."""
        self._member(security_id)
        latest: Dict[Tuple[str, int], ActionVerification] = {}
        for v in sorted(self.pinned_rows(ActionVerification, security_id), key=lambda v: v.id):
            if v.verified_on <= self.knowledge_date:
                latest[(v.action_key, v.action_version)] = v
        out = []
        for r in self._latest_actions(security_id, self.knowledge_date):
            if not (after < r.effective_date <= through):
                continue
            v = latest.get((r.action_key, r.version))
            bound, policy = None, None
            if v is not None and v.status == "reported_unconfirmable":
                try:
                    evidence = json.loads(v.evidence)
                    bound, policy = float(evidence["return_error_bound"]), evidence.get("policy_version")
                except (KeyError, TypeError, ValueError):
                    bound = None                 # no usable bound: the consumer must refuse
            out.append(PinnedAction(_to_record(r), v.status if v is not None else None, bound, policy))
        return sorted(out, key=lambda a: (a.record.effective_date, a.record.action_key))

    def status_as_of(self, security_id: str, as_of: Optional[date] = None) -> SecurityHistoryStatus:
        self._member(security_id)
        return _PinnedStatusStore(self.session, self).status_as_of(security_id, self._bound(as_of),
                                                                   price_source=self.price_source)

    def mappings(self, security_id: str, as_of: Optional[date] = None) -> List[Dict[str, Any]]:
        """Pinned registry mappings of a security as known by the knowledge date:
        latest version of each, rejected ones dropped, optionally those valid on ``as_of``."""
        self._member(security_id)
        rows = self.session.query(SecurityIdentifierMapping).filter(
            SecurityIdentifierMapping.id <= self.high_water[SecurityIdentifierMapping.__tablename__],
            SecurityIdentifierMapping.security_id == security_id,
            SecurityIdentifierMapping.known_at <= self.knowledge_date).all()
        best: Dict[str, SecurityIdentifierMapping] = {}
        for r in rows:
            if r.mapping_key not in best or r.version > best[r.mapping_key].version:
                best[r.mapping_key] = r
        out = []
        for r in best.values():
            if r.validation_status == "rejected":
                continue
            if as_of is not None and not ((r.valid_from is None or r.valid_from <= as_of)
                                          and (r.valid_to is None or as_of <= r.valid_to)):
                continue
            out.append({"id_type": r.id_type, "value": r.value, "exchange": r.exchange or None,
                        "valid_from": r.valid_from, "valid_to": r.valid_to, "known_at": r.known_at,
                        "validation_status": r.validation_status, "version": r.version, "source": r.source})
        return sorted(out, key=lambda m: (m["id_type"], m["value"], m["valid_from"] or date.min))


__all__ = ["MANIFEST_SCHEMA", "PinnedAction", "PinnedData", "SnapshotIntegrityError", "SnapshotManifest", "SnapshotStore",
           "StoreMark", "UniverseDefinition"]
