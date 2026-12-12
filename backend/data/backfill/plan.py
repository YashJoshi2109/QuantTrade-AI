"""The persisted work plan: add units, claim them, record outcomes, pause.

State machine of a unit (``data.backfill.models``):

    pending ──claim──> in_flight ──> done
       ^                  │  ├─────> retry    (failed or unresolved; waits for next_attempt_not_before)
       │                  │  ├─────> blocked  (refused by a rule; re-checked later)
       │                  │  └─────> parked   (bound exhausted, or needs a person)
       └── lease expired ─┘   (a crashed worker; counted as a failed attempt)

    retry, blocked ──claim (when due)──> in_flight
    parked ──retry_parked (a person)──> pending

* ``add_units`` is idempotent: a unit whose ``unit_key`` exists is left alone.
* ``claim`` moves a unit to ``in_flight`` with a compare-and-set UPDATE
  (``WHERE id = ? AND state = <the state it was read in>``) and commits, so a
  claim is short and two workers cannot hold the same unit.
* ``finish`` records the outcome on the unit and appends one row to the
  attempt log. It does not commit: the caller commits it together with the
  data the unit wrote, so a crash leaves either both or neither.
* A unit left ``in_flight`` by a crash is found by its expired lease
  (``reclaim_expired``) and made eligible again.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from sqlalchemy import func, or_, update
from sqlalchemy.orm import Session

from data.backfill.models import (BLOCKED, DONE, ELIGIBLE_STATES, IN_FLIGHT, OUTSTANDING_STATES, PARKED, PENDING,
                                  RETRY, STATES, BackfillAttempt, BackfillControl, BackfillUnit, utcnow_naive)
from data.research_db.guard import require_research_bind

PAUSE_KEY = "pause"
CRASHED = "crashed_in_flight"


@dataclass(frozen=True)
class UnitSpec:
    stage: str
    unit_key: str
    source: str
    payload: Dict[str, Any] = field(default_factory=dict)
    security_id: Optional[str] = None
    group_key: Optional[str] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None


@dataclass
class Result:
    """Outcome of one attempt of one unit, decided by a stage."""
    state: str                              # done | retry | blocked | parked | pending (released, no attempt)
    outcome: str
    detail: str = ""
    evidence: Dict[str, Any] = field(default_factory=dict)
    calls: int = 0
    rows_written: int = 0
    unresolved: bool = False                # retry only: an empty answer, counted against the empty bound
    retry_after_s: Optional[float] = None   # retry only: the server's own number, when it gave one


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


class PlanStore:
    def __init__(self, session: Session, plan_id: str) -> None:
        require_research_bind(session)       # never the production database
        self.session = session
        self.plan_id = plan_id

    # ------------------------------------------------------------------ units

    def _q(self, stage: Optional[str] = None):
        q = self.session.query(BackfillUnit).filter(BackfillUnit.plan_id == self.plan_id)
        return q.filter(BackfillUnit.stage == stage) if stage else q

    def add_units(self, specs: Iterable[UnitSpec]) -> int:
        """Insert the units that are not in the plan yet. Returns how many were added."""
        specs = list(specs)
        if not specs:
            return 0
        existing = {k for (k,) in self.session.query(BackfillUnit.unit_key).filter(
            BackfillUnit.plan_id == self.plan_id, BackfillUnit.stage.in_({s.stage for s in specs}))}
        added, now = 0, utcnow_naive()
        for s in specs:
            if s.unit_key in existing:
                continue
            existing.add(s.unit_key)
            self.session.add(BackfillUnit(
                plan_id=self.plan_id, stage=s.stage, unit_key=s.unit_key, source=s.source,
                security_id=s.security_id, group_key=s.group_key, payload=_json(s.payload),
                start_date=s.start_date, end_date=s.end_date, state=PENDING, created_at=now, updated_at=now))
            added += 1
        self.session.flush()
        return added

    def refresh_decisions(self, specs: Iterable[UnitSpec], reopen_outcomes: Sequence[str] = (),
                          reopen_if: Optional[Callable[[UnitSpec], bool]] = None) -> int:
        """Bring the payload of existing units up to date with ``specs`` where the payload is a
        decision taken at plan time that newer evidence may change (the request symbol of a
        raw-bars unit). Only units that have sent nothing are touched: ``pending`` ones, and
        ``parked`` ones whose last outcome is in ``reopen_outcomes`` (those go back to pending,
        with the change in the attempt log). A unit that ran, is in flight or is waiting to
        retry keeps the payload it was attempted with. Returns how many units changed."""
        by_key = {s.unit_key: s for s in specs}
        if not by_key:
            return 0
        stages = {s.stage for s in by_key.values()}
        q = self.session.query(BackfillUnit).filter(
            BackfillUnit.plan_id == self.plan_id, BackfillUnit.stage.in_(stages),
            or_(BackfillUnit.state == PENDING,
                (BackfillUnit.state == PARKED) & BackfillUnit.last_outcome.in_(list(reopen_outcomes) or [""])))
        now, n = utcnow_naive(), 0
        for u in q.all():
            s = by_key.get(u.unit_key)
            if s is None or (u.state == PARKED and reopen_if is not None and not reopen_if(s)):
                continue
            payload = _json(s.payload)
            if payload == (u.payload or "{}") and s.group_key == u.group_key:
                continue
            was = u.state
            u.payload, u.group_key, u.updated_at = payload, s.group_key, now
            if was == PARKED:
                u.state, u.attempts, u.unresolved_attempts = PENDING, 0, 0
                u.next_attempt_not_before, u.finished_at = None, None
                self.session.add(BackfillAttempt(unit_id=u.id, plan_id=self.plan_id, stage=u.stage, finished_at=now,
                                                 outcome="replanned", state_after=PENDING,
                                                 detail=f"was parked as {u.last_outcome}; the plan's decision "
                                                        "changed with newer evidence"))
            n += 1
        self.session.flush()
        return n

    def units(self, stage: Optional[str] = None, state: Optional[str] = None) -> List[BackfillUnit]:
        q = self._q(stage)
        if state:
            q = q.filter(BackfillUnit.state == state)
        return q.order_by(BackfillUnit.id).all()

    def count(self, stage: str, states: Sequence[str]) -> int:
        return int(self._q(stage).filter(BackfillUnit.state.in_(list(states)))
                   .with_entities(func.count(BackfillUnit.id)).scalar() or 0)

    def outstanding(self, stage: str) -> int:
        return self.count(stage, OUTSTANDING_STATES)

    # ------------------------------------------------------------------ claim

    def reclaim_expired(self, now: datetime, *, everything: bool = False, max_attempts: int = 5) -> int:
        """Make crashed in-flight units eligible again. ``everything=True`` takes
        every in-flight unit whatever its lease (only when no other worker runs).

        A crash is a failed attempt: a unit that takes the worker down
        ``max_attempts`` times is parked instead of looping for ever."""
        q = self._q().filter(BackfillUnit.state == IN_FLIGHT)
        if not everything:
            q = q.filter(or_(BackfillUnit.lease_expires_at.is_(None), BackfillUnit.lease_expires_at < now))
        n = 0
        for u in q.all():
            u.attempts = (u.attempts or 0) + 1
            after = PARKED if u.attempts >= max_attempts else PENDING
            detail = (f"in flight under {u.lease_owner or 'unknown worker'} (lease until {u.lease_expires_at}); "
                      "the worker stopped without recording an outcome")
            if after == PARKED:
                detail = f"parked after {u.attempts} failed attempts; last: " + detail
            u.state, u.last_outcome, u.last_detail = after, CRASHED, detail
            u.lease_owner, u.lease_expires_at, u.updated_at = None, None, now
            u.finished_at = now if after == PARKED else None
            self.session.add(BackfillAttempt(unit_id=u.id, plan_id=self.plan_id, stage=u.stage, finished_at=now,
                                             outcome=CRASHED, state_after=after, detail=detail))
            n += 1
        self.session.commit()
        return n

    def claim(self, stage: str, limit: int, now: datetime, *, owner: str, lease_s: int) -> List[BackfillUnit]:
        """Up to ``limit`` due units of one stage, moved to in_flight and committed.

        The first due unit decides the batch: only units with the same
        ``group_key`` join it (units without a group key are claimed alone)."""
        due = or_(BackfillUnit.next_attempt_not_before.is_(None), BackfillUnit.next_attempt_not_before <= now)
        base = self._q(stage).filter(BackfillUnit.state.in_(ELIGIBLE_STATES), due)
        first = base.order_by(BackfillUnit.id).first()
        if first is None:
            self.session.rollback()
            return []
        candidates = [first]
        if first.group_key is not None and limit > 1:
            candidates += (base.filter(BackfillUnit.group_key == first.group_key, BackfillUnit.id != first.id)
                           .order_by(BackfillUnit.id).limit(limit - 1).all())
        claimed: List[BackfillUnit] = []
        expires = now + timedelta(seconds=lease_s)
        for u in candidates:
            res = self.session.execute(
                update(BackfillUnit)
                .where(BackfillUnit.id == u.id, BackfillUnit.state == u.state)
                .values(state=IN_FLIGHT, lease_owner=owner, lease_expires_at=expires, updated_at=now)
                .execution_options(synchronize_session=False))
            if res.rowcount == 1:
                claimed.append(u)
        self.session.commit()
        for u in claimed:
            self.session.refresh(u)
        return claimed

    # ------------------------------------------------------------------ outcome

    def finish(self, unit: BackfillUnit, result: Result, now: datetime, *, next_attempt: Optional[datetime] = None,
               worker: str = "") -> None:
        if result.state not in STATES or result.state == IN_FLIGHT:
            raise ValueError(f"a unit cannot finish in state {result.state!r}")
        unit.state = result.state
        unit.last_outcome, unit.last_detail = result.outcome, (result.detail or "")[:4000]
        unit.evidence = _json(result.evidence)
        unit.calls = (unit.calls or 0) + result.calls
        unit.rows_written = (unit.rows_written or 0) + result.rows_written
        unit.next_attempt_not_before = next_attempt if result.state in (RETRY, BLOCKED) else None
        unit.lease_owner, unit.lease_expires_at, unit.updated_at = None, None, now
        unit.finished_at = now if result.state in (DONE, PARKED) else None
        self.session.add(BackfillAttempt(
            unit_id=unit.id, plan_id=self.plan_id, stage=unit.stage, finished_at=now, outcome=result.outcome,
            state_after=result.state, detail=unit.last_detail, evidence=unit.evidence, calls=result.calls,
            rows_written=result.rows_written, worker=worker))
        self.session.flush()

    def retry_parked(self, stage: Optional[str] = None, outcome: Optional[str] = None) -> int:
        """A person's decision: give parked units a fresh set of attempts."""
        q = self._q(stage).filter(BackfillUnit.state == PARKED)
        if outcome:
            q = q.filter(BackfillUnit.last_outcome == outcome)
        now, n = utcnow_naive(), 0
        for u in q.all():
            u.state, u.attempts, u.unresolved_attempts = PENDING, 0, 0
            u.next_attempt_not_before, u.finished_at, u.updated_at = None, None, now
            self.session.add(BackfillAttempt(unit_id=u.id, plan_id=self.plan_id, stage=u.stage, finished_at=now,
                                             outcome="unparked", state_after=PENDING,
                                             detail=f"was parked as {u.last_outcome}"))
            n += 1
        self.session.commit()
        return n

    def reopen(self, stage: str) -> int:
        """A person's decision: make the finished units of ``stage`` pending again.

        For a stage whose product lives on the worker's disk (the 13(f) lists and
        the OpenFIGI answers) when the plan moves to another machine. Redoing a
        unit is idempotent: a stored list or an answered CUSIP is not fetched again
        when its file is present, and is fetched again when it is not."""
        q = self._q(stage).filter(BackfillUnit.state == DONE)
        now, n = utcnow_naive(), 0
        for u in q.all():
            u.state, u.next_attempt_not_before, u.finished_at, u.updated_at = PENDING, None, None, now
            self.session.add(BackfillAttempt(unit_id=u.id, plan_id=self.plan_id, stage=u.stage, finished_at=now,
                                             outcome="reopened", state_after=PENDING,
                                             detail=f"was done as {u.last_outcome}"))
            n += 1
        self.session.commit()
        return n

    # ------------------------------------------------------------------ control

    def get_control(self, key: str) -> Optional[str]:
        row = self.session.get(BackfillControl, key)
        return row.value if row is not None else None

    def set_control(self, key: str, value: str, reason: str = "") -> None:
        row = self.session.get(BackfillControl, key)
        if row is None:
            self.session.add(BackfillControl(key=key, value=value, reason=reason, updated_at=utcnow_naive()))
        else:
            row.value, row.reason, row.updated_at = value, reason, utcnow_naive()
        self.session.flush()

    def pause(self, reason: str = "") -> None:
        self.set_control(PAUSE_KEY, "1", reason)
        self.session.commit()

    def resume(self) -> None:
        self.set_control(PAUSE_KEY, "0", "")
        self.session.commit()

    def pause_reason(self, pause_file: str = "") -> Optional[str]:
        """Why the job must not start another unit, or None. Reads the database row fresh."""
        if pause_file and os.path.exists(pause_file):
            return f"pause file {pause_file} exists"
        # A column query is always sent to the database (the identity map is not consulted).
        row = (self.session.query(BackfillControl.value, BackfillControl.reason)
               .filter(BackfillControl.key == PAUSE_KEY).first())
        if row is not None and row[0] == "1":
            return f"paused in the research database ({row[1] or 'no reason given'})"
        return None
