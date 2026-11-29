"""Run, persist and read back the nightly verification.

Scheduler (app.main): ``eod_verification`` Mon-Fri 22:15 UTC, after
the post-close ingest + snapshot chain (post_close.py). ``run_verification_sync`` no-ops on
NYSE holidays and weekends (market_calendar), so nothing is written then.
"""
from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.models.eod_verification import (CRITICAL, INFO, RUN_FAILED, RUN_ISSUES, RUN_OK, RUN_RUNNING, WARNING,
                                         EodVerificationIssue, EodVerificationRun)
from app.services import market_calendar as mc
from app.services.eod_verify.bars import check_bars
from app.services.eod_verify.common import (MAX_ISSUES_PER_KIND, Issue, env_int, next_trading_day,
                                            session_to_verify, skip_reason)
from app.services.eod_verify.portfolios import check_portfolios, held_tickers, load_portfolios

logger = logging.getLogger(__name__)


def universe_tickers(db, limit: Optional[int] = None) -> List[str]:
    """Screener universe (screener_snapshots), largest market cap first."""
    limit = env_int("EOD_VERIFY_UNIVERSE_MAX", 1000) if limit is None else limit
    if limit <= 0:
        return []
    try:
        from app.models.screener_snapshot import ScreenerSnapshot

        rows = (db.query(ScreenerSnapshot.symbol, ScreenerSnapshot.market_cap).all())
    except Exception as e:  # noqa: BLE001  (table not created yet)
        logger.debug("eod verify: screener universe unavailable: %s", e)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return []
    rows = sorted(rows, key=lambda r: -(r[1] or 0.0))
    return [r[0].upper() for r in rows[:limit] if r[0]]


def cap_issues(issues: List[Issue]) -> List[Issue]:
    """Keep at most MAX_ISSUES_PER_KIND rows per (severity, kind); summarise the rest."""
    seen: Counter = Counter()
    out: List[Issue] = []
    for i in issues:
        key = (i.severity, i.kind)
        seen[key] += 1
        if seen[key] <= MAX_ISSUES_PER_KIND:
            out.append(i)
    for (sev, kind), n in seen.items():
        if n > MAX_ISSUES_PER_KIND:
            out.append(Issue(sev, kind, f"... and {n - MAX_ISSUES_PER_KIND} more {kind} issues (not stored)",
                             actual=float(n - MAX_ISSUES_PER_KIND)))
    return out


def run_verification(
    db,
    session: Optional[date] = None,
    *,
    now: Optional[datetime] = None,
    fetcher=None,
    second_source=None,
    universe: Optional[List[str]] = None,
    **bar_opts,
) -> Dict[str, Any]:
    """Verify one session's bars and every portfolio; store a run + its issues."""
    if session is None:
        session = session_to_verify(now)
        if session is None:
            return {"skipped": skip_reason(now)}
    if not mc.is_trading_day(session):
        return {"skipped": f"{session.isoformat()} is not an NYSE trading day"}

    run = EodVerificationRun(session_date=session, started_at=datetime.now(timezone.utc), status=RUN_RUNNING)
    db.add(run)
    db.commit()
    run_id = run.id
    try:
        loaded = load_portfolios(db)
        held = held_tickers(loaded)
        uni = universe_tickers(db) if universe is None else universe
        bars = check_bars(db, session, held, uni, fetcher=fetcher, second_source=second_source, **bar_opts)
        verified = {s: c for s, c in bars.closes.items() if s not in bars.mismatched}
        ports = check_portfolios(db, session, loaded, verified, retired=bars.retired)
        issues = cap_issues(bars.issues + ports.issues)
        sev = Counter(i.severity for i in bars.issues + ports.issues)
        kinds = Counter(i.kind for i in bars.issues + ports.issues)
        for i in issues:
            db.add(EodVerificationIssue(run_id=run_id, severity=i.severity, kind=i.kind, ticker=i.ticker,
                                        portfolio_id=i.portfolio_id, expected=i.expected, actual=i.actual,
                                        detail=(i.detail or "")[:4000]))
        run = db.get(EodVerificationRun, run_id)
        run.status = RUN_ISSUES if (sev[CRITICAL] or sev[WARNING]) else RUN_OK
        run.counts = {**bars.counts, **ports.counts,
                      "critical": sev[CRITICAL], "warning": sev[WARNING], "info": sev[INFO],
                      "by_kind": dict(sorted(kinds.items()))}
        run.finished_at = datetime.now(timezone.utc)
        db.commit()
        if sev[CRITICAL]:
            # The alert: the probe turns data_integrity DOWN; the log line pages via the log pipeline.
            logger.error("EOD verification %s: %d critical issues (run %s): %s", session.isoformat(),
                         sev[CRITICAL], run_id, dict(kinds))
        return {"run_id": run_id, "session_date": session.isoformat(), "status": run.status, "counts": run.counts}
    except Exception as e:
        logger.exception("EOD verification run %s crashed", run_id)
        db.rollback()
        run = db.get(EodVerificationRun, run_id)
        if run is not None:
            run.status = RUN_FAILED
            run.finished_at = datetime.now(timezone.utc)
            run.counts = {"error": f"{type(e).__name__}: {str(e)[:300]}"}
            db.commit()
        return {"run_id": run_id, "session_date": session.isoformat(), "status": RUN_FAILED}


def run_verification_sync(db, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Scheduler entry point (APScheduler thread). No-op on holidays/weekends."""
    return run_verification(db, now=now)


# ── read side (admin API + status probe) ─────────────────────────────────────

def _iso(dt) -> Optional[str]:
    if dt is None:
        return None
    if isinstance(dt, datetime) and dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def run_dict(r: EodVerificationRun) -> Dict[str, Any]:
    return {"id": r.id, "session_date": r.session_date.isoformat() if r.session_date else None,
            "started_at": _iso(r.started_at), "finished_at": _iso(r.finished_at), "status": r.status,
            "counts": r.counts or {}}


def issue_dict(i: EodVerificationIssue) -> Dict[str, Any]:
    return {"id": i.id, "run_id": i.run_id, "severity": i.severity, "kind": i.kind, "ticker": i.ticker,
            "portfolio_id": i.portfolio_id, "expected": i.expected, "actual": i.actual, "detail": i.detail}




def admin_view(db, *, run_id: Optional[int] = None, severity: Optional[str] = None,
               page: int = 1, page_size: int = 50, runs_limit: int = 14) -> Dict[str, Any]:
    from sqlalchemy import case

    runs = (db.query(EodVerificationRun).order_by(EodVerificationRun.started_at.desc(),
                                                  EodVerificationRun.id.desc()).limit(runs_limit).all())
    selected = None
    if run_id is not None:
        selected = db.get(EodVerificationRun, run_id)
    elif runs:
        selected = runs[0]
    out: Dict[str, Any] = {"runs": [run_dict(r) for r in runs], "run": run_dict(selected) if selected else None,
                           "issues": [], "total": 0, "page": page, "page_size": page_size}
    if selected is None:
        return out
    q = db.query(EodVerificationIssue).filter(EodVerificationIssue.run_id == selected.id)
    if severity:
        q = q.filter(EodVerificationIssue.severity == severity)
    out["total"] = q.count()
    order = case({CRITICAL: 0, WARNING: 1}, value=EodVerificationIssue.severity, else_=2)
    rows = q.order_by(order, EodVerificationIssue.kind, EodVerificationIssue.id).offset((page - 1) * page_size) \
        .limit(page_size).all()
    out["issues"] = [issue_dict(i) for i in rows]
    return out


def latest_finished_run(db) -> Optional[EodVerificationRun]:
    return (db.query(EodVerificationRun).filter(EodVerificationRun.status != RUN_RUNNING)
            .order_by(EodVerificationRun.started_at.desc(), EodVerificationRun.id.desc()).first())


def stale_after(session: date) -> datetime:
    """A run for ``session`` is stale once one more trading day has closed
    (16:00 ET, the job runs well after even an early close) plus 3 hours."""
    nxt = next_trading_day(session)
    close = datetime.combine(nxt, mc.CLOSE, tzinfo=mc.ET)
    return (close + timedelta(hours=3)).astimezone(timezone.utc)
