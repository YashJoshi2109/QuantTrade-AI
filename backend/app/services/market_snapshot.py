"""One cached snapshot of the US heatmap universe for movers / sectors / heatmap / breadth.

Before this, each endpoint read quotes its own way:

* /market/movers   -> quote_snapshots rows of ANY age (DB, on the event loop)
* /market/sectors  -> quote_snapshots rows younger than 12h (DB, on the event loop)
* /market/heatmap  -> live provider fetch per sector, 21 sequential bulk passes

so the home cards (sectors + movers) said 470 up / 223 down from day-old rows
while the heatmap said 261 / 419 from live rows, and the heatmap's live pass
held a pooled DB connection for the whole provider fan-out.

Now every endpoint reads ``MarketSnapshotService.get()``:

* the snapshot is built from quote_snapshots in ONE query, in a worker thread,
  with a short-lived session (never the request's session);
* it is memoised for ``rebuild_every`` seconds, so all endpoints answer from
  the same rows and breadth is computed once (market_breadth.breadth_counts);
* quotes older than their TTL are refreshed by ONE background task (single
  flight, bounded concurrency, hard deadline, written back in batches) - no
  request ever waits on a quote provider unless the cache is completely cold.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from app.services import quote_freshness as qf
from app.services.market_breadth import (
    breadth_counts,
    classify_change,
    is_implausible_move,
    is_usable_quote,
    robust_sector_change,
)

logger = logging.getLogger(__name__)
_logged_implausible: set = set()

# Below this share of the universe holding a usable quote the snapshot is "partial":
# the API says so and the UI shows "updating" instead of presenting a complete ranking.
PARTIAL_COVERAGE_THRESHOLD = 0.9

# Today's session ranks only once this share of the universe has a usable quote from it. Until
# then the previous session's snapshot is served (and labelled) instead of an almost empty list.
TODAY_MIN_COVERAGE = 0.5
# A symbol whose last print is older than this AND that repeatedly returned nothing newer (recorded
# attempts, see app.services.quote_freshness.is_dead) stays out of the coverage denominator so a
# delisted/renamed/halted ticker cannot hold the snapshot in "updating" forever. It is still retried
# every DEAD_RETRY_S and returns the moment a fresh print arrives.
DEAD_SYMBOL_DAYS = qf.DEAD_SYMBOL_DAYS
DEAD_RETRY_S = qf.DEAD_RETRY_S
# Per-symbol fallback (up to 9 provider calls a symbol): at most this many chains at once in the
# whole process, and during a batch-provider outage only this many (stalest first) per pass.
FALLBACK_CONCURRENCY = 8
FALLBACK_STALEST_LIMIT = 40
# A symbol with no stored quote that was tried this many times and never answered is "unknown": it
# does not count as a live symbol when judging an empty batch, and is retried only every DEAD_RETRY_S.
UNKNOWN_AFTER_ATTEMPTS = 2
# After a pass that mostly failed, wait before the next one: 60 s, 2, 4, 8 min, capped at 15 min.
# While more stale-by-print symbols wait than one pass's fallback budget covers (the one-time recovery
# after a deploy), passes may follow each other this closely instead of waiting a full session TTL.
RECOVERY_MIN_GAP_S = 60.0
# ... but only while the number of stale-by-attribution symbols keeps FALLING from pass to pass, and
# for at most this many consecutive passes per session.
RECOVERY_MAX_PASSES = 10
# A symbol whose whole chain returned nothing newer is not chained again for this long.
CHAIN_RETRY_REGULAR_S = 20 * 60
CHAIN_RETRY_CLOSED_S = 2 * 3600
# Hard cap on chain starts per rolling hour (each chain is at most 9 provider calls).
# Worst case per hour, with all of the below binding:
#   regular hours: min(FALLBACK_HOURLY_LIMIT, universe x 3 [one chain per symbol per 20 min],
#                      FALLBACK_STALEST_LIMIT x 60 [one pass a minute]) = min(800, 2181, 2400) = 800 chains
#                  = 7,200 provider calls at most (9 per chain), typically 1-2 calls a chain (Yahoo first)
#   market closed:  min(800, universe x 0.5 [one per 2 h], 40 x 6 [a pass every 10 min]) = 240 chains = 2,160 calls
FALLBACK_HOURLY_LIMIT = 800
BACKOFF_FIRST_S = 60.0
BACKOFF_CAP_S = 900.0
MOSTLY_FAILED_RATIO = 0.2   # a pass that persisted fewer than this share of what it tried failed

# Last complete snapshot, kept in Redis so a restart serves it (with its real build time).
PERSIST_KEY = "qt:market:snapshot:v1"
PERSIST_TTL_S = 3 * 24 * 3600
PERSIST_MAX_ROWS = 1500        # bounded size: ~150 bytes a row
PERSIST_EVERY_S = 60.0


def latest_session_date(now: Optional[datetime] = None):
    """ET date of the current or most recent trading session: today once the regular
    session has opened on a trading day, otherwise the last trading day before now."""
    return qf.latest_session_date(now)


def quote_session_date(quote: Mapping[str, Any], fetched: Optional[datetime] = None):
    """ET trading date a quote belongs to: its last-trade time, else when we fetched it.
    None when neither is known (then the quote is not judged by session)."""
    from app.services import market_calendar as mc
    from app.services.market_breadth import _parse_time

    ts = _parse_time(quote.get("market_time")) or _aware(fetched)
    return mc._to_et(ts).date() if ts else None

UniverseRow = Tuple[str, str, str]  # (symbol, name, sector)


@dataclass(frozen=True)
class SnapshotRow:
    symbol: str
    name: str
    sector: str
    price: float
    change: float
    change_percent: float
    volume: int
    market_cap: Optional[float]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "sector": self.sector,
            "price": self.price,
            "change": self.change,
            "change_percent": self.change_percent,
            "volume": self.volume,
            "market_cap": self.market_cap,
        }


@dataclass(frozen=True)
class MarketSnapshot:
    rows: Tuple[SnapshotRow, ...]
    built_at: datetime
    breadth: Dict[str, int]
    universe_size: int
    oldest_quote_at: Optional[datetime] = None
    newest_quote_at: Optional[datetime] = None
    refreshing: bool = False
    sectors: Dict[str, Tuple[SnapshotRow, ...]] = field(default_factory=dict)
    stale_session: int = 0      # quotes dropped because they belong to an older session
    restored: bool = False      # loaded from the persisted copy, not rebuilt from the cache yet
    session_date: Optional[date] = None   # the trading session this ranking describes
    previous_session: bool = False        # True while today's session is not yet covered well enough
    dead_symbols: int = 0                 # no print for DEAD_SYMBOL_DAYS: excluded from the denominator

    @property
    def usable(self) -> int:
        return len(self.rows)

    @property
    def coverage(self) -> float:
        live = self.universe_size - self.dead_symbols
        return round(self.usable / live, 4) if live > 0 else 0.0

    @property
    def partial(self) -> bool:
        return self.coverage < PARTIAL_COVERAGE_THRESHOLD

    def sector_changes(self) -> List[Tuple[str, float, Tuple[SnapshotRow, ...]]]:
        """(sector, median change %, rows) in universe order; empty sectors skipped."""
        return [
            (name, round(robust_sector_change(r.change_percent for r in rows), 2), rows)
            for name, rows in self.sectors.items()
            if rows
        ]

    def gainers(self, limit: int) -> List[SnapshotRow]:
        """Rows breadth counts as "up" (> +FLAT_THRESHOLD_PCT), biggest first."""
        up = sorted((r for r in self.rows if classify_change(r.change_percent) == "up"),
                    key=lambda r: r.change_percent, reverse=True)
        return up[:limit]

    def losers(self, limit: int) -> List[SnapshotRow]:
        """Rows breadth counts as "down" (< -FLAT_THRESHOLD_PCT), biggest drop first."""
        down = sorted((r for r in self.rows if classify_change(r.change_percent) == "down"),
                      key=lambda r: r.change_percent)
        return down[:limit]

    def meta(self) -> Dict[str, Any]:
        return {
            "as_of": self.built_at.isoformat(),
            "oldest_quote_at": self.oldest_quote_at.isoformat() if self.oldest_quote_at else None,
            "newest_quote_at": self.newest_quote_at.isoformat() if self.newest_quote_at else None,
            "universe_size": self.universe_size,
            "refreshing": self.refreshing,
            "usable_quotes": self.usable,
            "coverage": self.coverage,
            "partial": self.partial,
            "coverage_threshold": PARTIAL_COVERAGE_THRESHOLD,
            "stale_session_quotes": self.stale_session,
            "restored": self.restored,
            "session_date": self.session_date.isoformat() if self.session_date else None,
            "previous_session": self.previous_session,
            "excluded_symbols": self.dead_symbols,
        }


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _build(universe, quotes, fetched_at, now, refreshing, floor, exact) -> MarketSnapshot:
    """Rows whose session is >= ``floor`` (or == ``exact`` when given)."""
    rows: List[SnapshotRow] = []
    sectors: Dict[str, List[SnapshotRow]] = {}
    seen = set()
    stamps: List[datetime] = []
    stale_session = 0
    dead = 0
    from app.services.market_breadth import _parse_time
    for symbol, name, sector in universe:
        if symbol in seen:
            continue
        seen.add(symbol)
        q = quotes.get(symbol)
        if q and qf.is_dead(q, fetched_at.get(symbol), now):
            dead += 1       # old print AND repeated real attempts found nothing newer
            continue
        if not is_usable_quote(q, now=now):
            if q and is_implausible_move(q.get("change_percent")) and symbol not in _logged_implausible:
                _logged_implausible.add(symbol)  # bad previous_close (delisted/renamed ticker)
                logger.warning("Dropping implausible quote %s: change_percent=%s price=%s",
                               symbol, q.get("change_percent"), q.get("price"))
            continue
        qs = quote_session_date(q, fetched_at.get(symbol))
        if qs is not None and (qs < floor or (exact is not None and qs != exact)):
            stale_session += 1   # another session's print: never ranked against this one's
            continue
        try:
            row = SnapshotRow(
                symbol=symbol,
                name=name,
                sector=sector,
                price=round(float(q.get("price") or 0), 2),
                change=round(float(q.get("change") or 0), 2),
                change_percent=round(float(q.get("change_percent") or 0), 2),
                volume=int(float(q.get("volume") or 0)),
                market_cap=q.get("market_cap"),
            )
        except (TypeError, ValueError):
            continue
        rows.append(row)
        sectors.setdefault(sector, []).append(row)
        ts = _aware(fetched_at.get(symbol))
        if ts:
            stamps.append(ts)
    return MarketSnapshot(
        rows=tuple(rows),
        built_at=now,
        breadth=breadth_counts(r.change_percent for r in rows),
        universe_size=len(seen),
        oldest_quote_at=min(stamps) if stamps else None,
        newest_quote_at=max(stamps) if stamps else None,
        refreshing=refreshing,
        sectors={k: tuple(v) for k, v in sectors.items()},
        stale_session=stale_session,
        dead_symbols=dead,
    )


def build_snapshot(
    universe: Sequence[UniverseRow],
    quotes: Mapping[str, Mapping[str, Any]],
    fetched_at: Optional[Mapping[str, datetime]] = None,
    now: Optional[datetime] = None,
    refreshing: bool = False,
) -> MarketSnapshot:
    """Pure: turn cached quote payloads into one consistent snapshot of ONE trading session.

    Today's (current or most recent) session is used once it is covered well enough
    (TODAY_MIN_COVERAGE of the live universe). Until then, e.g. just after the 09:30 ET open when
    the cache still holds yesterday's prints, the previous session is described instead and the
    snapshot says so (``previous_session``), rather than ranking a handful of fresh quotes."""
    from app.services import market_calendar as mc

    now = now or datetime.now(timezone.utc)
    fetched_at = fetched_at or {}
    today = latest_session_date(now)
    cur = _build(universe, quotes, fetched_at, now, refreshing, today, None)
    cur = replace(cur, session_date=today)
    if cur.coverage >= TODAY_MIN_COVERAGE:
        return cur
    prev_day = mc.previous_trading_day(today)
    prev = _build(universe, quotes, fetched_at, now, refreshing, prev_day, prev_day)
    if prev.usable > cur.usable:
        return replace(prev, session_date=prev_day, previous_session=True)
    return cur


def _default_session_factory():
    from app.db import database

    if database.SessionLocal is None:
        return None
    return database.SessionLocal()


def _load_cached_quotes(session_factory, symbols: Sequence[str]):
    """Sync (worker thread): one query for every universe row in quote_snapshots."""
    from app.models.quote_snapshot import QuoteSnapshot

    db = session_factory()
    if db is None:
        return {}, {}, set()
    try:
        rows = (
            db.query(
                QuoteSnapshot.symbol,
                QuoteSnapshot.payload,
                QuoteSnapshot.fetched_at,
                QuoteSnapshot.ttl_seconds,
            )
            .filter(QuoteSnapshot.symbol.in_(list(symbols)))
            .all()
        )
    finally:
        db.close()
    now = qf._now()
    payloads: Dict[str, Dict[str, Any]] = {}
    stamps: Dict[str, datetime] = {}
    expired = set()
    for symbol, payload, fetched, ttl in rows:
        if payload:
            payloads[symbol] = payload
        fetched = _aware(fetched)
        if fetched:
            stamps[symbol] = fetched
        if not fetched or (now - fetched).total_seconds() >= (ttl or 60):
            expired.add(symbol)
    expired.update(s for s in symbols if s not in payloads)
    return payloads, stamps, expired


def _persist_chunk(session_factory, quotes: Mapping[str, Dict[str, Any]], ttl: int,
                   tried: Optional[Sequence[str]] = None,
                   contradicted: Optional[Sequence[str]] = None) -> Tuple[int, int, set]:
    """Sync (worker thread): store what the providers answered, in one commit.

    Returns (stored, answered). A quote is stored (row fetched_at advances) only when it is current
    or its print is newer than the stored one (qf.accept_quote); an old print answered again leaves the
    row untouched. ``tried`` = symbols every provider was asked about this pass: those that did not
    produce a newer print get an attempt recorded in their payload (qf.with_failure), never a new
    fetched_at."""
    from app.models.quote_snapshot import QuoteSnapshot

    good = {s.upper(): q for s, q in quotes.items() if q and not q.get("unavailable") and float(q.get("price") or 0) > 0}
    tried_set = {s.upper() for s in (tried or ())}
    contra = {s.upper() for s in (contradicted or ())}
    if not good and not tried_set and not contra:
        return 0, 0, set()
    db = session_factory()
    if db is None:
        return 0, 0, set()
    try:
        existing = {
            s.symbol: s
            for s in db.query(QuoteSnapshot).filter(QuoteSnapshot.symbol.in_(list(set(good) | tried_set | contra))).all()
        }
        now = qf._now()
        stored = 0
        stored_syms: set = set()
        for symbol, q in good.items():
            snap = existing.get(symbol)
            if snap is None:
                db.add(QuoteSnapshot(symbol=symbol, payload=qf.clean_for_store(q, now), fetched_at=now,
                                     ttl_seconds=ttl, data_source=q.get("data_source")))
                stored += 1
                stored_syms.add(symbol)
            elif qf.apply_to_row(snap, q, ttl, now, record_failure=symbol in tried_set,
                                 contradicted=symbol in contra):
                stored += 1
                stored_syms.add(symbol)
        for symbol in tried_set - set(good):
            qf.record_attempts(existing.get(symbol), now, contradicted=symbol in contra)
        for symbol in contra - tried_set - stored_syms:
            qf.mark_contradicted(existing.get(symbol), now)       # noted, not counted as an attempt
        db.commit()
        return stored, len(good), stored_syms
    except Exception as e:
        db.rollback()
        logger.warning("market_snapshot: persisting %d quotes failed: %s", len(good), e)
        return 0, 0, set()
    finally:
        db.close()


def _persist_quotes(session_factory, quotes: Mapping[str, Dict[str, Any]], ttl: int,
                    tried: Optional[Sequence[str]] = None) -> int:
    """Quotes stored by _persist_chunk (kept for callers that only need the count)."""
    return _persist_chunk(session_factory, quotes, ttl, tried)[0]


def _has_baseline(q: Optional[Mapping[str, Any]]) -> bool:
    try:
        return bool(q) and float(q.get("price") or 0) > 0 and float(q.get("previous_close") or 0) > 0
    except (TypeError, ValueError):
        return False


_fallback_sems: Dict[Any, asyncio.Semaphore] = {}


def _fallback_slots() -> asyncio.Semaphore:
    """Process-wide cap on per-symbol fallback chains (one per running loop), whatever the
    chunk concurrency is."""
    loop = asyncio.get_running_loop()
    for lp in [lp for lp in _fallback_sems if lp.is_closed()]:
        _fallback_sems.pop(lp, None)
    sem = _fallback_sems.get(loop)
    if sem is None:
        sem = _fallback_sems[loop] = asyncio.Semaphore(FALLBACK_CONCURRENCY)
    return sem


@dataclass
class _PassState:
    """What one refresh pass has learned about the batch provider."""
    batch_failed: bool = False
    fallback_used: int = 0       # per-symbol chains started this pass (batch gaps and stale prints)
    tried: set = field(default_factory=set)   # symbols the whole provider chain was asked about
    contradicted: set = field(default_factory=set)   # batch answers that disagreed with what we hold
    counts: Dict[str, int] = field(default_factory=lambda: {
        "batch_answered": 0, "verified": 0, "unverifiable": 0, "contradicted": 0, "chained": 0})


def _default_ttl() -> int:
    from app.services.quote_cache import QuoteCacheService

    return QuoteCacheService(None)._get_current_ttl()


class MarketSnapshotService:
    def __init__(
        self,
        universe: Sequence[UniverseRow],
        *,
        session_factory: Callable[[], Any] = _default_session_factory,
        fetch_quotes: Optional[Callable[[List[str]], Any]] = None,
        ttl_fn: Callable[[], int] = _default_ttl,
        rebuild_every: float = 15.0,
        refresh_chunk: int = 100,
        chunk_timeout: float = 45.0,
        refresh_deadline: Optional[float] = None,
        refresh_concurrency: int = 2,
        store: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.universe = list(universe)
        self.symbols = list(dict.fromkeys(r[0] for r in self.universe))
        self._session_factory = session_factory
        self._fetch_quotes = fetch_quotes or self._fetch_default
        self._ttl_fn = ttl_fn
        self.rebuild_every = rebuild_every
        self.refresh_chunk = refresh_chunk
        self.chunk_timeout = chunk_timeout
        # A full pass over ~700 symbols is a handful of Public.com batch calls; the
        # deadline only guards against a provider that hangs. Skipped symbols are
        # taken first by the next pass (stalest first), never dropped.
        self.refresh_deadline = (float(os.getenv("MARKET_SNAPSHOT_REFRESH_DEADLINE_S", "240"))
                                 if refresh_deadline is None else refresh_deadline)
        self.refresh_concurrency = max(1, refresh_concurrency)
        self._store = store
        self._clock = clock
        self._stamps: Dict[str, datetime] = {}
        self._last_pass_partial = False
        self._persisted_mono = -1e9
        self._snapshot: Optional[MarketSnapshot] = None
        self._built_mono = 0.0
        self._expired: set = set()
        self._rebuild_task: Optional[asyncio.Task] = None
        self._refresh_task: Optional[asyncio.Task] = None
        self._persist_task: Optional[asyncio.Task] = None
        self._last_refresh_mono: float = -1e9
        self._pass = _PassState()
        self._fail_streak = 0
        self._backoff_until = -1e9
        self._custom_fetch = fetch_quotes is not None
        self._prints: Dict[str, datetime] = {}       # symbol -> print time of the stored quote
        self._attempts: Dict[str, datetime] = {}     # symbol -> last recorded attempt (from the payload)
        self._tried_at: Dict[str, datetime] = {}     # symbol -> last time this process tried the whole chain
        self._dead: set = set()
        self._have_payload: set = set()
        self._nothing_count: Dict[str, int] = {}     # symbol without any quote -> attempts that found nothing
        self._recovering = False
        self._chain_failed_at: Dict[str, datetime] = {}
        self._chain_starts: List[datetime] = []
        self._stale_now = 0
        self._prev_stale: Optional[int] = None
        self._recovery_passes = 0
        self._recovery_session = None

    # ── provider fetch (default) ───────────────────────────────────────────
    @staticmethod
    def _regular_hours(at: datetime) -> bool:
        from app.services import market_calendar as mc
        return mc.session_at(at) == mc.REGULAR

    def _not_live(self, symbol: str) -> bool:
        """Dead (old print, repeated failed attempts) or unknown (never quoted despite attempts)."""
        return symbol in self._dead or (symbol not in self._have_payload
                                        and self._nothing_count.get(symbol, 0) >= UNKNOWN_AFTER_ATTEMPTS)

    async def _fetch_default(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """Quotes for one chunk: ONE Public.com batch call, per-symbol chain only for the gaps.

        A gap is a symbol the batch did not answer OR answered with a print older than the latest
        session (Public's ``last`` can be an old overnight-venue trade: the stored row would then
        look fresh while its price is days old). The per-symbol chain (QuoteCacheService._fetch_quote)
        costs up to 9 provider calls per ticker. It runs behind a process-wide semaphore
        (FALLBACK_CONCURRENCY) and at most FALLBACK_STALEST_LIMIT symbols per pass get one (the chunk is
        ordered stalest print first, symbols tried least recently first); the rest keep the batch
        answer if it is newer than what is stored, else nothing. Answers are returned as they came;
        what may be stored is decided by _persist_chunk."""
        from app.services.quote_cache import QuoteCacheService

        out: Dict[str, Dict[str, Any]] = {}
        stale_batch: Dict[str, Dict[str, Any]] = {}
        now = qf._now()
        if not self._pass.batch_failed:
            try:
                from app.services.canonical_quote import canonicalize
                from app.services.public_client import public_client

                # Rows written here are read by every quote surface: store them in the
                # canonical contract (regular-session headline, extended separate).
                bulk = await public_client.get_quotes(symbols) or {}
                if not bulk and any(not self._not_live(s) for s in symbols):
                    # no answer at all for a chunk with live symbols: treat as an outage. A chunk of
                    # only dead/unknown symbols answering nothing says nothing about the provider.
                    self._pass.batch_failed = True
                canon = {s.upper(): canonicalize(q) for s, q in bulk.items()}
                # The regular session is attributed from fetch time; check it against what we hold
                # (stored verified closes, daily bars) before trusting it. Database only.
                refs, pairs = (await asyncio.to_thread(qf.load_evidence, self._session_factory, list(canon))) if canon else ({}, {})
                self._pass.counts["batch_answered"] += len(canon)
                for s, q in canon.items():
                    if not q or q.get("needs_regular") or not _has_baseline(q):
                        continue
                    verdict = qf.verify_quote(q, refs.get(s), pairs.get(s))
                    self._pass.counts[verdict] += 1
                    if verdict == qf.CONTRADICTED:
                        self._pass.contradicted.add(s)      # not stored; the fallback chain gets the symbol
                        continue
                    if verdict == qf.VERIFIED and q.get("session_source") != "verified_reference":
                        q = qf.mark_verified(q)
                    (stale_batch if qf.is_stale_print(q, None, now) else out)[s] = q
            except Exception as e:
                self._pass.batch_failed = True
                logger.warning("market_snapshot: Public.com batch failed (%s: %s); per-symbol fallback is "
                               "limited to %d symbols this pass", type(e).__name__, e, FALLBACK_STALEST_LIMIT)

        missing = [s for s in symbols if s.upper() not in out]
        missing.sort(key=self._not_live)     # stable: live symbols keep their stalest-first order, never-quoting ones last
        wall = qf._now()
        cooldown = CHAIN_RETRY_REGULAR_S if self._regular_hours(wall) else CHAIN_RETRY_CLOSED_S
        # a symbol whose full chain returned nothing newer a short while ago is not chained again
        eligible = [s for s in missing
                    if (wall - self._chain_failed_at.get(s.upper(), datetime.min.replace(tzinfo=timezone.utc))
                        ).total_seconds() >= cooldown]
        self._chain_starts[:] = [t for t in self._chain_starts if (wall - t).total_seconds() < 3600]
        allowed = max(0, min(FALLBACK_STALEST_LIMIT - self._pass.fallback_used,
                             FALLBACK_HOURLY_LIMIT - len(self._chain_starts)))
        chain = eligible[:allowed]
        chain_set = set(chain)
        skipped = [s for s in missing if s not in chain_set]
        self._chain_starts.extend([wall] * len(chain))
        self._pass.counts["chained"] += len(chain)
        self._pass.fallback_used += len(chain)
        for s in skipped:        # no chain this pass: Public's old print is still an answer, but no attempt is recorded
            if s.upper() in stale_batch:
                out[s.upper()] = stale_batch[s.upper()]
        if chain:
            svc = QuoteCacheService(None)
            svc.MAX_CONCURRENT_FETCHES = FALLBACK_CONCURRENCY
            inner = svc._fetch_quote

            async def bounded(symbol):
                async with _fallback_slots():
                    return await inner(symbol)
            svc._fetch_quote = bounded
            got = await svc._fetch_quotes_parallel(chain)
            self._pass.tried.update(s.upper() for s in chain)
            for s in chain:
                s = s.upper()
                cands = [q for q in (got.get(s), stale_batch.get(s)) if q and not q.get("unavailable")]
                if cands:   # the newest print wins; both old = the quote is returned stale, never as current
                    out[s] = max(cands, key=lambda q: qf.print_time(q) or datetime.min.replace(tzinfo=timezone.utc))
        return out

    # ── internals ──────────────────────────────────────────────────────────
    def _alive(self, task: Optional[asyncio.Task]) -> bool:
        return task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop()

    async def _rebuild(self) -> MarketSnapshot:
        payloads, stamps, expired = await asyncio.to_thread(
            _load_cached_quotes, self._session_factory, self.symbols
        )
        now = qf._now()
        expired = set(expired)
        prints, attempts, dead = {}, {}, set()
        for sym in self.symbols:
            p = payloads.get(sym)
            if not p:
                continue
            pt = qf.print_time(p, stamps.get(sym))
            if pt is not None:
                prints[sym] = pt
            la = qf.last_attempt_at(p)
            if la is not None:
                attempts[sym] = la
            if qf.is_stale_print(p, stamps.get(sym), now):
                expired.add(sym)        # an old print is refetched whatever fetched_at says
            if qf.is_dead(p, stamps.get(sym), now):
                dead.add(sym)
                if not qf.dead_retry_due(p, now):
                    expired.discard(sym)    # low-frequency retry, not every pass
        self._prints, self._attempts, self._dead = prints, attempts, dead
        self._stale_now = sum(1 for sym in self.symbols if sym in payloads and sym not in dead
                              and qf.is_stale_print(payloads[sym], stamps.get(sym), now))
        self._have_payload = set(payloads)
        snap = build_snapshot(
            self.universe, payloads, stamps, refreshing=self._alive(self._refresh_task)
        )
        old = self._snapshot
        if (snap.previous_session and old is not None and old.session_date == snap.session_date
                and old.usable > snap.usable):
            # Today's quotes are overwriting yesterday's rows in the cache while today is not yet
            # covered: keep showing the previous session as it was, not a shrinking remainder of it.
            snap = replace(old, built_at=snap.built_at, refreshing=snap.refreshing, restored=False)
        self._snapshot = snap
        self._expired = expired
        self._stamps = stamps
        self._built_mono = self._clock()
        self._schedule_persist(snap, payloads, stamps)
        return snap

    # ── last complete snapshot, kept in Redis ──────────────────────────────
    def _get_store(self):
        """Injected store, else the Redis cache service when Redis is configured. The
        in-memory fallback would not survive a restart, so it is not used."""
        if self._store is not None:
            return self._store
        from app.services.redis_cache_service import cache_service
        return cache_service if cache_service.available else None

    def _schedule_persist(self, snap: MarketSnapshot, payloads, stamps) -> None:
        """Persist off the request path: a slow Redis delays nothing."""
        if self._get_store() is None or snap.partial or snap.restored or snap.previous_session:
            return
        if self._clock() - self._persisted_mono < PERSIST_EVERY_S or self._alive(self._persist_task):
            return
        self._persist_task = asyncio.get_running_loop().create_task(self._persist(snap, payloads, stamps))
        self._persist_task.add_done_callback(lambda t: t.cancelled() or t.exception())

    async def _persist(self, snap: MarketSnapshot, payloads: Mapping[str, Mapping[str, Any]],
                       stamps: Mapping[str, datetime]) -> None:
        """Keep the newest COMPLETE snapshot (never a partial one over a good one)."""
        store = self._get_store()
        if store is None or snap.partial or snap.restored:
            return
        if self._clock() - self._persisted_mono < PERSIST_EVERY_S:
            return
        keep = ("price", "change", "change_percent", "volume", "market_cap", "market_time", "previous_close")
        rows = []
        for r in snap.rows[:PERSIST_MAX_ROWS]:
            q = payloads.get(r.symbol) or {}
            ts = stamps.get(r.symbol)
            rows.append([r.symbol, {k: q.get(k) for k in keep if q.get(k) is not None},
                         ts.isoformat() if ts else None])
        doc = {"v": 1, "built_at": snap.built_at.isoformat(), "universe_size": snap.universe_size, "rows": rows}
        try:
            strict = getattr(store, "set_strict", None)
            ok = await strict(PERSIST_KEY, doc, PERSIST_TTL_S) if strict else (
                await store.set(PERSIST_KEY, doc, PERSIST_TTL_S) is None)
            if ok:      # only a write that happened counts
                self._persisted_mono = self._clock()
            else:
                logger.debug("market_snapshot: snapshot was not persisted (Redis write failed)")
        except Exception as e:  # noqa: BLE001
            logger.debug("market_snapshot: persisting snapshot failed: %s", e)

    async def _restore(self) -> Optional[MarketSnapshot]:
        """The persisted snapshot, re-checked against today's session, marked with its real build time."""
        store = self._get_store()
        if store is None:
            return None
        try:
            doc = await store.get(PERSIST_KEY)
            if not doc or doc.get("v") != 1:
                return None
            built_at = _aware(datetime.fromisoformat(doc["built_at"]))
            payloads: Dict[str, Dict[str, Any]] = {}
            stamps: Dict[str, datetime] = {}
            for sym, q, fetched in doc.get("rows", [])[:PERSIST_MAX_ROWS]:
                payloads[sym] = {**q, "symbol": sym}
                if fetched:
                    stamps[sym] = _aware(datetime.fromisoformat(fetched))
            snap = build_snapshot(self.universe, payloads, stamps)
            return replace(snap, built_at=built_at, restored=True)
        except Exception as e:  # noqa: BLE001
            logger.warning("market_snapshot: could not restore persisted snapshot: %s", e)
            return None

    def _schedule_rebuild(self) -> asyncio.Task:
        if not self._alive(self._rebuild_task):
            self._rebuild_task = asyncio.get_running_loop().create_task(self._rebuild())
            self._rebuild_task.add_done_callback(lambda t: t.cancelled() or t.exception())
        return self._rebuild_task

    def _maybe_schedule_refresh(self, force: bool = False) -> Optional[asyncio.Task]:
        """Start a refresh pass if allowed. ``force`` (public ?force_refresh=true) asks for ALL
        symbols but is held to the same minimum gap and failure backoff as any other pass."""
        if self._alive(self._refresh_task):
            return self._refresh_task
        if not self._expired and not force:
            return None
        now = self._clock()
        if now < self._backoff_until:
            return None
        min_gap = 15 if self._last_pass_partial else max(15, int(self._ttl_fn() or 60))
        if self._recovering:
            min_gap = min(min_gap, RECOVERY_MIN_GAP_S)
        if now - self._last_refresh_mono < min_gap:
            return None
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        symbols = self.symbols if force else [s for s in self.symbols if s in self._expired]
        if not force:
            wall = qf._now()
            symbols = [s for s in symbols if not self._not_live(s)
                       or (wall - self._tried_at.get(s, epoch)).total_seconds() >= DEAD_RETRY_S]
        # Least recently tried first (a symbol that just failed goes to the back, so symbols that never
        # quote cannot hold the front of the fallback window), then the OLDEST PRINT first. Not fetched_at:
        # that says when a row was written, which is how an old price looked fresh.
        symbols = sorted(symbols, key=lambda s: (self._tried_at.get(s) or self._attempts.get(s) or epoch,
                                                 self._prints.get(s) or epoch, self._stamps.get(s) or epoch))
        self._last_refresh_mono = now
        self._refresh_task = asyncio.get_running_loop().create_task(self._refresh(symbols))
        self._refresh_task.add_done_callback(lambda t: t.cancelled() or t.exception())
        return self._refresh_task

    async def _refresh(self, symbols: List[str]) -> int:
        """Background: fetch stale quotes in chunks (a few at a time), persisting each chunk and
        rebuilding the snapshot after it, so progress is visible while the pass runs."""
        started = self._clock()
        written = 0
        attempted = 0
        ttl = int(self._ttl_fn() or 60)
        sem = asyncio.Semaphore(self.refresh_concurrency)
        rebuild_lock = asyncio.Lock()
        self._pass = _PassState()
        stale_at_start = self._stale_now

        async def one(i: int) -> None:
            nonlocal written, attempted
            async with sem:
                if self._clock() - started > self.refresh_deadline:
                    return
                chunk = symbols[i:i + self.refresh_chunk]
                attempted += len(chunk)
                try:
                    quotes = await asyncio.wait_for(self._fetch_quotes(chunk), timeout=self.chunk_timeout)
                except asyncio.TimeoutError:
                    logger.warning("market_snapshot: quote chunk %d timed out", i // self.refresh_chunk)
                    return
                except Exception as e:
                    logger.warning("market_snapshot: quote chunk failed: %s: %s", type(e).__name__, e)
                    return
                tried = set(chunk) if self._custom_fetch else (self._pass.tried & set(chunk))
                stored, answered, stored_syms = await asyncio.to_thread(
                    _persist_chunk, self._session_factory, quotes or {}, ttl, sorted(tried),
                    sorted(self._pass.contradicted & set(chunk)))
                written += answered        # a provider answered (even with an old print): not a provider failure
                stamp = qf._now()
                got = {k.upper() for k, v in (quotes or {}).items() if v and not v.get("unavailable")}
                for s in tried:
                    self._tried_at[s] = stamp
                    if s.upper() not in stored_syms:
                        self._chain_failed_at[s.upper()] = stamp     # the whole chain found nothing newer
                    else:
                        self._chain_failed_at.pop(s.upper(), None)
                    if s.upper() in got:
                        self._nothing_count.pop(s, None)
                    elif s not in self._have_payload:
                        self._nothing_count[s] = self._nothing_count.get(s, 0) + 1
            async with rebuild_lock:
                try:
                    await self._rebuild()
                except Exception as e:  # noqa: BLE001
                    logger.warning("market_snapshot: rebuild after a chunk failed: %s", e)

        try:
            await asyncio.gather(*(one(i) for i in range(0, len(symbols), self.refresh_chunk)))
            self._last_pass_partial = attempted < len(symbols)
            if self._last_pass_partial:
                logger.warning("market_snapshot: refresh deadline hit after %d/%d symbols; the rest go first next pass",
                               attempted, len(symbols))
            self._note_pass_result(attempted, written)
        finally:
            self._refresh_task = None if self._refresh_task is asyncio.current_task() else self._refresh_task
            try:
                await self._rebuild()
            except Exception as e:
                logger.warning("market_snapshot: rebuild after refresh failed: %s", e)
            self._decide_recovery(stale_at_start)
        logger.info("market_snapshot: refreshed %d/%d quotes in %.1fs", written, len(symbols), self._clock() - started)
        return written

    def _decide_recovery(self, stale_at_start: int) -> None:
        """Short gaps between passes only while stale-by-attribution symbols are still falling pass
        over pass and at most RECOVERY_MAX_PASSES in a row per session; one log line per pass."""
        session = latest_session_date()
        if session != self._recovery_session:
            self._recovery_session, self._recovery_passes, self._prev_stale = session, 0, None
        falling = self._prev_stale is None or self._stale_now < self._prev_stale
        want = self._pass.fallback_used >= FALLBACK_STALEST_LIMIT and self._stale_now > 0
        self._recovering = bool(want and falling and self._recovery_passes < RECOVERY_MAX_PASSES)
        if self._recovering:
            self._recovery_passes += 1      # per session: once the cap is used up, recovery pacing is over for the day
        self._prev_stale = self._stale_now
        c = self._pass.counts
        logger.info("market_snapshot: pass stale=%d answered_by_batch=%d verified=%d unverifiable=%d contradicted=%d "
                    "chained=%d still_stale=%d recovering=%s", stale_at_start, c["batch_answered"], c["verified"],
                    c["unverifiable"], c["contradicted"], c["chained"], self._stale_now, self._recovering)

    def _note_pass_result(self, attempted: int, written: int) -> None:
        """Exponential backoff after a pass that mostly failed: 60 s, 2, 4, 8 min, capped at 15."""
        if attempted and written < attempted * MOSTLY_FAILED_RATIO:
            self._fail_streak += 1
            wait = min(BACKOFF_CAP_S, BACKOFF_FIRST_S * 2 ** (self._fail_streak - 1))
            self._backoff_until = self._clock() + wait
            logger.warning("market_snapshot: pass mostly failed (%d/%d quotes); next pass in %.0fs",
                           written, attempted, wait)
        elif attempted:
            self._fail_streak = 0
            self._backoff_until = -1e9

    # ── public ─────────────────────────────────────────────────────────────
    async def get(self, *, force_refresh: bool = False, wait_cold: float = 15.0) -> MarketSnapshot:
        """Current snapshot. A request never waits on a provider refresh while any snapshot
        (restored, previous session or partial) exists; a refresh may be requested, not awaited."""
        snap = self._snapshot
        if snap is None:
            restored = await self._restore()
            if self._snapshot is None and restored is not None and restored.usable >= 12:
                # Serve the last complete snapshot (with its real time) right away; the
                # rebuild from the quote cache replaces it in the background.
                self._snapshot = restored
                self._built_mono = -1e9
            snap = self._snapshot      # re-read: a concurrent request may have rebuilt meanwhile
        if snap is None or self._clock() - self._built_mono >= self.rebuild_every:
            task = self._schedule_rebuild()
            if snap is None:
                snap = await asyncio.wait_for(asyncio.shield(task), timeout=wait_cold)
        refresh = self._maybe_schedule_refresh(force=force_refresh)
        if refresh is not None and snap.usable == 0:
            # nothing at all to show (empty cache, nothing restored): wait, bounded, for the first fill
            try:
                await asyncio.wait_for(asyncio.shield(refresh), timeout=wait_cold)
            except asyncio.TimeoutError:
                logger.warning("market_snapshot: first refresh still running after %.0fs", wait_cold)
            snap = self._snapshot or snap
        return snap

    def reset(self) -> None:
        self._snapshot = None
        self._expired = set()
        self._rebuild_task = None
        self._refresh_task = None
        self._last_refresh_mono = -1e9
        self._last_pass_partial = False
        self._persisted_mono = -1e9
        self._fail_streak = 0
        self._backoff_until = -1e9
