"""Versioned thresholds of the point-in-time data layer, in one place, with the reasoning.

A value here decides whether a corporate action counts as confirmed and whether
a label is produced, so every record that depends on one stores ``version``.
Change a value by adding a new version, never by editing one in place.

``confirmable_tolerance_multiple`` = 2.0
    A reported cash dividend is *price-confirmable* when its effect on the
    adjusted/raw factor, ``D / raw_close(p)``, is more than this many times the
    rounding tolerance of the interval (``action_reconcile.step_tolerance``).
    The tolerance is the largest factor step rounding alone can produce, so a
    step is only detected above 1x. At exactly 1x a real dividend may or may not
    show; at 2x it must show even when the rounding errors of the four prices
    all push against it. Below 2x the prices can neither confirm nor refute the
    report. Measured 2026-12-04 (sip, 2024): the twelve AAPL, KO and MSFT
    dividends are about 6x to 18x the tolerance and all verified; NVDA's four
    (0.04 on about 850.00, then 0.01 on about 120.00) are 0.2x to 0.45x.

    The same number is the bound on the return error such an action can
    introduce: the reported effect is at most 2x the tolerance, and with no step
    observed the true effect is at most 2x the tolerance too (one tolerance for
    the detection threshold, one for rounding), so applying the report is wrong
    by at most ``confirmable_tolerance_multiple * tolerance`` of that interval.

``cash_relative_tolerance`` = 0.02
    A confirmable dividend must reproduce the step within the rounding
    tolerance plus 2% of its own effect (a vendor's rounding of the amount, and
    the two adjustment methods). Unchanged from the first version; all twelve
    live dividends above matched inside it.

``max_unconfirmed_error_bound_per_period`` = 0.002 (20 basis points)
    The realized-return view applies reported-but-unconfirmable actions and
    states the summed error bound. It still refuses when that sum exceeds this
    limit. Reasoning: one NVDA-sized dividend carries a bound of 3 to 5 basis
    points, so a quarter holds about 5 and a full year of four about 16, both
    inside the limit; 20 basis points is of the order of the round-trip cost
    the cost gate already assumes (10 per side) and far below one day's
    volatility of a single stock, so a label inside it is not materially
    changed by the unconfirmed amounts. A stock priced in single dollars with
    cent rounding has a per-action bound of several percent and is refused,
    which is right: there the prices carry no information about the dividend.
"""
from __future__ import annotations

from dataclasses import dataclass

POLICY_VERSION = "pit-policy:2026-12-11.1"   # .1 of 12-11: per-price rounding units in action_reconcile


@dataclass(frozen=True)
class PitPolicy:
    version: str = POLICY_VERSION
    confirmable_tolerance_multiple: float = 2.0
    cash_relative_tolerance: float = 0.02
    max_unconfirmed_error_bound_per_period: float = 0.002

    def __post_init__(self) -> None:
        if not (self.version or "").strip():
            raise ValueError("a policy needs a version")
        if self.confirmable_tolerance_multiple < 1.0:
            raise ValueError("confirmable_tolerance_multiple below 1 would call rounding noise a confirmation")
        if not (0.0 <= self.cash_relative_tolerance < 1.0) or self.max_unconfirmed_error_bound_per_period < 0.0:
            raise ValueError("tolerances cannot be negative")


DEFAULT_POLICY = PitPolicy()

__all__ = ["DEFAULT_POLICY", "POLICY_VERSION", "PitPolicy"]
