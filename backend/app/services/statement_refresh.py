"""Scheduled refresh of ``financial_statements`` for the stock-page universe.

The stock page's filing insights and the nightly AI briefs read
``financial_statements``. Until now a company's statements were only synced when
someone opened its research page (no rows yet, or an old parser version), so a
company with rows was never looked at again: that is why 600 companies were fresh
(they are viewed) and 100+ were months old.

Every hour (APScheduler, leader-guarded, in the API process; see ``schedule``)
and on demand from the admin console (``admin_jobs``: job ``statement_refresh``):

  1. pick the tickers whose check is due, never-loaded first, then the ones whose
     newest stored filing is oldest;
  2. for each one, one at a time, read SEC's submissions list: when SEC lists a
     10-K / 10-Q filed after our newest ``filed_date``, run the normal EDGAR sync
     (``sec_edgar_service.sync_edgar_data``, which also reads co-registrant
     CIKs for combined filings) and release the parsed JSON before the next one;
  3. record the outcome in ``statement_refresh_state`` with when to look again.
     Foreign filers (20-F / 40-F / 6-K only) and tickers without a CIK are
     recorded with the reason and rechecked rarely; a filing SEC has not
     published facts for ("sec_lag") backs off but always expires.

Memory: this runs in the backend container (limit 1536 MiB, ~530-730 MiB used),
never the news-worker (768 MiB, ~470-565 MiB used). One company is in memory at a
time (a companyfacts JSON is 0.3-9 MB, a few hundred MB decoded for the largest
banks); ``gc.collect`` runs after each. Per-run bounds are below.
SEC rate: every request sleeps 0.12 s first (<= ~8/s).
"""
from __future__ import annotations

import gc
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

logger = logging.getLogger("statement_refresh")

JOB_ID = "statement_refresh"
# Bounds for one scheduled run (hourly) and one admin "run now".
MAX_CHECKS_PER_RUN = 40          # SEC submissions lookups
MAX_SYNCS_PER_RUN = 10           # full companyfacts syncs
RUN_TIME_BUDGET_S = 15 * 60
ADMIN_MAX_CHECKS = 150
ADMIN_MAX_SYNCS = 40
ADMIN_TIME_BUDGET_S = 40 * 60

# When to look at a ticker again.
RECHECK_UP_TO_DATE = {"fresh": 7, "aging": 3, "stale": 1}      # by age of the newest stored filing
RECHECK_FOREIGN_DAYS = 90
RECHECK_NO_CIK_DAYS = 14
RECHECK_NO_FILINGS_DAYS = 30
SEC_LAG_MAX_BACKOFF_DAYS = 14
ERROR_MAX_BACKOFF_HOURS = 24

FRESH_DAYS, AGING_DAYS, OLD_DAYS = 45, 100, 135
PERIODIC = ("10-K", "10-Q")
FOREIGN_FORMS = ("20-F", "40-F", "6-K")
BUCKETS = ("<=45d", "46-100d", "101-135d", ">135d", "none")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _age_days(filed: Optional[str], now: datetime) -> Optional[int]:
    if not filed:
        return None
    try:
        return (now.date() - datetime.strptime(filed[:10], "%Y-%m-%d").date()).days
    except ValueError:
        return None


def bucket_of(age: Optional[int]) -> str:
    if age is None:
        return "none"
    if age <= FRESH_DAYS:
        return "<=45d"
    if age <= AGING_DAYS:
        return "46-100d"
    if age <= OLD_DAYS:
        return "101-135d"
    return ">135d"


def universe() -> List[str]:
    from app.services.stock_briefs import universe_symbols
    return universe_symbols()


def latest_filed(db, symbols: Sequence[str]) -> Dict[str, str]:
    """{symbol: newest filed_date stored} for the symbols that have rows."""
    from sqlalchemy import func

    from app.models.edgar import FinancialStatement as F
    from app.models.symbol import Symbol as S
    out: Dict[str, str] = {}
    syms = [s.upper() for s in symbols]
    for i in range(0, len(syms), 400):
        rows = (db.query(S.symbol, func.max(F.filed_date)).join(F, F.symbol_id == S.id)
                .filter(S.symbol.in_(syms[i:i + 400])).group_by(S.symbol).all())
        out.update({sym: fd for sym, fd in rows if fd})
    return out


# ── planning ─────────────────────────────────────────────────────────────────

def plan(db, now: Optional[datetime] = None, limit: int = MAX_CHECKS_PER_RUN,
         symbols: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """Tickers whose check is due, in the order to look at them: never loaded
    first, then by age of the newest stored filing (oldest first)."""
    from app.models.edgar import StatementRefreshState as St
    now = now or _now()
    uni = [s.upper() for s in (symbols if symbols is not None else universe())]
    newest = latest_filed(db, uni)
    states = {s.symbol: s for s in db.query(St).filter(St.symbol.in_(uni)).all()} if uni else {}
    due = []
    for sym in dict.fromkeys(uni):
        st = states.get(sym)
        nxt = _aware(st.next_check_at) if st is not None else None
        if nxt is not None and nxt > now:
            continue
        nf = newest.get(sym)
        age = _age_days(nf, now)
        due.append({"symbol": sym, "newest_filed": nf, "age_days": age,
                    "why": "never_loaded" if nf is None else ("stale" if age is not None and age > AGING_DAYS
                                                              else "aging" if age is not None and age > FRESH_DAYS else "fresh")})
    rank = {"never_loaded": 0, "stale": 1, "aging": 2, "fresh": 3}
    due.sort(key=lambda d: (rank[d["why"]], d["newest_filed"] or "", d["symbol"]))
    return due[:limit]


# ── one ticker ───────────────────────────────────────────────────────────────

@dataclass
class Deps:
    """Network / DB seams (replaced in tests)."""
    get_cik: Callable[[str], Optional[str]]
    get_submissions: Callable[..., Optional[dict]]
    sync: Callable[..., dict]


def default_deps() -> Deps:
    from app.services import sec_edgar_service as sec
    return Deps(get_cik=sec.get_cik, get_submissions=sec.get_submissions, sync=sec.sync_edgar_data)


def _periodic_filings(subs: dict) -> List[Dict[str, str]]:
    r = ((subs or {}).get("filings") or {}).get("recent") or {}
    forms, dates, accs = r.get("form", []), r.get("filingDate", []), r.get("accessionNumber", [])
    return [{"form": f, "filed": dates[i], "accession": accs[i] if i < len(accs) else ""}
            for i, f in enumerate(forms) if f in PERIODIC and i < len(dates)]


def _upsert_state(db, symbol: str, now: datetime, status: str, reason: str, *, cik: Optional[str] = None,
                  sec_newest: Optional[str] = None, stored_newest: Optional[str] = None,
                  attempts: int = 0, next_in: timedelta) -> Any:
    from app.models.edgar import StatementRefreshState as St
    st = db.query(St).filter(St.symbol == symbol).first()
    if st is None:
        st = St(symbol=symbol)
        db.add(st)
    st.status, st.reason, st.cik = status, reason[:500], cik
    st.sec_newest_filed, st.stored_newest_filed, st.attempts = sec_newest, stored_newest, attempts
    st.last_checked_at, st.next_check_at = now, now + next_in
    db.commit()
    return st


def _up_to_date_delay(stored: Optional[str], now: datetime) -> timedelta:
    age = _age_days(stored, now)
    key = "stale" if age is not None and age > AGING_DAYS else "aging" if age is not None and age > FRESH_DAYS else "fresh"
    return timedelta(days=RECHECK_UP_TO_DATE[key])


def check_symbol(db, symbol: str, now: Optional[datetime] = None, deps: Optional[Deps] = None,
                 allow_sync: bool = True) -> Dict[str, Any]:
    """Look at one ticker and sync it when SEC lists a newer 10-K / 10-Q. Never
    raises for a data problem; the outcome is stored in statement_refresh_state."""
    from app.models.edgar import StatementRefreshState as St
    now = now or _now()
    deps = deps or default_deps()
    prev = db.query(St).filter(St.symbol == symbol).first()
    attempts = (prev.attempts if prev is not None else 0) or 0
    stored = latest_filed(db, [symbol]).get(symbol)

    did_sync = False

    def done(status: str, reason: str, next_in: timedelta, **kw):
        _upsert_state(db, symbol, now, status, reason, stored_newest=kw.pop("stored_newest", stored),
                      next_in=next_in, **kw)
        return {"symbol": symbol, "status": status, "reason": reason, "did_sync": did_sync}

    try:
        from app.models.symbol import Symbol
        if db.query(Symbol.id).filter(Symbol.symbol == symbol).first() is None:
            return done("no_symbol", "ticker is not in the symbols table", timedelta(days=RECHECK_NO_CIK_DAYS))
        cik = deps.get_cik(symbol)
        if not cik:
            return done("no_cik", "SEC has no CIK mapping for this ticker", timedelta(days=RECHECK_NO_CIK_DAYS))
        subs = deps.get_submissions(cik)
        if not subs:
            raise RuntimeError("SEC submissions unavailable")
        filings = _periodic_filings(subs)
        if not filings:
            forms = ((subs.get("filings") or {}).get("recent") or {}).get("form", [])
            foreign = sorted({f for f in forms if f in FOREIGN_FORMS})
            if foreign:
                return done("foreign_filer", f"files {'/'.join(foreign)} only, no 10-K/10-Q: not parsed by the "
                            "US-GAAP statement pipeline", timedelta(days=RECHECK_FOREIGN_DAYS), cik=cik)
            return done("no_periodic_filings", "no 10-K, 10-Q or foreign annual report in SEC's recent filings",
                        timedelta(days=RECHECK_NO_FILINGS_DAYS), cik=cik)
        newest = max(filings, key=lambda f: f["filed"])
        if stored and stored >= newest["filed"]:
            return done("up_to_date", f"newest {newest['form']} filed {newest['filed']} is stored",
                        _up_to_date_delay(stored, now), cik=cik, sec_newest=newest["filed"])
        if not allow_sync:
            return {"symbol": symbol, "status": "deferred", "reason": "sync budget used"}
        did_sync = True
        res = deps.sync(symbol, db, True)
        if res.get("status") != "ok":
            raise RuntimeError(str(res.get("message") or "sync failed"))
        after = latest_filed(db, [symbol]).get(symbol)
        merged = res.get("coregistrant_merged") or []
        if after and after >= newest["filed"]:
            note = f"stored {res.get('periods')} periods, newest filed {after}"
            if merged:
                note += f"; {len(merged)} filing(s) read from co-registrant CIKs"
            return done("synced", note, _up_to_date_delay(after, now), cik=cik, sec_newest=newest["filed"],
                        stored_newest=after)
        return done("sec_lag", f"SEC lists {newest['form']} filed {newest['filed']} ({newest['accession']}) but its "
                    f"companyfacts holds no facts for it; newest stored: {after or 'none'}",
                    timedelta(days=min(SEC_LAG_MAX_BACKOFF_DAYS, 2 ** attempts)), cik=cik,
                    sec_newest=newest["filed"], stored_newest=after, attempts=attempts + 1)
    except Exception as e:  # noqa: BLE001 (one ticker must not stop the run)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        logger.warning("statement refresh %s failed: %s", symbol, e)
        hours = min(ERROR_MAX_BACKOFF_HOURS, 2 ** attempts)
        return done("error", f"{type(e).__name__}: {e}"[:300], timedelta(hours=hours), attempts=attempts + 1)


# ── a run ────────────────────────────────────────────────────────────────────

def run_refresh(db=None, *, max_checks: int = MAX_CHECKS_PER_RUN, max_syncs: int = MAX_SYNCS_PER_RUN,
                time_budget_s: float = RUN_TIME_BUDGET_S, deps: Optional[Deps] = None,
                symbols: Optional[Sequence[str]] = None, now: Optional[Callable[[], datetime]] = None) -> Dict[str, Any]:
    """One bounded pass, one company at a time."""
    own = db is None
    if own:
        from app.db.database import SessionLocal
        if SessionLocal is None:
            return {"status": "error", "reason": "database not configured"}
        db = SessionLocal()
    clock = now or _now
    started = time.monotonic()
    out: Dict[str, Any] = {"checked": 0, "synced": 0, "deferred": 0, "by_status": {}, "symbols": []}
    try:
        todo = plan(db, clock(), max_checks, symbols)
        out["due"] = len(todo)
        syncs = 0
        for item in todo:
            if time.monotonic() - started > time_budget_s:
                out["stopped"] = "time budget"
                break
            res = check_symbol(db, item["symbol"], clock(), deps, allow_sync=syncs < max_syncs)
            out["checked"] += 1
            out["by_status"][res["status"]] = out["by_status"].get(res["status"], 0) + 1
            syncs += 1 if res.get("did_sync") else 0
            if res["status"] == "synced":
                out["synced"] += 1
            if res["status"] == "deferred":
                out["deferred"] += 1
            out["symbols"].append(f"{item['symbol']}:{res['status']}")
            db.expire_all()
            gc.collect()                      # drop the parsed companyfacts before the next company
    finally:
        if own:
            db.close()
    out["symbols"] = out["symbols"][:60]
    logger.info("statement refresh: %s", {k: v for k, v in out.items() if k != "symbols"})
    return out


def job_refresh() -> Dict[str, Any]:
    try:
        return run_refresh()
    except Exception as e:  # noqa: BLE001
        logger.warning("statement refresh job failed: %s", e)
        return {"status": "failed", "reason": f"{type(e).__name__}: {e}"}


def job_backfill() -> Dict[str, Any]:
    """Admin "run now": a larger bounded pass (still one company at a time)."""
    try:
        return run_refresh(max_checks=ADMIN_MAX_CHECKS, max_syncs=ADMIN_MAX_SYNCS, time_budget_s=ADMIN_TIME_BUDGET_S)
    except Exception as e:  # noqa: BLE001
        logger.warning("statement backfill failed: %s", e)
        return {"status": "failed", "reason": f"{type(e).__name__}: {e}"}


def schedule(sched) -> None:
    """Hourly at :20 (leader-guarded by app.main's guard_scheduler)."""
    from apscheduler.triggers.cron import CronTrigger
    sched.add_job(job_refresh, CronTrigger(minute=20), id=JOB_ID, replace_existing=True,
                  max_instances=1, coalesce=True, misfire_grace_time=1800)


# ── read side ────────────────────────────────────────────────────────────────

def freshness_summary(db, symbols: Optional[Sequence[str]] = None, now: Optional[datetime] = None,
                      cap: int = 40) -> Dict[str, Any]:
    """Cheap DB-only view for the admin console: how old the newest stored filing
    is across the stock-page universe, the worst tickers with the refresh job's
    reason for each, and the last AI-brief run with its skip reasons."""
    from app.models.edgar import StatementRefreshState as St
    now = now or _now()
    uni = list(dict.fromkeys(s.upper() for s in (symbols if symbols is not None else universe())))
    newest = latest_filed(db, uni)
    counts = {b: 0 for b in BUCKETS}
    ages: Dict[str, Optional[int]] = {}
    for sym in uni:
        age = _age_days(newest.get(sym), now)
        ages[sym] = age
        counts[bucket_of(age)] += 1
    states = {s.symbol: s for s in db.query(St).filter(St.symbol.in_(uni)).all()} if uni else {}
    worst_syms = sorted((s for s in uni if bucket_of(ages[s]) in ("101-135d", ">135d", "none")),
                        key=lambda s: (-(ages[s] if ages[s] is not None else 10 ** 6), s))
    worst = []
    for sym in worst_syms[:cap]:
        st = states.get(sym)
        worst.append({"symbol": sym, "bucket": bucket_of(ages[sym]), "newest_filed": newest.get(sym),
                      "age_days": ages[sym], "refresh_status": st.status if st else None,
                      "reason": st.reason if st else None,
                      "next_check_at": _aware(st.next_check_at).isoformat() if st and st.next_check_at else None})
    by_status: Dict[str, int] = {}
    for st in states.values():
        by_status[st.status] = by_status.get(st.status, 0) + 1
    return {"as_of": now.isoformat(), "universe": len(uni), "buckets": counts,
            "worst": worst, "worst_total": len(worst_syms), "refresh_states": by_status,
            "never_checked": sum(1 for s in uni if s not in states),
            "briefs": _briefs_block(db)}


def _briefs_block(db) -> Optional[Dict[str, Any]]:
    try:
        from app.models.stock_brief import StockBriefRun as R
        from app.services.stock_briefs import note_text, skip_reasons
        r = db.query(R).order_by(R.started_at.desc()).first()
        if r is None:
            return None
        return {"id": r.id, "status": r.status, "started_at": r.started_at.isoformat() if r.started_at else None,
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                "considered": r.symbols_considered, "submitted": r.submitted, "published": r.published,
                "note": note_text(r.note), "skip_reasons": skip_reasons(r.note)}
    except Exception as e:  # noqa: BLE001  (tables not created yet)
        logger.debug("briefs block unavailable: %s", e)
        return None
