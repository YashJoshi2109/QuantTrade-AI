"""Quote freshness by PRINT time, not by when the row was written.

Incident (prod, 2026-12-02): every quote_snapshots row had ``fetched_at`` under two
hours old, yet 612 of 727 payloads carried a price from a session days or weeks back
(``market_time`` 2026-11-20 for YUM). The writers stamped ``fetched_at = now`` on
whatever the provider answered, including a Public.com ``last`` that was an old
overnight-venue print. TTL checks, "stalest first" ordering and audits that read
``fetched_at`` then saw an up-to-date row and never refetched it.

Rules kept here, shared by every writer and reader:

* A quote is current when the trading session of its print (``market_time``) is the
  current or most recent session (``latest_session_date``). Otherwise it is stale
  by print, whatever ``fetched_at`` says.
* ``fetched_at`` advances only for a quote that is current, or that carries a print
  newer than the one stored. An answer that is not newer is NOT stored over the row;
  the attempt is recorded in the payload (``refresh_failures``) instead.
* A symbol is "dead" (left out of the coverage denominator) only on evidence: its
  print is older than DEAD_SYMBOL_DAYS AND several real provider attempts on
  several different days returned nothing newer. Dead symbols are still retried
  (once per DEAD_RETRY_S) and return as soon as a fresh print arrives.
"""
from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

# A symbol whose last print is older than this AND that has repeatedly returned nothing newer.
DEAD_SYMBOL_DAYS = 10
DEAD_MIN_ATTEMPTS = 3          # real provider attempts that returned nothing newer ...
DEAD_MIN_ATTEMPT_DAYS = 3      # ... on at least this many different ET dates
DEAD_RETRY_S = 24 * 3600       # a dead symbol is retried this often
FAILURE_KEY = "refresh_failures"
MAX_ATTEMPT_DAYS_KEPT = 10

BUCKETS = ("latest_session", "previous_session", "3_to_10_days", "10_plus_days", "none")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_time(value: Any) -> Optional[datetime]:
    from app.services.market_breadth import _parse_time
    return _parse_time(value)


def latest_session_date(now: Optional[datetime] = None) -> date:
    """ET date of the current or most recent trading session: today once the regular
    session has opened on a trading day, otherwise the last trading day before now."""
    from app.services import market_calendar as mc

    et = mc._to_et(now or _now())
    d = et.date()
    if mc.is_trading_day(d) and et.time() >= mc.OPEN:
        return d
    return mc.previous_trading_day(d)


def print_time(payload: Optional[Mapping[str, Any]], fetched_at: Optional[datetime] = None) -> Optional[datetime]:
    """When the quote's price printed (``market_time``); the fetch time only for a
    legacy payload that has no trade time at all. None when neither is known."""
    if not payload:
        return aware(fetched_at)
    return parse_time(payload.get("market_time")) or aware(fetched_at)


def print_session_date(payload: Optional[Mapping[str, Any]], fetched_at: Optional[datetime] = None) -> Optional[date]:
    from app.services import market_calendar as mc

    ts = print_time(payload, fetched_at)
    return mc._to_et(ts).date() if ts else None


def is_stale_print(payload: Optional[Mapping[str, Any]], fetched_at: Optional[datetime] = None,
                   now: Optional[datetime] = None) -> bool:
    """True when the print belongs to a session before the latest one. A payload
    with no known print time is not judged here (False)."""
    d = print_session_date(payload, fetched_at)
    return d is not None and d < latest_session_date(now)


def bucket_of(payload: Optional[Mapping[str, Any]], fetched_at: Optional[datetime] = None,
              now: Optional[datetime] = None) -> str:
    from app.services import market_calendar as mc

    now = now or _now()
    ts = print_time(payload, fetched_at)
    if ts is None:
        return "none"
    d = mc._to_et(ts).date()
    latest = latest_session_date(now)
    if d >= latest:
        return "latest_session"
    if d == mc.previous_trading_day(latest):
        return "previous_session"
    return "10_plus_days" if (now - ts) >= timedelta(days=DEAD_SYMBOL_DAYS) else "3_to_10_days"


# ── attempts ───────────────────────────────────────────────────────────────

def failure_info(payload: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    f = (payload or {}).get(FAILURE_KEY)
    return f if isinstance(f, dict) else {}


def last_attempt_at(payload: Optional[Mapping[str, Any]]) -> Optional[datetime]:
    return parse_time(failure_info(payload).get("last_at"))


def with_failure(payload: Mapping[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    """Copy of the stored payload with one more recorded attempt that returned nothing
    newer. Nothing else changes: not the price, not the print time, and not the row's
    fetched_at (that is a column the caller leaves alone)."""
    from app.services import market_calendar as mc

    now = now or _now()
    out = copy.deepcopy(dict(payload))
    f = dict(failure_info(out))
    stamp = now.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    f["count"] = int(f.get("count") or 0) + 1
    f["first_at"] = f.get("first_at") or stamp
    f["last_at"] = stamp
    days = [d for d in (f.get("days") or []) if isinstance(d, str)]
    today = mc._to_et(now).date().isoformat()
    if today not in days:
        days.append(today)
    f["days"] = days[-MAX_ATTEMPT_DAYS_KEPT:]
    out[FAILURE_KEY] = f
    return out


def is_dead(payload: Optional[Mapping[str, Any]], fetched_at: Optional[datetime] = None,
            now: Optional[datetime] = None) -> bool:
    """Old print AND repeated real attempts on several days that found nothing newer."""
    if not payload:
        return False
    now = now or _now()
    ts = print_time(payload, fetched_at)
    if ts is None or (now - ts) <= timedelta(days=DEAD_SYMBOL_DAYS):
        return False
    f = failure_info(payload)
    return int(f.get("count") or 0) >= DEAD_MIN_ATTEMPTS and len(f.get("days") or []) >= DEAD_MIN_ATTEMPT_DAYS


def dead_retry_due(payload: Optional[Mapping[str, Any]], now: Optional[datetime] = None) -> bool:
    last = last_attempt_at(payload)
    return last is None or ((now or _now()) - last).total_seconds() >= DEAD_RETRY_S


# ── write rule ─────────────────────────────────────────────────────────────

def accept_quote(stored: Optional[Mapping[str, Any]], new: Mapping[str, Any],
                 stored_fetched_at: Optional[datetime] = None, now: Optional[datetime] = None) -> bool:
    """May ``new`` replace the stored payload (and advance fetched_at)?

    Yes when it is a current-session print, or has no row to protect, or its print is
    newer than the stored one. No when it is stale by print and not newer: that is the
    same old quote again, and storing it would make it look freshly fetched."""
    if not is_stale_print(new, None, now):
        return True
    if not stored:
        return True
    new_t, old_t = print_time(new), print_time(stored, stored_fetched_at)
    return new_t is not None and (old_t is None or new_t > old_t)


def clean_for_store(q: Mapping[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    """Payload as stored: no transient keys, ``fetched_at`` = when WE got it. (Public.com
    puts its trade time in ``timestamp``/``fetched_at``; that is the print, not the fetch.)"""
    now = now or _now()
    out = {k: v for k, v in q.items() if k not in ("cached", "cache_age_seconds", FAILURE_KEY)}
    out["fetched_at"] = now.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    return out


def apply_to_row(snap: Any, data: Mapping[str, Any], ttl: int, now: Optional[datetime] = None,
                 record_failure: bool = True) -> bool:
    """Write ``data`` onto an existing QuoteSnapshot row under the rule above.
    True when the row now holds ``data`` (fetched_at advanced); False when the stored
    quote was kept and only the attempt was recorded."""
    now = now or _now()
    stored = dict(snap.payload or {})
    if accept_quote(stored, data, aware(snap.fetched_at), now):
        snap.payload = clean_for_store(data, now)
        snap.fetched_at = now
        snap.ttl_seconds = ttl
        snap.data_source = data.get("data_source")
        return True
    if record_failure:
        snap.payload = with_failure(stored, now)
    return False


def record_attempts(snap: Any, now: Optional[datetime] = None) -> None:
    """The provider was asked and returned nothing for this row: record it, keep the rest."""
    if snap is not None and snap.payload:
        snap.payload = with_failure(dict(snap.payload), now)


# ── admin read side ────────────────────────────────────────────────────────

def freshness_summary(db, symbols: Optional[Sequence[str]] = None, now: Optional[datetime] = None,
                      cap: int = 40) -> Dict[str, Any]:
    """DB-only: how old the price PRINTS are across the stock-page universe (not when
    rows were written): counts by print-time bucket and by source, the worst symbols,
    and the dead symbols by name (capped)."""
    from app.models.quote_snapshot import QuoteSnapshot

    now = now or _now()
    if symbols is None:
        from app.services.stock_briefs import universe_symbols
        symbols = universe_symbols()
    uni = list(dict.fromkeys(s.upper() for s in symbols))
    rows = {}
    if uni:
        for sym, payload, fetched, src in db.query(QuoteSnapshot.symbol, QuoteSnapshot.payload,
                                                   QuoteSnapshot.fetched_at, QuoteSnapshot.data_source) \
                .filter(QuoteSnapshot.symbol.in_(uni)):
            rows[sym] = (payload if isinstance(payload, dict) else {}, aware(fetched), src)
    buckets = {b: 0 for b in BUCKETS}
    by_source: Dict[str, Dict[str, int]] = {}
    items: List[Tuple[str, str, Optional[datetime], Optional[str], Dict[str, Any], Optional[datetime]]] = []
    for sym in uni:
        payload, fetched, src = rows.get(sym, ({}, None, None))
        # A row with no payload is "none" even if it has a write time.
        b = bucket_of(payload, fetched if payload else None, now) if payload else "none"
        buckets[b] += 1
        s = (src or (payload or {}).get("data_source") or "none")
        by_source.setdefault(s, {x: 0 for x in BUCKETS})[b] += 1
        items.append((sym, b, print_time(payload, fetched if payload else None), s, payload, fetched))
    latest = latest_session_date(now)
    behind = [i for i in items if i[1] != "latest_session"]
    behind.sort(key=lambda i: (i[2] or datetime.min.replace(tzinfo=timezone.utc), i[0]))
    worst = []
    for sym, b, pt, s, payload, fetched in behind[:cap]:
        f = failure_info(payload)
        worst.append({"symbol": sym, "bucket": b, "source": s,
                      "print_time": pt.isoformat() if pt else None,
                      "age_days": round((now - pt).total_seconds() / 86400, 1) if pt else None,
                      "row_fetched_at": fetched.isoformat() if fetched else None,
                      "attempts": int(f.get("count") or 0), "last_attempt_at": f.get("last_at")})
    dead = sorted(i[0] for i in items if is_dead(i[4], i[5], now))
    return {"as_of": now.isoformat(), "universe": len(uni), "latest_session": latest.isoformat(),
            "buckets": buckets, "by_source": by_source,
            "latest_session_share": round(buckets["latest_session"] / len(uni), 4) if uni else 0.0,
            "worst": worst, "worst_total": len(behind),
            "dead": dead[:cap], "dead_total": len(dead)}
