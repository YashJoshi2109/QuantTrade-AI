"""Plan facts the site assistant quotes.

Mirror of frontend/src/lib/pricing.ts (the single source the pricing page,
its metadata and JSON-LD read). tests/copilot/test_site_kb.py parses that
file and fails when prices or PLAN_LIMITS drift; the AI limits are also
pinned to ai_guard by tests/test_pricing_parity.py. Only claim a Pro benefit
that code gates.
"""
from __future__ import annotations

from typing import Dict, List

PRO_MONTHLY = 29.99
PRO_YEARLY_TOTAL = 299
PRO_YEARLY_TRIAL_DAYS = 10

PLAN_LIMITS: Dict[str, Dict[str, int]] = {
    "free": {"aiRequestsPerDay": 20, "aiRequestsPerMinute": 5, "aiImagesPerDay": 5, "voiceCharsPerDay": 3_000},
    "pro": {"aiRequestsPerDay": 200, "aiRequestsPerMinute": 15, "aiImagesPerDay": 50, "voiceCharsPerDay": 30_000},
    "shared": {"watchlists": 10, "symbolsPerWatchlist": 100, "priceAlerts": 50, "portfolios": 10, "monteCarloRuns": 2_000},
}

_F, _P, _S = PLAN_LIMITS["free"], PLAN_LIMITS["pro"], PLAN_LIMITS["shared"]


def _n(v: int) -> str:
    return f"{v:,}"


FREE_INCLUDED: List[str] = [
    f"{_n(_F['aiRequestsPerDay'])} AI requests per day",
    "Markets dashboard, research and SEC filings",
    "Strategy backtester with Monte Carlo",
    f"{_n(_S['watchlists'])} watchlists of {_n(_S['symbolsPerWatchlist'])} symbols, {_n(_S['priceAlerts'])} price alerts",
    "Full CoinRealm game",
]

PRO_HIGHLIGHTS: List[str] = [
    f"{_n(_P['aiRequestsPerDay'])} AI requests per day (10× Free)",
    f"{_n(_P['aiImagesPerDay'])} AI images and {_n(_P['voiceCharsPerDay'])} voice characters per day",
    "Email alerts for price alerts and your watchlist",
    "Everything in Free",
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
        "PRO_HIGHLIGHTS": "; ".join(PRO_HIGHLIGHTS),
        "FREE_REQ_PER_DAY": str(free["req_per_day"]),
        "FREE_REQ_PER_MIN": str(free["req_per_min"]),
        "PRO_REQ_PER_DAY": str(pro["req_per_day"]),
        "PRO_REQ_PER_MIN": str(pro["req_per_min"]),
    }
