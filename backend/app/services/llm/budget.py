"""Per-feature daily USD budget (LLM_FEATURE_BUDGETS_USD), kept in the same
counter store as the global ai_guard budgets (Redis, in-memory fallback).

A call first holds its estimated cost; when the call ends the hold is settled
to the real cost (or refunded on failure).  A feature with no configured
budget is not limited here (the global / provider / user limits in ai_guard
still apply).
"""
from __future__ import annotations

from typing import Optional

from app.services import ai_guard


class Hold:
    def __init__(self, key: str, held_micro: int) -> None:
        self.key, self.held, self.done = key, held_micro, False

    def _adjust(self, delta: int) -> None:
        if not delta:
            return
        try:
            ai_guard._run(lambda st: st.incr(self.key, delta, ai_guard._DAY_TTL))
        except Exception:  # noqa: BLE001
            pass

    def settle(self, actual_usd: float) -> None:
        if self.done:
            return
        self.done = True
        self._adjust(ai_guard._micro(actual_usd) - self.held)

    def refund(self) -> None:
        if self.done:
            return
        self.done = True
        self._adjust(-self.held)


def hold(feature: str, est_usd: float, settings) -> Optional[Hold]:
    """Hold ``est_usd`` against the feature's daily budget.  Raises
    AIQuotaError (503, reason ``feature_day``) when it would be exceeded."""
    limit = settings.feature_budgets_usd.get((feature or "").lower())
    if limit is None:
        return None
    key = ai_guard._k("llm", "feature", feature.lower(), "cost", ai_guard._day())
    est = ai_guard._micro(est_usd)
    failed, _ = ai_guard._run(lambda st: st.check_and_incr([(key, est, ai_guard._micro(limit), ai_guard._DAY_TTL)]))
    if failed:
        ai_guard._record_denial(ai_guard.current_context() or ai_guard.GuardContext(feature=feature, system=True),
                                "feature_day")
        raise ai_guard._budget_error("feature_day")
    return Hold(key, est)
