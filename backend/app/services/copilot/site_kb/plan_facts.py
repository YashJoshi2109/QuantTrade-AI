"""Plan prices the site assistant quotes.

Mirror of frontend/src/lib/pricing.ts (the single source the pricing page,
its metadata and JSON-LD read).  tests/copilot/test_site_kb.py parses that
file and fails when these values drift, so a price change is one edit on
each side and CI catches a missed one.
"""
from __future__ import annotations

from typing import Dict, List

PRO_MONTHLY = 29.99
PRO_YEARLY_TOTAL = 299
PRO_YEARLY_TRIAL_DAYS = 10

FREE_INCLUDED: List[str] = [
    "Markets dashboard & major indices",
    "Basic symbol research",
    "3 Copilot messages per day",
    "Watchlist (5 symbols)",
    "CoinRealm starter — first 10 chapters",
]


def template_values() -> Dict[str, str]:
    """{{NAME}} placeholders available to KB articles."""
    from app.services import ai_guard
    free, pro = ai_guard.tier_limits("free"), ai_guard.tier_limits("pro")
    per_month = round(PRO_YEARLY_TOTAL / 12, 2)
    return {
        "PRO_MONTHLY": f"{PRO_MONTHLY:.2f}",
        "PRO_YEARLY_TOTAL": f"{PRO_YEARLY_TOTAL:g}",
        "PRO_YEARLY_PER_MONTH": f"{per_month:.2f}",
        "PRO_YEARLY_TRIAL_DAYS": str(PRO_YEARLY_TRIAL_DAYS),
        "FREE_INCLUDED": "; ".join(FREE_INCLUDED),
        "FREE_REQ_PER_DAY": str(free["req_per_day"]),
        "FREE_REQ_PER_MIN": str(free["req_per_min"]),
        "PRO_REQ_PER_DAY": str(pro["req_per_day"]),
        "PRO_REQ_PER_MIN": str(pro["req_per_min"]),
    }
