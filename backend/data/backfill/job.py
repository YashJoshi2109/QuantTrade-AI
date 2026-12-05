"""The backfill runner: stages in order, units one batch at a time.

For each stage, in dependency order:

1. ``prerequisite``: if the stage before has not produced what this one
   needs, the stage is refused with the message and the run goes on to report
   the same for the later stages. Nothing is fetched.
2. ``plan``: the stage's units are added to the persisted plan (idempotent).
3. Loop: check the stop and pause switches, re-open crashed in-flight units,
   claim a batch (committed), execute it, and for every unit commit its data
   together with its outcome, then sleep the write pause.

Stopping and resuming
---------------------
* SIGINT / SIGTERM, the pause row in the research database
  (``python -m data.backfill pause``) or the pause file are checked between
  batches: the job finishes the batch it holds and exits cleanly.
* A killed process leaves its batch ``in_flight``. Its lease expires after
  ``lease_seconds`` and the next run re-opens it (``--reclaim-in-flight``
  re-opens it at once when you know no other worker is alive). Redoing a unit
  is safe: every write underneath is idempotent (same bar values are a no-op,
  same mapping is unchanged, same action is unchanged).
* A plan whose units are all done or parked runs to the end without a vendor
  request and without a write.

Outcomes
--------
A stage returns ``retry`` with ``unresolved=True`` for an empty answer
(``empty_200``): that is "no information", not "no data". It is asked again
after ``empty_retry_hours``, at most ``max_empty_attempts`` times, and then
parked with its evidence. Failures (error, rate limit, an exception in the
stage, a crash) are retried with exponential backoff, at most ``max_attempts``
times, then parked. A rename-blocked unit is neither: it waits and is
re-checked, and the run moves on. Parked units stay in the plan and in the
status report until a person runs ``retry-parked``.

An exception from a stage never ends the run: the transaction is rolled back
and every unit of the batch is recorded as an ``error`` attempt.
"""
from __future__ import annotations

import logging
import os
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Optional, Sequence

from data.backfill.config import BackfillConfig
from data.backfill.models import BLOCKED, PARKED, PENDING, RETRY, BackfillUnit, utcnow_naive
from data.backfill.plan import PlanStore, Result
from data.backfill.stages import STAGE_ORDER, Stage

log = logging.getLogger(__name__)
MAX_BACKOFF = timedelta(hours=6)


@dataclass
class RunReport:
    plan_id: str
    stopped: str = "complete"                 # complete | paused | stop_requested | max_units | max_seconds
    stop_detail: str = ""
    refused: Dict[str, str] = field(default_factory=dict)       # stage -> prerequisite message
    planned: Dict[str, int] = field(default_factory=dict)       # stage -> units added by this run
    outcomes: Dict[str, Dict[str, int]] = field(default_factory=dict)   # stage -> outcome -> units
    units_attempted: int = 0
    calls: int = 0
    rows_written: int = 0
    reclaimed: int = 0

    def to_dict(self) -> dict:
        return dict(self.__dict__)


class BackfillJob:
    def __init__(self, session_factory: Callable[[], Any], cfg: BackfillConfig, stages: Dict[str, Stage], *,
                 now: Callable[[], datetime] = utcnow_naive, sleep: Callable[[float], None] = time.sleep,
                 owner: Optional[str] = None) -> None:
        self.session_factory = session_factory
        self.cfg = cfg
        self.stages = stages
        self._now = now
        self._sleep = sleep
        self.owner = owner or f"{socket.gethostname()}:{os.getpid()}"
        self._stop = False

    def request_stop(self, *_args: Any) -> None:
        """Signal handler: finish the batch in hand, then exit."""
        self._stop = True

    # ------------------------------------------------------------------

    def _halt(self, plan: PlanStore, report: RunReport, started: float, max_units: Optional[int],
              max_seconds: Optional[float]) -> bool:
        if self._stop:
            report.stopped, report.stop_detail = "stop_requested", "a stop signal was received"
        elif max_units is not None and report.units_attempted >= max_units:
            report.stopped, report.stop_detail = "max_units", f"--max-units {max_units} reached"
        elif max_seconds is not None and time.monotonic() - started >= max_seconds:
            report.stopped, report.stop_detail = "max_seconds", "the time budget of this run is used up"
        else:
            why = plan.pause_reason(self.cfg.pause_file)
            if why is None:
                return False
            report.stopped, report.stop_detail = "paused", why
        return True

    def _next_attempt(self, unit: BackfillUnit, result: Result, now: datetime) -> Optional[datetime]:
        """Apply the retry bounds to ``result`` (may turn a retry into parked)."""
        cfg = self.cfg
        if result.state == BLOCKED:
            return now + timedelta(hours=cfg.blocked_recheck_hours)
        if result.state != RETRY:
            return None
        if result.unresolved:
            unit.unresolved_attempts = (unit.unresolved_attempts or 0) + 1
            if unit.unresolved_attempts >= cfg.max_empty_attempts:
                result.state = PARKED
                result.detail = (f"parked after {unit.unresolved_attempts} empty answers; this is unresolved, "
                                 f"not evidence that there is no data. Last: {result.detail}")
                return None
            return now + timedelta(hours=cfg.empty_retry_hours)
        unit.attempts = (unit.attempts or 0) + 1
        if unit.attempts >= cfg.max_attempts:
            result.state = PARKED
            result.detail = f"parked after {unit.attempts} failed attempts. Last: {result.detail}"
            return None
        delay = min(MAX_BACKOFF, timedelta(minutes=cfg.retry_base_minutes) * (2 ** (unit.attempts - 1)))
        if result.retry_after_s:
            delay = max(delay, timedelta(seconds=result.retry_after_s))
        return now + delay

    def _record(self, plan: PlanStore, report: RunReport, unit: BackfillUnit, result: Result) -> None:
        now = self._now()
        nxt = self._next_attempt(unit, result, now)
        plan.finish(unit, result, now, next_attempt=nxt, worker=self.owner)
        plan.session.commit()
        if result.state != PENDING:
            report.units_attempted += 1
        report.calls += result.calls
        report.rows_written += result.rows_written
        by = report.outcomes.setdefault(unit.stage, {})
        key = result.outcome if result.state != PARKED else f"parked:{result.outcome}"
        by[key] = by.get(key, 0) + 1
        log.info("backfill %s %s: %s -> %s %s", unit.stage, unit.unit_key, result.outcome, result.state,
                 (result.detail or "")[:200])
        if result.rows_written and self.cfg.write_pause_ms > 0:
            self._sleep(self.cfg.write_pause_ms / 1000.0)

    def run(self, stages: Optional[Sequence[str]] = None, *, max_units: Optional[int] = None,
            max_seconds: Optional[float] = None, reclaim_in_flight: bool = False) -> RunReport:
        report = RunReport(self.cfg.plan_id)
        wanted = [s for s in STAGE_ORDER if s in self.stages and (not stages or s in stages)]
        started = time.monotonic()
        session = self.session_factory()
        try:
            plan = PlanStore(session, self.cfg.plan_id)
            report.reclaimed = plan.reclaim_expired(self._now(), everything=reclaim_in_flight,
                                                    max_attempts=self.cfg.max_attempts)
            for name in wanted:
                stage = self.stages[name]
                if self._halt(plan, report, started, max_units, max_seconds):
                    break
                refusal = stage.prerequisite(session, plan)
                session.rollback()
                if refusal:
                    report.refused[name] = refusal
                    log.warning("backfill: %s", refusal)
                    continue
                report.planned[name] = plan.add_units(stage.plan(session, plan))
                session.commit()
                halted = False
                while True:
                    if self._halt(plan, report, started, max_units, max_seconds):
                        halted = True
                        break
                    report.reclaimed += plan.reclaim_expired(self._now(), max_attempts=self.cfg.max_attempts)
                    units = plan.claim(name, stage.batch_size, self._now(), owner=self.owner,
                                       lease_s=self.cfg.lease_seconds)
                    if not units:
                        break
                    open_ids = {u.id for u in units}
                    try:
                        for unit, result in stage.execute(session, units):
                            self._record(plan, report, unit, result)
                            open_ids.discard(unit.id)
                    except Exception as e:  # noqa: BLE001 - one bad batch must not end the run
                        session.rollback()
                        log.exception("backfill %s: batch failed", name)
                        detail = f"{type(e).__name__}: {e}"[:1000]
                        for unit in units:
                            if unit.id in open_ids:
                                session.refresh(unit)
                                self._record(plan, report, unit, Result(RETRY, "error", detail))
                                open_ids.discard(unit.id)
                    for unit in units:          # a stage that yielded nothing for a unit: an error, not silence
                        if unit.id in open_ids:
                            self._record(plan, report, unit,
                                         Result(RETRY, "error", "the stage returned no outcome for this unit"))
                if halted:
                    break
            return report
        finally:
            session.close()
