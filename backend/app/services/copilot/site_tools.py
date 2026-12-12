"""Tools for the site assistant lanes (site_help, account).

  site_help(query)    help-center articles (BM25 over services/copilot/site_kb)
  account_status()    the caller's plan, trial / renewal date and AI usage today

Both are read-only.  They are bound only on the site lanes, as per-request
plugins (ToolExecutor ``extra``), so the finance tool profiles stay
byte-identical for prompt caching.  account_status is per user: the user id
comes from the request, never from the model's arguments.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Dict, List, Optional

from app.services.copilot import site_kb
from app.services.copilot.models import Fact, compact_fact, utcnow_iso

logger = logging.getLogger(__name__)

SITE_HELP_SPEC = {
    "name": "site_help",
    "description": ("Search the QuantTrade help center (how to use the website: sign-in, password reset, passkeys, "
                    "theme, watchlist, alerts, portfolio and CSV import, paper trading, backtests, screener, outlook, "
                    "calendars, plans and pricing, billing, Copilot limits, data sources, support). Returns articles "
                    "with numbered steps and in-app paths; cite them as [kb:<id>]."),
    "input_schema": {"type": "object", "properties": {"query": {"type": "string", "description": "What the user wants to do"}},
                     "required": ["query"], "additionalProperties": False},
}
ACCOUNT_STATUS_SPEC = {
    "name": "account_status",
    "description": ("The signed-in user's own plan (free / pro / admin), subscription status, trial or renewal date, "
                    "whether it cancels at period end, and Copilot usage today. Read-only; cite as [acct:me]."),
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
}
SITE_TOOL_NAMES = ("site_help", "account_status")


class AccountFact(Fact):
    kind: str = "account"
    tier: Optional[str] = None
    plan_label: Optional[str] = None
    is_pro: Optional[bool] = None
    subscription_status: Optional[str] = None
    trial_ends: Optional[str] = None
    renews_on: Optional[str] = None
    access_ends: Optional[str] = None
    cancel_at_period_end: Optional[bool] = None
    requests_used_today: Optional[int] = None
    requests_limit_today: Optional[int] = None     # -1 = unlimited
    requests_remaining_today: Optional[int] = None
    resets_in_minutes: Optional[int] = None
    note: Optional[str] = None

    def label(self) -> str:
        return "Your account"

    def ui(self) -> Dict[str, Any]:
        d = super().ui()
        d["snippet"] = f"{self.plan_label or self.tier or 'plan'}" + (
            f", {self.requests_remaining_today} questions left today"
            if self.requests_remaining_today is not None and self.requests_remaining_today >= 0 else "")
        return d


def _iso_date(v: Any) -> Optional[str]:
    if v is None:
        return None
    try:
        return v.date().isoformat()
    except AttributeError:
        return str(v)[:10]


def load_account(db, user_id: int, tier: Optional[str] = None) -> AccountFact:
    """Plan + subscription (the same logic as GET /billing/subscription) + AI usage.
    Never raises: missing pieces are reported in ``note``."""
    notes: List[str] = []
    fact = AccountFact(id="acct:me", source="QuantTrade account", as_of=utcnow_iso())
    try:
        if tier is None:
            from app.api.ai_quota import resolve_tier
            from app.models.user import User
            user = db.query(User).filter(User.id == user_id).first()
            tier = resolve_tier(db, user) if user is not None else None
        fact.tier = "free" if tier == "unknown" else tier
    except Exception as e:  # noqa: BLE001
        notes.append(f"plan lookup failed ({type(e).__name__})")
    try:
        from app.api.billing import get_subscription_status
        sub = get_subscription_status(current_user={"user_id": user_id}, db=db)
        fact.plan_label = sub.plan_label
        fact.is_pro = bool(sub.is_pro)
        fact.subscription_status = sub.status
        fact.cancel_at_period_end = sub.cancel_at_period_end
        end = _iso_date(sub.current_period_end)
        if sub.status == "trialing":
            fact.trial_ends = end
        elif sub.cancel_at_period_end:
            fact.access_ends = end
        elif sub.is_pro:
            fact.renews_on = end
    except Exception as e:  # noqa: BLE001
        notes.append(f"subscription lookup failed ({type(e).__name__})")
    try:
        from app.services import ai_guard
        u = ai_guard.usage_summary(user_id, tier or "free")
        fact.requests_used_today = u.get("requests_used")
        fact.requests_limit_today = u.get("requests_limit")
        fact.requests_remaining_today = u.get("requests_remaining")
        if u.get("resets_in_seconds") is not None:
            fact.resets_in_minutes = int(u["resets_in_seconds"]) // 60
    except Exception as e:  # noqa: BLE001
        notes.append(f"usage lookup failed ({type(e).__name__})")
    if fact.plan_label is None and tier:
        fact.plan_label = {"pro": "QuantTrade Pro", "admin": "Admin (all features)"}.get(tier, "Free")
    fact.note = "; ".join(notes) or None
    return fact


def kb_facts(query: str, k: int = 2) -> List[site_kb.SiteHelpFact]:
    return [h.article.fact() for h in site_kb.search(query, k)]


def kb_payload(facts: List[Fact]) -> List[Dict[str, Any]]:
    return [compact_fact(f) for f in facts]


def site_plugins(account_loader: Callable[[], Any]) -> Dict[str, Dict[str, Any]]:
    """Per-request plugin entries for ToolExecutor(extra=...).  ``account_loader``
    is an async callable returning this user's AccountFact."""

    async def _site_help(executor, args):
        facts = kb_facts(str(args.get("query") or ""), 3)
        if not facts:
            raise LookupError("no help article matches that; suggest contacting support (kb:contact-support)")
        return facts, kb_payload(facts)

    async def _account(executor, args):
        fact = await account_loader()
        return [fact], compact_fact(fact)

    return {
        "site_help": {"spec": SITE_HELP_SPEC, "handler": _site_help, "timeout_s": 3.0, "progress": None},
        "account_status": {"spec": ACCOUNT_STATUS_SPEC, "handler": _account, "timeout_s": 5.0, "progress": None},
    }


async def load_account_async(db, user_id: int, tier: Optional[str]) -> AccountFact:
    return await asyncio.to_thread(load_account, db, user_id, tier)
