"""Ticker rename reconciliation: an explicit state machine.

    detected ──> PENDING ──> RECONCILING ──┬─ every check passes ──> VERIFIED     (atomic append)
                                 ^   │     ├─ a check fails ───────> QUARANTINED  (review required)
                                 │   └─────┴─ retry-eligible, within bounds ─> RECONCILING (wait)
                                 │                          bounds exhausted ─> QUARANTINED
                 QUARANTINED ── manual approval ──┘   (the same checks run again; nothing skips them)

A rename is ONE security changing its ticker. This module never creates or
merges a security ID and never edits a registry mapping.

States and what triggers each transition
----------------------------------------
* (none) -> PENDING            ``register`` / ``detect_from_registry`` / ``detect_from_vendor_events``
* PENDING -> RECONCILING       ``advance``: the first attempt starts
* RECONCILING -> RECONCILING   an attempt was retry-eligible and the bounds allow another one
* RECONCILING -> VERIFIED      every integrity check passed and both sides were appended
* RECONCILING -> QUARANTINED   a check failed, or the retry bounds are exhausted
* QUARANTINED -> RECONCILING   ``approve`` (who, why), which immediately runs the same attempt again

Nothing else is legal; VERIFIED is final. The state is the ``to_state`` of the
last audit event (the tables are append-only), not a column that is updated.

While a transition is not VERIFIED
----------------------------------
Ordinary ingest for that security is refused for any range that reaches the
effective date or later (``ingest_block_reason``). Ranges that end before the
effective date are unaffected. Ranges entirely after it are refused too: those
are exactly the bars this workflow has not yet tied to the security, and
letting ordinary ingest store them would bypass the checks.

What is fetched, and with which ``asof`` (measured 2026-12-03, feed sip)
------------------------------------------------------------------------
Alpaca's symbol mapping did not behave the same for both sides of a rename, so
each side has its own setting. FB->META, ANTM->ELV and SQ->XYZ were measured
with asof omitted (today), ``-`` (no mapping) and the day before the change:

* old side: OLD symbol, [window_start, effective), ``asof`` = the calendar day
  before the effective date. Data for all three pairs. (The old symbol AFTER
  the change is empty with asof omitted or ``-``, so the old symbol is only
  ever asked about its own period, as of its own last day.)
* new side: NEW symbol, [effective, window_end], ``asof="-"``. Data for all
  three pairs, and for ELV and XYZ ``-`` returns nothing before the change,
  i.e. only the bars the string itself carried. (The new symbol with asof
  pinned before the change is empty for ELV and XYZ before the change, so a
  pinned-before asof is not used on this side.)
* cross-check: NEW symbol over the OLD window with asof omitted. All three
  pairs returned the old alias's bars this way and their first-20-bar
  fingerprints matched. It is used only for the fingerprint check; nothing
  from it is stored.

Integrity checks (all four must pass; see each ``_check_*`` and ``alias_join``)
-----------------------------------------------------------------------------
identity, calendar, coverage, fingerprint. Each returns pass, fail or retry
with a reason and evidence. A check whose inputs are missing returns retry
when the missing fetch was empty_200, rate_limited or error, and fail when the
vendor said not_found. It never returns pass.

Retry bounds
------------
``RetryPolicy``: at most ``max_attempts`` attempts and ``max_elapsed`` since the
first attempt of the cycle, whichever comes first; the wait before the next
attempt doubles from ``base_delay`` up to ``max_delay`` and is stored on the
event as ``next_attempt_not_before``. Nothing sleeps: ``advance_due`` is called
again later and skips transitions that are not due. When a bound is hit the
transition is QUARANTINED. Approval starts a new cycle with the same bounds.

Atomicity
---------
One attempt is one SAVEPOINT: the state events, both sides' bars, the
fingerprint registration and any quarantined bars are written together or not
at all. If anything raises, the savepoint is rolled back and the error is
re-raised; the transition is exactly where it was.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from app.models.security_lifecycle import AliasQuarantinedBar, AliasTransition, AliasTransitionEvent
from app.models.security_master import SecurityIdentifierMapping, SecurityReviewFlag
from data.providers.outcome import FetchStatus
from data.security_master.alias_join import FAIL, PASS, RETRY, CheckResult, check_calendar, check_coverage
from data.security_master.corporate_actions import ActionType
from data.security_master.fingerprint import (FINGERPRINT_BARS, FingerprintOutcome, FingerprintStore,
                                              canonical_line, compare_fingerprints, compute_fingerprint)
from data.security_master.identifiers import IdentifierType, ValidationStatus
from data.security_master.raw_prices import RawBar, RawPriceStore, bars_from_frame, to_utc_naive
from data.security_master.registry import SecurityRegistry
from data.security_master.trading_calendar import TradingCalendar

log = logging.getLogger(__name__)

_ET = ZoneInfo("America/New_York")
FLAG_RENAME_NOT_RECONCILED = "rename_not_reconciled"
CHECK_NAMES = ("identity", "calendar", "coverage", "fingerprint")


class State(str, Enum):
    PENDING = "pending"
    RECONCILING = "reconciling"
    VERIFIED = "verified"
    QUARANTINED = "quarantined"


LEGAL_TRANSITIONS = frozenset({
    (None, State.PENDING),
    (State.PENDING, State.RECONCILING),
    (State.RECONCILING, State.RECONCILING),
    (State.RECONCILING, State.VERIFIED),
    (State.RECONCILING, State.QUARANTINED),
    (State.QUARANTINED, State.RECONCILING),
})


class IllegalTransition(RuntimeError):
    """A state change the state machine does not allow."""


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 6
    max_elapsed: timedelta = timedelta(hours=72)
    base_delay: timedelta = timedelta(hours=1)
    max_delay: timedelta = timedelta(hours=24)
    sessions_before: int = 30         # old-alias sessions fetched (the fingerprint needs 20)
    sessions_after: int = 30          # new-alias sessions fetched, as far as they are complete

    def delay_after(self, attempt: int) -> timedelta:
        return min(self.base_delay * (2 ** max(0, attempt - 1)), self.max_delay)


@dataclass
class Detection:
    registered: bool                  # a new PENDING transition was written
    transition_id: Optional[int]
    reason: str
    old_symbol: str = ""
    new_symbol: str = ""
    effective_date: Optional[date] = None


@dataclass
class Outcome:
    transition_id: int
    state: State
    changed: bool                     # this call wrote at least one event
    detail: str = ""
    attempt: int = 0
    checks: List[CheckResult] = field(default_factory=list)
    next_attempt_not_before: Optional[datetime] = None
    appended: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"transition_id": self.transition_id, "state": self.state.value, "changed": self.changed,
                "detail": self.detail, "attempt": self.attempt, "checks": [c.to_dict() for c in self.checks],
                "next_attempt_not_before": self.next_attempt_not_before.isoformat()
                if self.next_attempt_not_before else None, "appended": dict(self.appended)}


def lifecycle_tables_exist(session: Session) -> bool:
    return sa_inspect(session.connection()).has_table(AliasTransition.__tablename__)


def _last_event(session: Session, transition_id: int) -> Optional[AliasTransitionEvent]:
    return (session.query(AliasTransitionEvent).filter_by(transition_id=transition_id)
            .order_by(AliasTransitionEvent.seq.desc()).first())


def ingest_block_reason(session: Session, security_id: str, start: date, end: date) -> Optional[str]:
    """Why ordinary ingest of [start, end] for this security must be refused, or None.

    Refused when the security has a rename transition that is not VERIFIED and
    the range reaches its effective date (``end >= effective_date``). A range
    that ends before the effective date is not affected. With no lifecycle
    tables there can be no transition, so nothing is blocked."""
    if not lifecycle_tables_exist(session):
        return None
    for t in session.query(AliasTransition).filter_by(security_id=security_id).all():
        last = _last_event(session, t.id)
        state = last.to_state if last is not None else State.PENDING.value
        if state != State.VERIFIED.value and end >= t.effective_date:
            where = "crosses" if start < t.effective_date else "lies after"
            return (f"security {security_id} has an unverified ticker transition {t.old_symbol}->{t.new_symbol} "
                    f"effective {t.effective_date} (state {state}); the range {start}..{end} {where} it. "
                    "Reconcile the transition first; ranges ending before the effective date are not blocked")
    return None


class AliasReconciler:
    """The workflow. ``provider`` is an ``AlpacaRawProvider`` (or anything with
    ``fetch_raw(symbol, start, end, asof=...)``, ``source_id`` and ``price_basis``)."""

    def __init__(self, session: Session, provider, *, calendar: Optional[TradingCalendar] = None,
                 policy: Optional[RetryPolicy] = None, now: Optional[Callable[[], datetime]] = None) -> None:
        if getattr(provider, "price_basis", None) != "raw":
            raise ValueError("rename reconciliation needs a provider whose price_basis is 'raw'")
        self.session = session
        self.provider = provider
        self.calendar = calendar or TradingCalendar()
        self.policy = policy or RetryPolicy()
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.registry = SecurityRegistry(session)
        self.store = RawPriceStore(session)
        self.fingerprints = FingerprintStore(session)

    def now(self) -> datetime:
        return to_utc_naive(self._now())

    # ------------------------------------------------------------------ audit

    def state(self, transition_id: int) -> State:
        last = _last_event(self.session, transition_id)
        if last is None:
            raise KeyError(f"unknown transition {transition_id}")
        return State(last.to_state)

    def history(self, transition_id: int) -> List[AliasTransitionEvent]:
        return (self.session.query(AliasTransitionEvent).filter_by(transition_id=transition_id)
                .order_by(AliasTransitionEvent.seq).all())

    def _event(self, transition_id: int, to_state: State, trigger: str, *, attempt: int = 0,
               cycle_started_at: Optional[datetime] = None, next_attempt_not_before: Optional[datetime] = None,
               checks: Optional[List[CheckResult]] = None, actor: Optional[str] = None,
               detail: str = "") -> AliasTransitionEvent:
        """Append one audit event. The only way a state changes; illegal moves raise."""
        last = _last_event(self.session, transition_id)
        from_state = State(last.to_state) if last is not None else None
        if (from_state, to_state) not in LEGAL_TRANSITIONS:
            raise IllegalTransition(
                f"transition {transition_id}: {from_state.value if from_state else 'unregistered'} -> "
                f"{to_state.value} is not allowed")
        ev = AliasTransitionEvent(
            transition_id=transition_id, seq=(last.seq + 1) if last is not None else 1,
            from_state=from_state.value if from_state else None, to_state=to_state.value, at=self.now(),
            trigger=trigger, attempt=attempt, cycle_started_at=cycle_started_at,
            next_attempt_not_before=next_attempt_not_before,
            checks=json.dumps([c.to_dict() for c in checks]) if checks is not None else None,
            actor=actor, detail=detail or None)
        self.session.add(ev)
        self.session.flush()
        return ev

    # -------------------------------------------------------------- detection

    def _resolve_alias(self, symbol: str, on: date) -> Tuple[Optional[str], str]:
        r = self.registry.resolve(IdentifierType.TICKER, symbol, on)
        return (r.security_id, "") if r.resolved else (None, f"{symbol} on {on}: {r.outcome.value} "
                                                             f"({r.reason_code})")

    def canonical_security(self, old_symbol: str, new_symbol: str, effective: date) -> Tuple[Optional[str], str]:
        """The one security both aliases mean, or (None, why not).

        The old alias is resolved on the session before ``effective`` and the
        new alias on ``effective``, through validated registry mappings only.
        Different IDs (a reused ticker), no ID or an ambiguous answer is not a
        rename."""
        old_id, why_old = self._resolve_alias(old_symbol, self.calendar.prev_session(effective))
        new_id, why_new = self._resolve_alias(new_symbol, effective)
        if old_id is None or new_id is None:
            return None, "alias not resolved to one security: " + "; ".join(w for w in (why_old, why_new) if w)
        if old_id != new_id:
            return None, (f"{old_symbol} is {old_id} and {new_symbol} is {new_id}: two securities, "
                          "so this is ticker reuse or a different event, not a rename")
        return old_id, ""

    def register(self, security_id: str, old_symbol: str, new_symbol: str, effective_date: date, *,
                 detected_by: str, detail: str = "") -> Detection:
        """Register a transition as PENDING. Idempotent on (security, old, new, effective).

        Refused (nothing written but a review flag) unless both aliases resolve
        to ``security_id`` through the registry on their own dates."""
        old, new = old_symbol.strip().upper(), new_symbol.strip().upper()
        effective = self.calendar.on_or_after(effective_date)
        base = dict(old_symbol=old, new_symbol=new, effective_date=effective)
        if old == new:
            return Detection(False, None, "old and new symbol are the same", **base)
        canonical, why = self.canonical_security(old, new, effective)
        if canonical is None or canonical != security_id:
            why = why or f"aliases resolve to {canonical}, not to {security_id}"
            self._flag(security_id if self.registry.exists(security_id or "") else None,
                       f"{old}->{new} effective {effective} not registered as a rename: {why}", detected_by)
            return Detection(False, None, why, **base)
        key = f"{security_id}|{old}|{new}|{effective.isoformat()}"
        existing = self.session.query(AliasTransition).filter_by(transition_key=key).first()
        if existing is not None:
            return Detection(False, existing.id, "already registered", **base)
        t = AliasTransition(security_id=security_id, old_symbol=old, new_symbol=new, effective_date=effective,
                            transition_key=key, detected_by=detected_by, detail=detail or None,
                            created_at=self.now())
        self.session.add(t)
        self.session.flush()
        self._event(t.id, State.PENDING, f"detected:{detected_by}", detail=detail)
        return Detection(True, t.id, "registered", **base)

    def _flag(self, security_id: Optional[str], detail: str, source: str) -> None:
        """One review flag per distinct reason, so detecting twice does not pile them up."""
        exists = (self.session.query(SecurityReviewFlag)
                  .filter_by(kind=FLAG_RENAME_NOT_RECONCILED, detail=detail).first())
        if exists is None:
            self.session.add(SecurityReviewFlag(security_id=security_id, kind=FLAG_RENAME_NOT_RECONCILED,
                                                detail=detail, source=source))
            self.session.flush()

    def detect_from_registry(self, security_id: Optional[str] = None) -> List[Detection]:
        """(a) A security whose validated ticker mappings change symbol with adjoining validity.

        Adjoining: mapping A ends (``valid_to``) and mapping B with another
        symbol starts (``valid_from``) after it with no trading session in
        between. The effective date is the first session on or after B's
        ``valid_from``."""
        q = self.session.query(SecurityIdentifierMapping.security_id).filter_by(id_type=IdentifierType.TICKER.value)
        ids = [security_id] if security_id else sorted({r[0] for r in q.distinct().all()})
        out: List[Detection] = []
        for sid in ids:
            tickers = [m for m in self.registry.mappings_for(sid)
                       if m.id_type is IdentifierType.TICKER and m.validation_status is ValidationStatus.VALIDATED]
            for a in tickers:
                for b in tickers:
                    if (a.value == b.value or a.valid_to is None or b.valid_from is None
                            or b.valid_from <= a.valid_to):
                        continue
                    if self.calendar.sessions(a.valid_to + timedelta(days=1), b.valid_from - timedelta(days=1)):
                        continue                         # a trading session lies between: not adjoining
                    out.append(self.register(sid, a.value, b.value, b.valid_from, detected_by="registry",
                                             detail=f"ticker mapping {a.value} ends {a.valid_to}, "
                                                    f"{b.value} starts {b.valid_from}"))
        return out

    def detect_from_vendor_events(self, actions: Iterable, *, source: str = "vendor_event") -> List[Detection]:
        """(b) Vendor name-change events (``MappedAction`` from ``alpaca_actions``).

        The event only proposes a rename. It is registered when the registry
        already maps both symbols to one security on the event's dates;
        otherwise nothing is registered and the reason goes on a review flag."""
        out: List[Detection] = []
        for item in actions:
            rec = getattr(item, "record", item)
            if rec.action_type is not ActionType.SYMBOL_CHANGE or not rec.old_symbol or not rec.new_symbol:
                continue
            old, new = rec.old_symbol.strip().upper(), rec.new_symbol.strip().upper()
            effective = self.calendar.on_or_after(rec.effective_date)
            canonical, why = self.canonical_security(old, new, effective)
            if canonical is None:
                self._flag(None, f"{old}->{new} effective {effective} not registered as a rename: {why}", source)
                out.append(Detection(False, None, why, old, new, effective))
                continue
            out.append(self.register(canonical, old, new, effective, detected_by=source,
                                     detail=f"{rec.source} {rec.action_key}"))
        return out

    # ---------------------------------------------------------------- advance

    def due(self) -> List[int]:
        """Transitions an ``advance`` would act on now: PENDING, or RECONCILING and past their wait."""
        now, out = self.now(), []
        for t in self.session.query(AliasTransition).order_by(AliasTransition.id).all():
            last = _last_event(self.session, t.id)
            if last is None:
                continue
            if last.to_state == State.PENDING.value or (
                    last.to_state == State.RECONCILING.value
                    and (last.next_attempt_not_before is None or last.next_attempt_not_before <= now)):
                out.append(t.id)
        return out

    def advance_due(self, *, limit: Optional[int] = None, commit: bool = False) -> List[Outcome]:
        """Resumable entry point a job could call later. It is not scheduled anywhere.

        Runs one attempt for each due transition and returns. ``commit=True``
        commits after each transition so one failure does not undo the others."""
        out: List[Outcome] = []
        for transition_id in self.due()[:limit]:
            out.append(self.advance(transition_id))
            if commit:
                self.session.commit()
        return out

    def advance(self, transition_id: int) -> Outcome:
        """Run one reconcile attempt if the transition is due. Never skips a check.

        VERIFIED: no-op. QUARANTINED: no-op (needs ``approve``). RECONCILING
        before ``next_attempt_not_before``: no-op."""
        t = self.session.get(AliasTransition, transition_id)
        if t is None:
            raise KeyError(f"unknown transition {transition_id}")
        last = _last_event(self.session, transition_id)
        state = State(last.to_state)
        if state is State.VERIFIED:
            return Outcome(transition_id, state, False, "already verified; nothing to do")
        if state is State.QUARANTINED:
            return Outcome(transition_id, state, False, "quarantined; a recorded approval is required")
        now = self.now()
        if state is State.RECONCILING and last.next_attempt_not_before and last.next_attempt_not_before > now:
            return Outcome(transition_id, state, False, "not due yet", attempt=last.attempt,
                           next_attempt_not_before=last.next_attempt_not_before)
        with self.session.begin_nested():
            if state is State.PENDING:
                last = self._event(transition_id, State.RECONCILING, "advance", attempt=0, cycle_started_at=now,
                                   next_attempt_not_before=now)
            return self._attempt(t, last)

    def approve(self, transition_id: int, *, approved_by: str, reason: str) -> Outcome:
        """Record a manual approval of a QUARANTINED transition and revalidate it.

        The approval is an audit event (who, when, why) that moves the
        transition back to RECONCILING; the full set of integrity checks then
        runs again through the same code as any other attempt. Approval does
        not release bars: only passing checks do. There is no argument that
        skips or overrides a check."""
        if not (approved_by or "").strip() or not (reason or "").strip():
            raise ValueError("approval needs who approved and why")
        if self.session.get(AliasTransition, transition_id) is None:
            raise KeyError(f"unknown transition {transition_id}")
        if self.state(transition_id) is not State.QUARANTINED:
            raise IllegalTransition(f"transition {transition_id} is {self.state(transition_id).value}; "
                                    "only a quarantined transition can be approved")
        with self.session.begin_nested():
            now = self.now()
            last = self._event(transition_id, State.RECONCILING, "manual_approval", attempt=0,
                               cycle_started_at=now, next_attempt_not_before=now, actor=approved_by.strip(),
                               detail=reason.strip())
            return self._attempt(self.session.get(AliasTransition, transition_id), last)

    # ---------------------------------------------------------------- attempt

    def window(self, effective: date) -> Tuple[date, date]:
        """(first old-alias session fetched, last new-alias session fetched): the
        policy's session counts, cut at the last completed session."""
        start = self.calendar.shift(effective, -self.policy.sessions_before)
        end = self.calendar.shift(effective, self.policy.sessions_after - 1)
        last_complete = self.calendar.prev_session(self._now().astimezone(_ET).date())
        return start, min(end, last_complete)

    def _attempt(self, t: AliasTransition, last: AliasTransitionEvent) -> Outcome:
        now = self.now()
        attempt = last.attempt + 1
        cycle_start = last.cycle_started_at or now
        checks, fetched = self.run_checks(t)

        if any(c.outcome == FAIL for c in checks):
            failed = [c.name for c in checks if c.outcome == FAIL]
            return self._quarantine(t, attempt, cycle_start, checks, fetched,
                                    f"integrity check(s) failed: {', '.join(failed)}", "checks_failed")
        if any(c.outcome != PASS for c in checks):
            waiting = [c.name for c in checks if c.outcome != PASS]
            elapsed = now - cycle_start
            if attempt >= self.policy.max_attempts or elapsed >= self.policy.max_elapsed:
                return self._quarantine(
                    t, attempt, cycle_start, checks, fetched,
                    f"retry bound exhausted after {attempt} attempt(s) and {elapsed}; still waiting on: "
                    f"{', '.join(waiting)}", "retry_bound_exhausted")
            not_before = now + self.policy.delay_after(attempt)
            self._event(t.id, State.RECONCILING, "retry_scheduled", attempt=attempt, cycle_started_at=cycle_start,
                        next_attempt_not_before=not_before, checks=checks,
                        detail=f"retry-eligible: {', '.join(waiting)}")
            return Outcome(t.id, State.RECONCILING, True, f"retry-eligible: {', '.join(waiting)}", attempt,
                           checks, not_before)

        # Every check passed: both sides and the state change go in together (the caller's SAVEPOINT).
        old, new = fetched["old"], fetched["new"]
        appended: Dict[str, int] = {}
        for side, fetch in (("old", old), ("new", new)):
            report = self.store.append_bars(t.security_id, fetch.source_id, _bars(fetch),
                                            price_basis=fetch.result.price_basis,
                                            recorded_at=fetch.result.fetched_at)
            appended[f"{side}_inserted"] = report.inserted
            appended[f"{side}_unchanged"] = report.unchanged
            appended[f"{side}_restated"] = report.restated
        if self.fingerprints.get(t.security_id, old.source_id) is None:
            self.fingerprints.verify_or_register(t.security_id, old.source_id, _bars(old))
        self._event(t.id, State.VERIFIED, "checks_passed", attempt=attempt, cycle_started_at=cycle_start,
                    checks=checks, detail=json.dumps(appended))
        return Outcome(t.id, State.VERIFIED, True, "all integrity checks passed; both sides appended", attempt,
                       checks, appended=appended)

    def _quarantine(self, t: AliasTransition, attempt: int, cycle_start: datetime, checks: List[CheckResult],
                    fetched: dict, detail: str, trigger: str) -> Outcome:
        ev = self._event(t.id, State.QUARANTINED, trigger, attempt=attempt, cycle_started_at=cycle_start,
                         checks=checks, detail=detail)
        for side in ("old", "new"):
            fetch = fetched.get(side)
            if fetch is None or not fetch.result.has_data:
                continue
            for b in _bars(fetch):
                self.session.add(AliasQuarantinedBar(
                    transition_id=t.id, event_seq=ev.seq, side=side, symbol=fetch.result.symbol, asof=fetch.asof,
                    source=fetch.source_id, bar_date=b.bar_date, open=b.open, high=b.high, low=b.low,
                    close=b.close, volume=b.volume, fetched_at=to_utc_naive(fetch.result.fetched_at)))
        self.session.flush()
        return Outcome(t.id, State.QUARANTINED, True, detail, attempt, checks)

    # ----------------------------------------------------------------- checks

    def fetch_sides(self, t: AliasTransition) -> dict:
        """The three fetches of one attempt (see the module docstring for the asof policy)."""
        start, end = self.window(t.effective_date)
        day_before = t.effective_date - timedelta(days=1)
        fetched = {"window": (start, end)}
        fetched["old"] = self.provider.fetch_raw(t.old_symbol, start.isoformat(), day_before.isoformat(),
                                                 asof=day_before.isoformat(), use_cache=False)
        fetched["cross"] = self.provider.fetch_raw(t.new_symbol, start.isoformat(), day_before.isoformat(),
                                                   asof=None, use_cache=False)
        if end >= t.effective_date:
            fetched["new"] = self.provider.fetch_raw(t.new_symbol, t.effective_date.isoformat(), end.isoformat(),
                                                     asof="-", use_cache=False)
        else:
            fetched["new"] = None                # the first new-alias session is not complete yet
        return fetched

    def run_checks(self, t: AliasTransition) -> Tuple[List[CheckResult], dict]:
        """Fetch both aliases and run every integrity check. Always all four, in a fixed order."""
        fetched = self.fetch_sides(t)
        checks = [self._check_identity(t, fetched), self._check_calendar(t, fetched),
                  self._check_coverage(t, fetched), self._check_fingerprint(t, fetched)]
        assert [c.name for c in checks] == list(CHECK_NAMES)
        return checks, fetched

    def _unavailable(self, name: str, fetched: dict, sides: Tuple[str, ...]) -> Optional[CheckResult]:
        """RETRY or FAIL when a fetch this check needs has no data; None when all are there."""
        for side in sides:
            fetch = fetched.get(side)
            if fetch is None:
                return CheckResult(name, RETRY, f"{side} side: its first session is not complete yet",
                                   {"side": side})
            res = fetch.result
            if res.has_data:
                continue
            ev = {"side": side, "symbol": res.symbol, "asof": fetch.asof, "fetch_status": res.status.value,
                  "http_status": res.http_status, "detail": res.detail[:200]}
            if res.status is FetchStatus.NOT_FOUND:
                return CheckResult(name, FAIL, f"{side} side: the vendor reports {res.symbol} as not found", ev)
            return CheckResult(name, RETRY, f"{side} side: {res.status.value} for {res.symbol} "
                                            f"(asof {fetch.asof}); not evaluated", ev)
        return None

    def _check_identity(self, t: AliasTransition, fetched: dict) -> CheckResult:
        """Both aliases mean this one security on their own dates, and the bars are theirs.

        Rule: the registry resolves ``old_symbol`` on the session before the
        effective date and ``new_symbol`` on the effective date to
        ``security_id`` (validated mappings, exactly one candidate each); and
        every fetched bar is keyed by the symbol that was requested and comes
        from the provider's own source."""
        canonical, why = self.canonical_security(t.old_symbol, t.new_symbol, t.effective_date)
        ev = {"security_id": t.security_id, "resolved": canonical}
        if canonical != t.security_id:
            return CheckResult("identity", FAIL, why or f"aliases resolve to {canonical}, not {t.security_id}", ev)
        missing = self._unavailable("identity", fetched, ("old", "new"))
        if missing is not None:
            return missing
        for side, want in (("old", t.old_symbol), ("new", t.new_symbol)):
            frame = fetched[side].result.bars
            symbols, sources = set(frame["symbol"]), set(frame["source"])
            if symbols != {want} or sources != {self.provider.source_id}:
                ev.update(side=side, symbols=sorted(symbols), sources=sorted(sources))
                return CheckResult("identity", FAIL, f"{side} side bars are keyed {sorted(symbols)} from "
                                                     f"{sorted(sources)}, expected {want}", ev)
        return CheckResult("identity", PASS, f"{t.old_symbol} and {t.new_symbol} both resolve to "
                                             f"{t.security_id}; bars are keyed by the requested symbols", ev)

    def _check_calendar(self, t: AliasTransition, fetched: dict) -> CheckResult:
        missing = self._unavailable("calendar", fetched, ("old", "new"))
        if missing is not None:
            return missing
        return check_calendar(_dates(fetched["old"]), _dates(fetched["new"]), t.effective_date, self.calendar)

    def _check_coverage(self, t: AliasTransition, fetched: dict) -> CheckResult:
        missing = self._unavailable("coverage", fetched, ("old", "new"))
        if missing is not None:
            return missing
        start, end = fetched["window"]
        return check_coverage(_dates(fetched["old"]), _dates(fetched["new"]), start, t.effective_date, end,
                              self.calendar)

    def _check_fingerprint(self, t: AliasTransition, fetched: dict) -> CheckResult:
        """The 20-raw-bar fingerprint corroborates that both aliases are this security.

        Rule 1 (cross-alias): the first 20 bars of the old window fetched under
        the OLD symbol and the same window fetched under the NEW symbol give
        the same ``qt-fp-v1`` digest. Fewer than 20 bars on either cannot be
        evaluated and fails. Rule 2 (stored): if the security already has a
        fingerprint for this source, every fingerprint bar that falls in the
        fetched old window must be identical to it."""
        name = "fingerprint"
        missing = self._unavailable(name, fetched, ("old", "cross"))
        if missing is not None:
            return missing
        old_bars, cross_bars = _bars(fetched["old"]), _bars(fetched["cross"])
        source = fetched["old"].source_id
        fp_old, fp_cross = compute_fingerprint(old_bars, source), compute_fingerprint(cross_bars, source)
        ev = {"old_symbol_bars": len(old_bars), "new_symbol_bars_for_old_window": len(cross_bars),
              "old_digest": fp_old.digest, "new_digest": fp_cross.digest}
        if not (fp_old.complete and fp_cross.complete):
            return CheckResult(name, FAIL, f"fewer than {FINGERPRINT_BARS} bars to fingerprint "
                                           f"({len(old_bars)} and {len(cross_bars)}); not evaluated", ev)
        cmp = compare_fingerprints(fp_old, fp_cross)
        ev["cross_alias"] = f"{cmp.outcome.value}: {cmp.reason}"
        if cmp.outcome is not FingerprintOutcome.MATCH:
            return CheckResult(name, FAIL, f"the old alias's bars and the same dates under the new alias "
                                           f"differ ({cmp.reason})", ev)
        stored = self.fingerprints.get(t.security_id, source)
        if stored is not None:
            by_date = {b.bar_date: canonical_line(b) for b in old_bars}
            lines = {date.fromisoformat(line.split("|", 1)[0]): line for line in stored.lines}
            shared = sorted(set(lines) & set(by_date))
            changed = [d for d in shared if lines[d] != by_date[d]]
            ev.update(stored_fingerprint_bars_in_window=len(shared), stored_bars_changed=len(changed))
            if changed:
                return CheckResult(name, FAIL, f"{len(changed)} bar(s) differ from the security's stored "
                                               f"fingerprint (first {changed[0]})", ev)
        return CheckResult(name, PASS, "identical first 20 raw bars under both aliases"
                           + ("" if stored is None else "; consistent with the stored fingerprint"), ev)


def _bars(fetch) -> List[RawBar]:
    return bars_from_frame(fetch.result.bars)[0] if fetch is not None and fetch.result.has_data else []


def _dates(fetch) -> List[date]:
    """Bar dates straight from the frame, duplicates kept (the coverage check must see them)."""
    if fetch is None or not fetch.result.has_data:
        return []
    return [d.date() for d in fetch.result.bars["date"]]

