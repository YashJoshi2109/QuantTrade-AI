"""Bar checks for one NYSE session.

For every held ticker (all portfolios) and every screener-universe ticker:
  * the session's daily bar exists in ``price_bars``; a missing one is fetched
    with the existing DataFetcher (bounded budget, a pause between calls) and
    flagged when it is still missing;
  * the stored close agrees with a second provider (Alpaca SIP consolidated
    daily bars, the same source bar_hygiene repairs from) within 0.5%;
  * no session is missing in the last 10 trading days;
  * no split break (a >4x close-to-close jump, bar_hygiene.split_breaks);
  * held tickers that are retired / delisted (ticker_lifecycle or
    ``symbols.is_active = false``) are flagged.

Held tickers rank first for the fetch and cross-check budgets, and their
findings are critical (they move portfolio P&L); universe findings are warnings.
Providers are injected so tests never touch the network.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Optional, Set

from app.services.bar_hygiene import finite_pos, split_breaks
from app.services.eod_verify.common import (CLOSE_TOLERANCE, CRITICAL, INFO, WARNING, Issue, as_utc_date,
                                            day_start, env_float, env_int, recent_sessions)

logger = logging.getLogger(__name__)

Fetcher = Callable[[object, str, date, date], int]
SecondSource = Callable[[List[str], date], Optional[Dict[str, float]]]

_IN_CHUNK = 500
_SIP_CHUNK = 100


@dataclass
class BarCheckResult:
    issues: List[Issue] = field(default_factory=list)
    closes: Dict[str, float] = field(default_factory=dict)   # stored session close per ticker
    mismatched: Set[str] = field(default_factory=set)        # close disagrees with the second source
    retired: Set[str] = field(default_factory=set)
    counts: Dict[str, int] = field(default_factory=dict)


# ── providers (defaults; tests inject fakes) ─────────────────────────────────

def default_fetcher(db, symbol: str, start: date, end: date) -> int:
    """Store missing daily bars through the existing ingest path (completed sessions only)."""
    from app.services.data_fetcher import DataFetcher

    return DataFetcher.sync_price_data_to_db(
        db, symbol,
        start_date=datetime.combine(start, datetime.min.time()),
        end_date=datetime.combine(end + timedelta(days=1), datetime.min.time()),
    )


def alpaca_sip_closes(symbols: List[str], session: date, *, sleep=time.sleep) -> Optional[Dict[str, float]]:
    """{symbol: session close} from Alpaca SIP daily bars (raw, consolidated tape).
    None when Alpaca is not configured. Batched 100 symbols per request."""
    from app.config import settings

    if not settings.ALPACA_API_KEY or not settings.ALPACA_SECRET_KEY:
        return None
    from app.services.alpaca_client import alpaca_client

    days = max(7, (datetime.now(timezone.utc).date() - session).days + 7)
    pause = env_float("EOD_VERIFY_SIP_DELAY_S", 0.3)
    out: Dict[str, float] = {}
    for i in range(0, len(symbols), _SIP_CHUNK):
        chunk = symbols[i:i + _SIP_CHUNK]
        try:
            rows = alpaca_client.get_daily_bars_sip(chunk, days=days)
        except Exception as e:  # noqa: BLE001
            logger.warning("eod verify: SIP bars failed for %d symbols: %s", len(chunk), e)
            rows = {}
        for sym, bars in (rows or {}).items():
            for d, _o, _h, _l, c, _v in bars:
                if d == session and finite_pos(c):
                    out[sym.upper()] = float(c)
        if i + _SIP_CHUNK < len(symbols):
            sleep(pause)
    return out


# ── db ───────────────────────────────────────────────────────────────────────

def load_window(db, symbols: Iterable[str], start: date, end: date) -> Dict[str, Dict[date, float]]:
    """{symbol: {UTC bar date: close}} for stored bars in [start, end]."""
    from app.models.price import PriceBar
    from app.models.symbol import Symbol

    syms = sorted({s for s in symbols if s})
    out: Dict[str, Dict[date, float]] = {}
    for i in range(0, len(syms), _IN_CHUNK):
        chunk = syms[i:i + _IN_CHUNK]
        rows = (
            db.query(Symbol.symbol, PriceBar.timestamp, PriceBar.close)
            .join(PriceBar, PriceBar.symbol_id == Symbol.id)
            .filter(Symbol.symbol.in_(chunk),
                    PriceBar.timestamp >= day_start(start),
                    PriceBar.timestamp < day_start(end + timedelta(days=1)))
            .all()
        )
        for sym, ts, close in rows:
            c = finite_pos(close)
            d = as_utc_date(ts)
            if c is not None and d is not None:
                out.setdefault(sym, {})[d] = c
    return out


def inactive_in_db(db, symbols: Iterable[str]) -> Set[str]:
    from app.models.symbol import Symbol

    syms = sorted({s for s in symbols if s})
    out: Set[str] = set()
    try:
        for i in range(0, len(syms), _IN_CHUNK):
            out |= {s.upper() for (s,) in db.query(Symbol.symbol)
                    .filter(Symbol.symbol.in_(syms[i:i + _IN_CHUNK]), Symbol.is_active.is_(False)).all()}
    except Exception as e:  # noqa: BLE001  (lifecycle column not migrated yet)
        logger.debug("eod verify: is_active lookup failed: %s", e)
    return out


# ── the check ────────────────────────────────────────────────────────────────

def check_bars(
    db,
    session: date,
    held: Iterable[str],
    universe: Iterable[str] = (),
    *,
    fetcher: Optional[Fetcher] = None,
    second_source: Optional[SecondSource] = None,
    fetch_budget: Optional[int] = None,
    fetch_delay_s: Optional[float] = None,
    crosscheck_max: Optional[int] = None,
    sleep=time.sleep,
) -> BarCheckResult:
    from app.services import ticker_lifecycle as tl

    fetcher = fetcher or default_fetcher
    second_source = second_source or alpaca_sip_closes
    fetch_budget = env_int("EOD_VERIFY_FETCH_MAX", 50) if fetch_budget is None else fetch_budget
    fetch_delay_s = env_float("EOD_VERIFY_FETCH_DELAY_S", 1.0) if fetch_delay_s is None else fetch_delay_s
    crosscheck_max = env_int("EOD_VERIFY_CROSSCHECK_MAX", 1000) if crosscheck_max is None else crosscheck_max

    res = BarCheckResult()
    held_set = {s.upper() for s in held if s}
    uni_set = {s.upper() for s in universe if s} - held_set
    sessions = recent_sessions(session)

    def sev(sym: str) -> str:
        return CRITICAL if sym in held_set else WARNING

    # Retired / delisted tickers: nothing trades, so no bar is expected.
    db_inactive = inactive_in_db(db, held_set | uni_set)
    retired = {s for s in held_set | uni_set if tl.is_retired(s) or s in db_inactive}
    res.retired = retired
    for s in sorted(retired & held_set):
        r = tl.retirement(s)
        why = r.note if r else "symbols.is_active is false"
        res.issues.append(Issue(WARNING, "retired_held_ticker", f"{s} is held but no longer trades: {why}", ticker=s))
    check = (held_set | uni_set) - retired

    bars = load_window(db, check, sessions[0], session)

    # Missing session bar: fetch (held first), then flag what is still missing.
    missing = sorted((s for s in check if session not in bars.get(s, {})), key=lambda s: (s not in held_set, s))
    to_fetch, skipped = missing[:max(0, fetch_budget)], missing[max(0, fetch_budget):]
    fetched = 0
    for n, s in enumerate(to_fetch):
        try:
            fetcher(db, s, sessions[0] - timedelta(days=5), session)
            fetched += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("eod verify: bar fetch failed for %s: %s", s, e)
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        if n + 1 < len(to_fetch) and fetch_delay_s > 0:
            sleep(fetch_delay_s)
    if to_fetch:
        bars.update(load_window(db, to_fetch, sessions[0], session))
    still_missing = [s for s in missing if session not in bars.get(s, {})]
    for s in still_missing:
        tried = "fetch attempted" if s in to_fetch else "not fetched (budget used up)"
        res.issues.append(Issue(sev(s), "missing_bar", f"No {session.isoformat()} bar for {s} ({tried})", ticker=s))
    if skipped:
        res.issues.append(Issue(INFO, "fetch_budget_exhausted",
                                f"{len(skipped)} missing bars were not fetched (EOD_VERIFY_FETCH_MAX={fetch_budget})",
                                actual=float(len(skipped))))

    # Gaps in the last 10 sessions and split breaks.
    for s in sorted(check):
        series = bars.get(s) or {}
        if not series:
            continue
        first = min(series)
        gaps = [d for d in sessions[:-1] if d >= first and d not in series]
        if gaps:
            res.issues.append(Issue(WARNING, "missing_sessions",
                                    f"{s} has no bar for {len(gaps)} of the last {len(sessions)} sessions: "
                                    + ", ".join(d.isoformat() for d in gaps),
                                    ticker=s, actual=float(len(gaps))))
        days = [d for d in sessions if d in series]
        vals = [series[d] for d in days]
        for i in split_breaks(vals):
            res.issues.append(Issue(sev(s), "split_break",
                                    f"{s} close jumped {vals[i - 1]:g} -> {vals[i]:g} on {days[i].isoformat()} "
                                    f"(>4x: unadjusted split or ticker reuse)",
                                    ticker=s, expected=vals[i - 1], actual=vals[i]))

    res.closes = {s: bars[s][session] for s in check if session in bars.get(s, {})}

    # Cross-check against the second provider.
    ranked = sorted(res.closes, key=lambda s: (s not in held_set, s))[:max(0, crosscheck_max)]
    agreed = no_ref = 0
    ref: Optional[Dict[str, float]] = None
    if ranked:
        try:
            ref = second_source(ranked, session)
        except Exception as e:  # noqa: BLE001
            logger.warning("eod verify: second source failed: %s", e)
            ref = None
    if ranked and ref is None:
        res.issues.append(Issue(INFO, "second_source_unavailable",
                                "Second price source (Alpaca SIP) not configured or unreachable: closes were not "
                                "cross-checked"))
    elif ref is not None:
        uncovered = []
        for s in ranked:
            r = finite_pos(ref.get(s))
            if r is None:
                no_ref += 1
                uncovered.append(s)
                continue
            c = res.closes[s]
            if abs(c - r) / r > CLOSE_TOLERANCE:
                res.mismatched.add(s)
                res.issues.append(Issue(sev(s), "close_mismatch",
                                        f"{s} stored close {c:g} vs second source {r:g} "
                                        f"({(c - r) / r * 100:+.2f}%, tolerance {CLOSE_TOLERANCE * 100:.1f}%)",
                                        ticker=s, expected=r, actual=c))
            else:
                agreed += 1
        if uncovered:
            res.issues.append(Issue(INFO, "second_source_no_coverage",
                                    f"Second source had no {session.isoformat()} bar for {len(uncovered)} tickers: "
                                    + ", ".join(uncovered[:20]) + (" ..." if len(uncovered) > 20 else ""),
                                    actual=float(len(uncovered))))

    res.counts = {
        "held_tickers": len(held_set),
        "universe_tickers": len(uni_set),
        "tickers_checked": len(check),
        "retired": len(retired),
        "bars_missing_before_fetch": len(missing),
        "bars_fetched": fetched,
        "bars_missing": len(still_missing),
        "closes_cross_checked": agreed + len(res.mismatched),
        "closes_agreed": agreed,
        "closes_mismatched": len(res.mismatched),
        "closes_without_reference": no_ref,
    }
    return res
