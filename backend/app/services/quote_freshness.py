"""Quote freshness by PRINT time, not by when the row was written.

Incident (prod, 2026-12-02): every quote_snapshots row had ``fetched_at`` under two
hours old, yet 612 of 727 payloads carried a price from a session days or weeks back
(``market_time`` 2026-11-20 for YUM). The writers stamped ``fetched_at = now`` on
whatever the provider answered, including a Public.com ``last`` that was an old
overnight-venue print. TTL checks, "stalest first" ordering and audits that read
``fetched_at`` then saw an up-to-date row and never refetched it.

Second finding (same day, checked against Yahoo daily closes): Public.com's
``last_timestamp`` is the last trade of ITS OWN extended/overnight venue (days old for many
names, tiny volume) while ``last``, the previous close and the one-day change in the same
response are current. The old code dated the REGULAR session from that print, so a correct
latest close was labelled with an old session. The regular block is now attributed from the
fetch time and the calendar (canonical_quote / public_client.reference_session) and the
extended print dates only the ``extended`` block. Because a provider can also return a
genuinely old value, an attributed quote is checked against what we already hold (below).

Rules kept here, shared by every writer and reader:

* "Print time" of a quote is ``market_time`` = ``as_of``: the time of its REGULAR price (the
  session close, or the regular trade time). A quote is current when that time's session is
  the current or most recent one (``latest_session_date``); the extended print's own time
  (payload ``print_time``) never decides this. Otherwise it is stale by print, whatever
  ``fetched_at`` says.
* Verification of a Public.com quote against held references (``verify_quote``): verified,
  contradicted (do not store, send to the fallback chain) or unverifiable (store, attributed
  by fetch time).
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
# Public's previous close must match our own close for the session before the attributed one
# within this relative tolerance (daily closes agree to the cent; this allows rounding and
# adjusted-bar differences).
VERIFY_TOLERANCE = 0.005
TRUSTED_SESSION_SOURCES = ("provider_print", "verified_reference")
SESSION_SOURCES = ("provider_print", "verified_reference", "fetch_time", "unknown")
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


def with_failure(payload: Mapping[str, Any], now: Optional[datetime] = None,
                 contradicted: bool = False) -> Dict[str, Any]:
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
    if contradicted:
        f["contradicted_at"] = stamp          # the provider's answer disagreed with what we hold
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


# ── verification against what we already hold ─────────────────────────────

def _num(v: Any) -> Optional[float]:
    try:
        x = float(v)
        return x if x == x and x > 0 else None
    except (TypeError, ValueError):
        return None


# A stored session close is a reference only once the row was written this long after the close
# (the closing prints and the official close settle within minutes).
SETTLE_AFTER_CLOSE_S = 30 * 60
# Daily bars in price_bars are yfinance bars stamped at ET midnight (04:00 or 05:00 UTC); anything
# else (Alpha Vantage naive midnight, 00:00 UTC) maps to the wrong ET date and is ignored.
BAR_UTC_HOURS = (4, 5)
# yfinance bars are dividend-adjusted (auto_adjust): the bar of a session before an ex-dividend date
# is LOWER than the unadjusted close Public reports. Provider previous close above the bar by up to
# this share is "unverifiable", not contradicted.
DIVIDEND_ADJUST_MAX = 0.12
# A previous close that differs by a common split factor (either way) is a split adjustment.
SPLIT_FACTORS = (2.0, 3.0, 4.0, 5.0, 10.0, 20.0)
SPLIT_TOLERANCE = 0.01


def stored_references(payload: Optional[Mapping[str, Any]],
                      fetched_at: Optional[datetime] = None) -> Dict[str, float]:
    """{session date iso: close} held in a stored canonical payload's regular block, but only
    when that row's session attribution was itself checked (session_source provider_print or
    verified_reference). Rows written before this rule are mislabelled by up to weeks and are
    not references. The session's own close counts only when that session is finished (not live,
    close_time present) and the row was written at least SETTLE_AFTER_CLOSE_S after the close: an
    intraday price is not a close. The previous close of that session is a reference for the
    session before it, under the same trust rule."""
    if not payload or payload.get("session_source") not in TRUSTED_SESSION_SOURCES:
        return {}
    r = payload.get("regular") if isinstance(payload.get("regular"), dict) else {}
    out: Dict[str, float] = {}
    if r.get("previous_session_date") and _num(r.get("previous_close")):
        out[str(r["previous_session_date"])] = _num(r["previous_close"])
    close_t = parse_time(r.get("close_time"))
    written = aware(fetched_at)
    if (r.get("session_date") and _num(r.get("price")) and not r.get("live") and close_t is not None
            and written is not None and written >= close_t + timedelta(seconds=SETTLE_AFTER_CLOSE_S)):
        out[str(r["session_date"])] = _num(r["price"])
    return out


def stored_pair(payload: Optional[Mapping[str, Any]]) -> Optional[tuple]:
    """(session date iso, regular price, regular previous close) of a stored row, used only as
    NEGATIVE evidence (replay detection); any session_source."""
    if not payload:
        return None
    r = payload.get("regular") if isinstance(payload.get("regular"), dict) else {}
    if r.get("session_date") and _num(r.get("price")) and _num(r.get("previous_close")):
        return (str(r["session_date"]), _num(r["price"]), _num(r["previous_close"]))
    return None


def load_evidence(session_factory, symbols: Sequence[str], now: Optional[datetime] = None,
                  bar_days: int = 20) -> tuple:
    """Sync (worker thread), database only, no provider call. Returns
    ({symbol: {session date iso: close}}, {symbol: stored_pair}): references from verified
    stored regular blocks and from ET-midnight daily bars in price_bars, and the stored rows'
    (session, price, previous close) pairs."""
    from app.models.price import PriceBar
    from app.models.quote_snapshot import QuoteSnapshot
    from app.models.symbol import Symbol
    from app.services import market_calendar as mc

    now = now or _now()
    syms = [s.upper() for s in symbols]
    out: Dict[str, Dict[str, float]] = {s: {} for s in syms}
    pairs: Dict[str, tuple] = {}
    db = session_factory()
    if db is None:
        return out, pairs
    try:
        try:
            for sym, payload, fetched in db.query(QuoteSnapshot.symbol, QuoteSnapshot.payload,
                                                  QuoteSnapshot.fetched_at).filter(QuoteSnapshot.symbol.in_(syms)):
                pl = payload if isinstance(payload, dict) else None
                out.setdefault(sym, {}).update(stored_references(pl, fetched))
                pr = stored_pair(pl)
                if pr:
                    pairs[sym] = pr
        except Exception:  # noqa: BLE001
            db.rollback()
        try:
            since = now - timedelta(days=bar_days)
            q = (db.query(Symbol.symbol, PriceBar.timestamp, PriceBar.close)
                 .join(PriceBar, PriceBar.symbol_id == Symbol.id)
                 .filter(Symbol.symbol.in_(syms), PriceBar.timestamp >= since))
            for sym, ts, close in q:
                if not (close and close > 0 and ts is not None):
                    continue
                utc = aware(ts).astimezone(timezone.utc)
                if utc.hour not in BAR_UTC_HOURS or utc.minute or utc.second:
                    continue                 # not an ET-midnight stamp: its ET date would be wrong
                d = mc._to_et(utc).date().isoformat()
                out.setdefault(sym, {}).setdefault(d, float(close))   # a verified stored close wins
        except Exception:  # noqa: BLE001  (no price_bars table: no bar references)
            db.rollback()
    finally:
        db.close()
    return out, pairs


def load_references(session_factory, symbols: Sequence[str], now: Optional[datetime] = None,
                    bar_days: int = 20) -> Dict[str, Dict[str, float]]:
    return load_evidence(session_factory, symbols, now, bar_days)[0]


VERIFIED, CONTRADICTED, UNVERIFIABLE = "verified", "contradicted", "unverifiable"


def _explained_by_adjustment(reported: float, held: float) -> bool:
    """A mismatch that a dividend-adjusted bar or a split explains."""
    ratio = reported / held
    if 1.0 < ratio <= 1.0 + DIVIDEND_ADJUST_MAX:
        return True
    return any(abs(ratio - f) / f <= SPLIT_TOLERANCE or abs(ratio - 1.0 / f) * f <= SPLIT_TOLERANCE
               for f in SPLIT_FACTORS)


def verify_quote(q: Mapping[str, Any], refs: Optional[Mapping[str, float]],
                 stored: Optional[tuple] = None) -> str:
    """Is a canonical quote's attributed regular session believable? Only what we hold is used
    (never bid/ask, no provider call).

    * session_source verified_reference (bars for that very session): verified;
    * Public's previous close against our close for the session before the attributed one,
      within VERIFY_TOLERANCE: match = verified; a mismatch is contradicted unless a dividend-
      adjusted bar (provider higher by up to DIVIDEND_ADJUST_MAX) or a split factor explains it
      (then unverifiable);
    * only when BOTH previous-close signals are missing (none reported, none held): the replay
      check. If the stored row holds an OLDER session with exactly the same regular price and
      previous close (to the cent), the provider is repeating that old answer: contradicted;
    * otherwise unverifiable (stored, attributed by fetch time)."""
    if q.get("session_source") == "verified_reference":
        return VERIFIED
    r = q.get("regular") if isinstance(q.get("regular"), dict) else None
    if not r or not r.get("session_date"):
        return UNVERIFIABLE
    refs = refs or {}
    sd, psd = str(r["session_date"]), r.get("previous_session_date")
    held_prev = _num(refs.get(str(psd))) if psd else None
    reported_prev = _num(q.get("public_previous_close"))
    if held_prev is not None and reported_prev is not None:
        if abs(reported_prev - held_prev) / held_prev <= VERIFY_TOLERANCE:
            return VERIFIED
        return UNVERIFIABLE if _explained_by_adjustment(reported_prev, held_prev) else CONTRADICTED
    if held_prev is None and reported_prev is None and stored:
        old_sd, old_price, old_prev = stored
        price, prev = _num(r.get("price")), _num(r.get("previous_close"))
        if (old_sd < sd and price is not None and prev is not None
                and round(price, 2) == round(old_price, 2) and round(prev, 2) == round(old_prev, 2)):
            return CONTRADICTED
    return UNVERIFIABLE


def mark_verified(q: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(q)
    out["session_source"] = "verified_reference"
    return out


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
                 record_failure: bool = True, contradicted: bool = False) -> bool:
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
        snap.payload = with_failure(stored, now, contradicted)
    return False


def mark_contradicted(snap: Any, now: Optional[datetime] = None) -> None:
    """A provider answer disagreed with what we hold but the whole chain has not been asked:
    note it for the admin view WITHOUT counting an attempt (only a full chain that returned nothing
    newer counts toward dead)."""
    if snap is not None and snap.payload:
        p = copy.deepcopy(dict(snap.payload))
        f = dict(failure_info(p))
        f["contradicted_at"] = (now or _now()).astimezone(timezone.utc).replace(microsecond=0).isoformat()
        p[FAILURE_KEY] = f
        snap.payload = p


def record_attempts(snap: Any, now: Optional[datetime] = None, contradicted: bool = False) -> None:
    """The provider was asked and returned nothing (or something contradicted) for this row:
    record it, keep the rest."""
    if snap is not None and snap.payload:
        snap.payload = with_failure(dict(snap.payload), now, contradicted)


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
    attribution = {k: 0 for k in SESSION_SOURCES}
    contradicted = 0
    by_source: Dict[str, Dict[str, int]] = {}
    items: List[Tuple[str, str, Optional[datetime], Optional[str], Dict[str, Any], Optional[datetime]]] = []
    for sym in uni:
        payload, fetched, src = rows.get(sym, ({}, None, None))
        # A row with no payload is "none" even if it has a write time.
        b = bucket_of(payload, fetched if payload else None, now) if payload else "none"
        buckets[b] += 1
        if payload:
            ss = payload.get("session_source")
            attribution[ss if ss in SESSION_SOURCES else "unknown"] += 1
            if b != "latest_session" and failure_info(payload).get("contradicted_at"):
                contradicted += 1
        s = (src or (payload or {}).get("data_source") or "none")
        by_source.setdefault(s, {x: 0 for x in BUCKETS})[b] += 1
        items.append((sym, b, print_time(payload, fetched if payload else None), s, payload, fetched))
    latest = latest_session_date(now)
    behind = [i for i in items if i[1] != "latest_session"]
    behind.sort(key=lambda i: (i[2] or datetime.min.replace(tzinfo=timezone.utc), i[0]))
    worst = []
    for sym, b, pt, s, payload, fetched in behind[:cap]:
        f = failure_info(payload)
        ext = parse_time((payload or {}).get("print_time"))
        worst.append({"symbol": sym, "bucket": b, "source": s,
                      "print_time": pt.isoformat() if pt else None,
                      "session_source": (payload or {}).get("session_source"),
                      "extended_print_time": ext.isoformat() if ext else None,
                      "extended_age_days": round((now - ext).total_seconds() / 86400, 1) if ext else None,
                      "contradicted": bool(f.get("contradicted_at")),
                      "age_days": round((now - pt).total_seconds() / 86400, 1) if pt else None,
                      "row_fetched_at": fetched.isoformat() if fetched else None,
                      "attempts": int(f.get("count") or 0), "last_attempt_at": f.get("last_at")})
    dead = sorted(i[0] for i in items if is_dead(i[4], i[5], now))
    return {"as_of": now.isoformat(), "universe": len(uni), "latest_session": latest.isoformat(),
            "buckets": buckets, "by_source": by_source,
            "attribution": attribution, "contradicted": contradicted,
            "latest_session_share": round(buckets["latest_session"] / len(uni), 4) if uni else 0.0,
            "worst": worst, "worst_total": len(behind),
            "dead": dead[:cap], "dead_total": len(dead)}
