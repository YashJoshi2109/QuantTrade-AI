"""Do two ticker aliases of one security join into one continuous raw series?

Pure functions over bar dates and a trading calendar: no database, no network.
Used by the rename reconciliation workflow (``alias_reconcile``) and by the
experiment runner (``data.experiments.alpaca_matrix``), so there is one
implementation of "the series is continuous across the rename".

A check returns PASS, FAIL or RETRY with a reason and the evidence it looked
at. RETRY means the inputs to decide are not there yet and may appear later
(the vendor's symbol mapping is documented as available the day after a
rename). A check that could not be evaluated is never a PASS.

``effective`` is the first trading session of the new alias.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Sequence

PASS, FAIL, RETRY = "pass", "fail", "retry"


@dataclass
class CheckResult:
    name: str
    outcome: str
    reason: str
    evidence: Dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.outcome == PASS

    def to_dict(self) -> dict:
        return {"name": self.name, "outcome": self.outcome, "reason": self.reason, "evidence": self.evidence}


def _iso(dates: Sequence[date], limit: int = 10) -> List[str]:
    return [d.isoformat() for d in list(dates)[:limit]]


def check_calendar(old_dates: Sequence[date], new_dates: Sequence[date], effective: date, calendar) -> CheckResult:
    """The last old-alias bar and the first new-alias bar are consecutive trading sessions.

    Rule: ``last_old`` is the last session before ``effective``, ``first_new``
    is ``effective``, and ``calendar.next_session(last_old) == first_new``.
    Sessions, not calendar days: a weekend or a holiday between the two is
    not a gap (SQ -> XYZ was Friday 2025-01-17 to Tuesday 2025-01-21)."""
    name = "calendar"
    if not old_dates or not new_dates:
        return CheckResult(name, FAIL, "no bars on one side; adjacency cannot be evaluated",
                           {"old_bars": len(old_dates), "new_bars": len(new_dates)})
    last_old, first_new = max(old_dates), min(new_dates)
    expected_last = calendar.prev_session(effective)
    ev = {"last_old_bar": last_old.isoformat(), "first_new_bar": first_new.isoformat(),
          "effective": effective.isoformat(), "expected_last_old_session": expected_last.isoformat(),
          "calendar_days_apart": (first_new - last_old).days}
    if not calendar.is_session(effective):
        return CheckResult(name, FAIL, f"effective date {effective} is not a trading session", ev)
    if first_new <= last_old:
        return CheckResult(name, FAIL, f"new alias starts {first_new}, not after the old alias ends {last_old}", ev)
    if calendar.next_session(last_old) != first_new:
        skipped = calendar.sessions(last_old, first_new)[1:-1]
        ev["sessions_between"] = _iso(skipped)
        return CheckResult(name, FAIL, f"{len(skipped)} trading session(s) between the last old-alias bar "
                                       f"{last_old} and the first new-alias bar {first_new}", ev)
    if last_old != expected_last or first_new != effective:
        return CheckResult(name, FAIL, f"the aliases are adjacent ({last_old} -> {first_new}) but not at the "
                                       f"effective date {effective}", ev)
    return CheckResult(name, PASS, f"{last_old} and {first_new} are consecutive trading sessions", ev)


def check_coverage(old_dates: Sequence[date], new_dates: Sequence[date], window_start: date, effective: date,
                   window_end: date, calendar) -> CheckResult:
    """Each side holds exactly the sessions of its part of the window.

    Rule: old dates == sessions in [window_start, effective); new dates ==
    sessions in [effective, window_end]; no date twice on a side; no date on
    both sides; no bar on a day that is not a session."""
    name = "coverage"
    dup = sorted(d for side in (old_dates, new_dates) for d, n in Counter(side).items() if n > 1)
    overlap = sorted(set(old_dates) & set(new_dates))
    want_old = calendar.sessions(window_start, calendar.prev_session(effective))
    want_new = calendar.sessions(effective, window_end)
    missing_old = sorted(set(want_old) - set(old_dates))
    missing_new = sorted(set(want_new) - set(new_dates))
    extra = sorted((set(old_dates) - set(want_old)) | (set(new_dates) - set(want_new)))
    ev = {"window": [window_start.isoformat(), window_end.isoformat()],
          "old_sessions_expected": len(want_old), "old_bars": len(old_dates),
          "new_sessions_expected": len(want_new), "new_bars": len(new_dates),
          "duplicate_dates": _iso(dup), "overlapping_dates": _iso(overlap),
          "missing_old_sessions": _iso(missing_old), "missing_new_sessions": _iso(missing_new),
          "bars_outside_expected_sessions": _iso(extra)}
    if not want_old or not want_new:
        return CheckResult(name, FAIL, "the window holds no session on one side; coverage cannot be evaluated", ev)
    problems = []
    if dup:
        problems.append(f"{len(dup)} duplicate date(s) (first {dup[0]})")
    if overlap:
        problems.append(f"{len(overlap)} date(s) on both aliases (first {overlap[0]})")
    if missing_old:
        problems.append(f"{len(missing_old)} missing old-alias session(s) (first {missing_old[0]})")
    if missing_new:
        problems.append(f"{len(missing_new)} missing new-alias session(s) (first {missing_new[0]})")
    if extra:
        problems.append(f"{len(extra)} bar(s) outside the expected sessions (first {extra[0]})")
    if problems:
        return CheckResult(name, FAIL, "; ".join(problems), ev)
    return CheckResult(name, PASS, f"{len(want_old)} old-alias and {len(want_new)} new-alias sessions, "
                                   "none missing, none twice", ev)
