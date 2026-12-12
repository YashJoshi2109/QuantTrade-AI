"""Progress report of a backfill plan. Read-only; plain text and JSON.

* per stage: units by state, and by last outcome
* throughput over the last hour, from the attempt log (units, vendor calls and
  rows per minute actually achieved)
* estimate: vendor calls still needed for the outstanding units of each stage
  and the time they take at the configured rate. An estimate from the plan and
  the documented limits, not a measurement; waiting units (retry, blocked) also
  need their not-before time to pass, which is not included
* parked units with their reasons (all of them in JSON, the first
  ``parked_limit`` in text). A parked unit is never dropped from the report
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Dict, List, Optional

from sqlalchemy import func

from data.backfill.config import BackfillConfig
from data.backfill.models import (BLOCKED, OUTSTANDING_STATES, PARKED, STATES, BackfillAttempt, BackfillUnit,
                                  utcnow_naive)
from data.backfill.plan import PlanStore
from data.backfill.stages import (ACTIONS, CIK_CANDIDATES, COVER_LINKS, DELISTING, FORM25_INDEX, FTD_TICKERS,
                                  OPENFIGI, RAW_BARS, RECONCILE, SEC_LISTS, SECTOR, STAGE_ORDER, Stage)

OPENFIGI_WINDOW_LIMITS = {False: 25, True: 250}     # requests per minute without / with a key
OPENFIGI_SAFETY = 0.8
SEC_REQUESTS_PER_MINUTE = 7 * 60


def _rate_per_minute(stage: str, cfg: BackfillConfig, openfigi_key: bool) -> Optional[float]:
    if stage in (RAW_BARS, ACTIONS, RECONCILE):
        return float(cfg.alpaca_effective_calls_per_minute)
    if stage == OPENFIGI:
        return OPENFIGI_WINDOW_LIMITS[openfigi_key] * OPENFIGI_SAFETY
    if stage in (SEC_LISTS, FTD_TICKERS, FORM25_INDEX, DELISTING, CIK_CANDIDATES, COVER_LINKS, SECTOR):
        return float(SEC_REQUESTS_PER_MINUTE)
    return None


def build_status(plan: PlanStore, cfg: BackfillConfig, stages: Dict[str, Stage], *,
                 now: Optional[datetime] = None, openfigi_key: bool = False) -> dict:
    session = plan.session
    now = now or utcnow_naive()
    counts: Dict[str, Dict[str, int]] = {s: {st: 0 for st in STATES} for s in STAGE_ORDER}
    for stage, state, n in (session.query(BackfillUnit.stage, BackfillUnit.state, func.count(BackfillUnit.id))
                            .filter(BackfillUnit.plan_id == plan.plan_id)
                            .group_by(BackfillUnit.stage, BackfillUnit.state)):
        counts.setdefault(stage, {st: 0 for st in STATES})[state] = int(n)
    outcomes: Dict[str, Dict[str, int]] = {}
    for stage, outcome, n in (session.query(BackfillUnit.stage, BackfillUnit.last_outcome, func.count(BackfillUnit.id))
                              .filter(BackfillUnit.plan_id == plan.plan_id, BackfillUnit.last_outcome.isnot(None))
                              .group_by(BackfillUnit.stage, BackfillUnit.last_outcome)):
        outcomes.setdefault(stage, {})[outcome] = int(n)

    since = now - timedelta(hours=1)
    recent = (session.query(func.count(BackfillAttempt.id), func.coalesce(func.sum(BackfillAttempt.calls), 0),
                            func.coalesce(func.sum(BackfillAttempt.rows_written), 0),
                            func.min(BackfillAttempt.finished_at), func.max(BackfillAttempt.finished_at))
              .filter(BackfillAttempt.plan_id == plan.plan_id, BackfillAttempt.finished_at >= since).one())
    span_min = ((recent[4] - recent[3]).total_seconds() / 60.0) if recent[0] and recent[3] and recent[4] else 0.0
    throughput = {"window": "last 60 minutes", "attempts": int(recent[0] or 0), "calls": int(recent[1] or 0),
                  "rows_written": int(recent[2] or 0), "active_minutes": round(span_min, 1),
                  "calls_per_minute": round(recent[1] / span_min, 1) if span_min > 0 else None,
                  "units_per_minute": round(recent[0] / span_min, 1) if span_min > 0 else None}

    per_stage: List[dict] = []
    total_calls, total_minutes = 0.0, 0.0
    for name in STAGE_ORDER:
        c = counts.get(name, {st: 0 for st in STATES})
        outstanding = sum(c[s] for s in OUTSTANDING_STATES) + c[BLOCKED]
        est_calls = stages[name].estimate_calls(outstanding) if name in stages and outstanding else 0.0
        rate = _rate_per_minute(name, cfg, openfigi_key)
        est_min = (est_calls / rate) if rate and est_calls else 0.0
        total_calls += est_calls
        total_minutes += est_min
        per_stage.append({"stage": name, "units": sum(c.values()), "states": c,
                          "outcomes": outcomes.get(name, {}), "outstanding": outstanding,
                          "estimated_remaining_calls": int(round(est_calls)),
                          "configured_calls_per_minute": rate,
                          "estimated_remaining_minutes": round(est_min, 1)})

    parked = [{"stage": u.stage, "unit_key": u.unit_key, "security_id": u.security_id, "outcome": u.last_outcome,
               "reason": u.last_detail, "attempts": u.attempts, "unresolved_attempts": u.unresolved_attempts,
               "evidence": u.evidence, "parked_at": u.finished_at.isoformat() if u.finished_at else None}
              for u in plan.units(state=PARKED)]
    return {
        "plan_id": plan.plan_id, "as_of_utc": now.isoformat(timespec="seconds"),
        "paused": plan.pause_reason(cfg.pause_file),
        "stages": per_stage, "throughput": throughput,
        "estimate": {"remaining_calls": int(round(total_calls)), "remaining_minutes": round(total_minutes, 1),
                     "basis": "plan size and configured rate limits; not a measurement"},
        "parked": parked, "parked_total": len(parked),
    }


def format_status(status: dict, *, parked_limit: int = 20) -> str:
    lines = [f"backfill plan {status['plan_id']!r} as of {status['as_of_utc']} UTC"]
    if status["paused"]:
        lines.append(f"PAUSED: {status['paused']}")
    header = f"  {'stage':<18}{'units':>8}" + "".join(f"{s:>10}" for s in STATES) + f"{'est.calls':>11}{'est.min':>9}"
    lines.append(header)
    for s in status["stages"]:
        lines.append(f"  {s['stage']:<18}{s['units']:>8}" + "".join(f"{s['states'][st]:>10}" for st in STATES)
                     + f"{s['estimated_remaining_calls']:>11}{s['estimated_remaining_minutes']:>9}")
    for s in status["stages"]:
        if s["outcomes"]:
            lines.append(f"  {s['stage']} outcomes: " + ", ".join(f"{k}={v}" for k, v in sorted(s["outcomes"].items())))
    t = status["throughput"]
    lines.append(f"throughput ({t['window']}): {t['attempts']} attempts, {t['calls']} calls, "
                 f"{t['rows_written']} rows; {t['calls_per_minute']} calls/min over {t['active_minutes']} min")
    e = status["estimate"]
    lines.append(f"estimated remaining: {e['remaining_calls']} calls, about {e['remaining_minutes']} minutes "
                 f"({e['basis']})")
    lines.append(f"parked units: {status['parked_total']}")
    for p in status["parked"][:parked_limit]:
        lines.append(f"  [{p['stage']}] {p['unit_key']} {p['outcome']}: {(p['reason'] or '')[:160]}")
    if status["parked_total"] > parked_limit:
        lines.append(f"  ... {status['parked_total'] - parked_limit} more (use --json for all)")
    return "\n".join(lines)
