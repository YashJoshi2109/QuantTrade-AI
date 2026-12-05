"""Bounded ingest of Alpaca raw daily bars into the raw price store.

    symbols + date range -> AlpacaRawProvider -> FetchResult -> RawPriceStore.append_bars

This is not a backfill tool. A run is limited to ``max_symbols`` symbols and
``max_span_days`` calendar days, and it is only ever started by a person or a
script; nothing schedules it and the web app does not import it.

Rules it keeps:

* A bar is stored under a security ID, never under a ticker. The ID is given
  by the caller, or resolved from the ticker through the security registry.
  The ticker must resolve to the same single security on both ends of the
  range; otherwise nothing is fetched for it. No ID is ever created here.
* Only a DATA outcome writes rows. empty_200, rate_limited and error are
  reported as unresolved (retry later); not_found is reported as such. None of
  them is recorded as "does not exist".
* A security with a ticker rename that is not yet VERIFIED
  (``data.security_master.alias_reconcile``) is refused for any range that
  reaches the rename's effective date: state ``blocked_pending_rename`` with
  the reason, nothing fetched, nothing stored. Ranges ending before it are
  unaffected.
* The symbol is interpreted on the last day of the requested range (``asof``),
  not on the day of the run, unless the caller says otherwise.
* Each stored bar carries ``source = alpaca:<feed>:raw`` and the fetch time as
  ``recorded_at``, so feed, adjustment and retrieval time are part of the row.
* When the point-in-time tables exist (``scripts/create_pit_data_tables.py``),
  every outcome is recorded by the ingest itself through
  ``QualityStore.record_ingest_outcome``: a stored range becomes coverage
  intervals derived from the bars now in the store, anything else a blocking
  quality event over the requested range. Without those tables the ingest
  behaves exactly as before and records nothing of the kind.
* If the security already has a fingerprint for this source and the fetched
  range covers its window, the bars are checked against it first. A mismatch
  raises the review flag (in the fingerprint store) and nothing is appended.
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from app.models.security_master import SecurityReviewFlag
from data.providers.ohlcv.alpaca import AlpacaRawFetch, AlpacaRawProvider
from data.security_master.alias_reconcile import ingest_block_reason
from data.security_master.fingerprint import (FINGERPRINT_BARS, FLAG_FINGERPRINT_MISMATCH, FingerprintOutcome,
                                              FingerprintStore, canonical_line)
from data.security_master.identifiers import IdentifierType
from data.security_master.raw_prices import RawPriceStore, bars_from_frame
from data.security_master.registry import SecurityRegistry

log = logging.getLogger(__name__)

DEFAULT_MAX_SYMBOLS = 25
DEFAULT_MAX_SPAN_DAYS = 366 * 3


class IngestBoundError(ValueError):
    """The request is larger than a bounded ingest run allows."""


@dataclass(frozen=True)
class RawIngestTarget:
    symbol: str
    security_id: Optional[str] = None     # None: resolve the ticker through the registry
    asof: Optional[str] = None            # Alpaca symbol mapping: "-" or YYYY-MM-DD; None = last day of the range


@dataclass
class SymbolIngestOutcome:
    symbol: str
    security_id: Optional[str]
    state: str                            # stored | unresolved_security | blocked_pending_rename | fingerprint_mismatch | <FetchStatus>
    detail: str = ""
    source_id: str = ""
    feed: str = ""
    adjustment: str = ""
    asof: str = ""
    inserted: int = 0
    unchanged: int = 0
    restated: int = 0
    rows_skipped_null: int = 0
    first_bar: Optional[str] = None
    last_bar: Optional[str] = None
    fingerprint: str = ""
    from_cache: bool = False
    retryable: bool = False
    coverage_recorded: bool = False       # the outcome was written to the coverage / quality tables


@dataclass
class RawIngestReport:
    start_date: str
    end_date: str
    source_id: str
    outcomes: List[SymbolIngestOutcome] = field(default_factory=list)

    @property
    def counts(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for o in self.outcomes:
            out[o.state] = out.get(o.state, 0) + 1
        return out

    @property
    def unresolved_symbols(self) -> List[str]:
        """No information either way: fetch these again later."""
        return sorted(o.symbol for o in self.outcomes if o.retryable)

    def to_dict(self) -> dict:
        return {"start_date": self.start_date, "end_date": self.end_date, "source_id": self.source_id,
                "counts": self.counts, "unresolved_symbols": self.unresolved_symbols,
                "outcomes": [asdict(o) for o in self.outcomes]}


class AlpacaRawIngestion:
    def __init__(self, session: Session, provider: AlpacaRawProvider, *,
                 max_symbols: int = DEFAULT_MAX_SYMBOLS, max_span_days: int = DEFAULT_MAX_SPAN_DAYS) -> None:
        if getattr(provider, "price_basis", None) != "raw":
            raise ValueError("the raw ingest needs a provider whose price_basis is 'raw'")
        self.session = session
        self.provider = provider
        self.max_symbols = max_symbols
        self.max_span_days = max_span_days
        self.registry = SecurityRegistry(session)
        self.store = RawPriceStore(session)
        self.fingerprints = FingerprintStore(session)
        self._quality = None              # resolved on first use; False when the pit tables do not exist

    def _quality_store(self):
        """The coverage / quality store, or None when its tables were never created."""
        if self._quality is None:
            from app.models.pit_data import PIT_DATA_TABLES

            have = set(sa_inspect(self.session.connection()).get_table_names())
            if all(m.__tablename__ in have for m in PIT_DATA_TABLES):
                from data.security_master.quality import QualityStore

                self._quality = QualityStore(self.session)
            else:
                self._quality = False
        return self._quality or None

    def record_quality(self, outcome: SymbolIngestOutcome, start: date, end: date) -> None:
        """Record ``outcome`` in the coverage / quality tables, when they exist.
        ``run`` calls it for every outcome; a caller of ``store_fetch`` calls it
        itself (the bulk backfill does, once per unit)."""
        quality = self._quality_store()
        if quality is None or not outcome.security_id:
            return
        now = getattr(self.provider, "_now", lambda: datetime.now(timezone.utc))()
        observed_on = now.astimezone(ZoneInfo("America/New_York")).date()
        # The provider only returns completed sessions: today's is never requested.
        end = min(end, observed_on - timedelta(days=1))
        if end < start:
            return
        quality.record_ingest_outcome(outcome, start, end, observed_on=observed_on)
        outcome.coverage_recorded = True

    def run(self, targets: Sequence[RawIngestTarget], start_date: str, end_date: str) -> RawIngestReport:
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        if end < start:
            raise IngestBoundError(f"end {end_date} is before start {start_date}")
        if (end - start).days > self.max_span_days:
            raise IngestBoundError(
                f"range of {(end - start).days} days exceeds the bound of {self.max_span_days}")
        if len(targets) > self.max_symbols:
            raise IngestBoundError(f"{len(targets)} symbols exceed the bound of {self.max_symbols}")
        symbols = [t.symbol.strip().upper() for t in targets]
        if len(set(symbols)) != len(symbols):
            raise IngestBoundError("a symbol is listed twice")

        report = RawIngestReport(start_date, end_date, self.provider.source_id)
        for target in targets:
            outcome = self._one(target, start, end)
            self.record_quality(outcome, start, end)
            log.info("alpaca raw ingest %s: %s %s", outcome.symbol, outcome.state, outcome.detail)
            report.outcomes.append(outcome)
        return report

    # ------------------------------------------------------------------

    def _security_for(self, target: RawIngestTarget, start: date, end: date):
        """(security_id, reason). The ticker must mean one security over the whole range."""
        if target.security_id:
            if not self.registry.exists(target.security_id):
                return None, f"unknown security_id {target.security_id}"
            return target.security_id, ""
        first = self.registry.resolve(IdentifierType.TICKER, target.symbol, start)
        last = self.registry.resolve(IdentifierType.TICKER, target.symbol, end)
        if not (first.resolved and last.resolved):
            bad = first if not first.resolved else last
            return None, f"ticker not resolved ({bad.reason_code}): {bad.reason}"
        if first.security_id != last.security_id:
            return None, (f"ticker means {first.security_id} on {start} and {last.security_id} on {end}; "
                          "split the range at the change")
        return first.security_id, ""

    def _one(self, target: RawIngestTarget, start: date, end: date) -> SymbolIngestOutcome:
        sym = target.symbol.strip().upper()
        security_id, why = self._security_for(target, start, end)
        if security_id is None:
            return SymbolIngestOutcome(sym, None, "unresolved_security", why, source_id=self.provider.source_id)

        blocked = ingest_block_reason(self.session, security_id, start, end)
        if blocked:
            return SymbolIngestOutcome(sym, security_id, "blocked_pending_rename", blocked,
                                       source_id=self.provider.source_id)

        # Interpret the symbol on the last day of the range, the same day the registry
        # resolved it on. Alpaca's default is "today", when a delisted ticker may have
        # been reused by another company.
        asof = target.asof if target.asof is not None else end.isoformat()
        fetch: AlpacaRawFetch = self.provider.fetch_raw(sym, start.isoformat(), end.isoformat(), asof=asof)
        return self.store_fetch(sym, security_id, fetch)

    def store_fetch(self, sym: str, security_id: str, fetch: AlpacaRawFetch, *, bulk: bool = False,
                    insert_rows: int = 1000) -> SymbolIngestOutcome:
        """Turn one fetch into an outcome, storing its bars only when it is DATA
        and does not contradict the stored fingerprint. The caller has already
        resolved the security and checked the rename block, and records the
        outcome with ``record_quality``.

        ``bulk=True`` writes through ``RawPriceStore.append_bars_bulk`` (one
        SELECT per delivery instead of one per bar; same stored rows)."""
        res = fetch.result
        base = dict(source_id=fetch.source_id, feed=fetch.feed, adjustment=fetch.adjustment, asof=fetch.asof,
                    from_cache=fetch.from_cache)
        if not res.has_data:
            return SymbolIngestOutcome(sym, security_id, res.status.value, res.detail,
                                       retryable=res.retryable, **base)

        bars, skipped = bars_from_frame(res.bars)
        fp_note = self._fingerprint(security_id, fetch.source_id, bars)
        if fp_note.startswith("mismatch"):
            return SymbolIngestOutcome(sym, security_id, "fingerprint_mismatch", fp_note,
                                       rows_skipped_null=skipped, fingerprint=fp_note, **base)
        if bulk:
            appended = self.store.append_bars_bulk(security_id, fetch.source_id, bars, price_basis=res.price_basis,
                                                   recorded_at=res.fetched_at, insert_rows=insert_rows)
        else:
            appended = self.store.append_bars(security_id, fetch.source_id, bars, price_basis=res.price_basis,
                                              recorded_at=res.fetched_at)
        return SymbolIngestOutcome(
            sym, security_id, "stored", res.detail, inserted=appended.inserted, unchanged=appended.unchanged,
            restated=appended.restated, rows_skipped_null=skipped,
            first_bar=bars[0].bar_date.isoformat() if bars else None,
            last_bar=bars[-1].bar_date.isoformat() if bars else None, fingerprint=fp_note, **base)

    def _fingerprint(self, security_id: str, source_id: str, bars) -> str:
        """Check against, or register, the first-20-bar fingerprint. Returns a note
        starting with ``mismatch`` when the bars contradict the stored one."""
        stored = self.fingerprints.get(security_id, source_id)
        if stored is None:
            if len(bars) < FINGERPRINT_BARS:
                return f"not registered: {len(bars)} bars, needs {FINGERPRINT_BARS}"
            check = self.fingerprints.verify_or_register(security_id, source_id, bars)
            return "registered" if check.registered else f"{check.outcome.value}: {check.reason}"
        dates = {b.bar_date for b in bars}
        window = {date.fromisoformat(line.split("|", 1)[0]) for line in stored.lines}
        if not (window & dates):
            return "not checked: fetched range does not touch the fingerprint window"
        if not window <= dates:
            # check_series would call the bars outside the fetched range "absent";
            # compare only the fingerprint bars that were fetched.
            by_date = {b.bar_date: canonical_line(b) for b in bars}
            lines = {date.fromisoformat(line.split("|", 1)[0]): line for line in stored.lines}
            changed = sorted(d for d in window & dates if by_date[d] != lines[d])
            if changed:
                note = f"mismatch: {len(changed)} fingerprint bars differ (first {changed[0]})"
                self.session.add(SecurityReviewFlag(
                    security_id=security_id, kind=FLAG_FINGERPRINT_MISMATCH, source=source_id,
                    detail=f"{source_id} series no longer matches the stored fingerprint: {note}"))
                self.session.flush()
                return note
            return "match on the overlapping part of the fingerprint window"
        check = self.fingerprints.verify_or_register(security_id, source_id, bars)
        if check.outcome is FingerprintOutcome.MISMATCH:
            return f"mismatch: {check.reason}"
        return f"{check.outcome.value}: {check.reason}"
