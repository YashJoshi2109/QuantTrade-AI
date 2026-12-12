"""Copilot tool over the user's own linked brokerage holdings.

  get_my_linked_holdings()   read-only, pull-based (only when the model calls it)

A per-request plugin (ToolExecutor ``extra``), like site_tools.site_plugins: the
user id comes from the request, never from the model's arguments.  The payload
holds ticker, security name, type, quantity, market value, weight and cost
basis only.  No account names, institution names, ids or tokens ever reach the
model; the only connection status exposed is ``needs_reconnect``.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import timezone
from typing import Any, Callable, Dict, List, Optional

from app.services.copilot.models import Fact, utcnow_iso
from app.services.linked.readiness import linked_ready

logger = logging.getLogger(__name__)

MAX_HOLDINGS = 50

LINKED_HOLDINGS_SPEC = {
    "name": "get_my_linked_holdings",
    "description": ("Read-only. Returns the signed-in user's own linked brokerage holdings (up to 50 listed positions "
                    "by weight: ticker, name, type, quantity, market value, weight_pct, cost basis) plus portfolio "
                    "totals, an as_of time, connected, and needs_reconnect (true means the data may be stale; tell "
                    "the user to reconnect). Call it only when the user asks about their own holdings, positions or "
                    "portfolio. For risk analysis, pass the top 10 symbols by weight to analyze_portfolio_risk. "
                    "Describe and analyze the data; do not give trade instructions. Cite a holding as [linked:<SYMBOL>]."),
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
}


class LinkedHoldingsFact(Fact):
    kind: str = "linked_holding"
    name: Optional[str] = None
    security_type: Optional[str] = None
    quantity: Optional[float] = None
    market_value: Optional[float] = None
    weight_pct: Optional[float] = None
    cost_basis: Optional[float] = None

    def label(self) -> str:
        return f"Your {self.ticker} holding"

    def ui(self) -> Dict[str, Any]:
        d = super().ui()
        if self.market_value is not None:
            d["snippet"] = f"${self.market_value:,.2f}" + (f", {self.weight_pct:.2f}% of listed" if self.weight_pct is not None else "")
        return d


class LinkedTotalsFact(Fact):
    """Portfolio totals, so a quoted total is grounded like any other figure."""
    kind: str = "linked_totals"
    market_value: Optional[float] = None
    cash_value: Optional[float] = None
    positions: Optional[int] = None

    def label(self) -> str:
        return "Your linked portfolio totals"

    def ui(self) -> Dict[str, Any]:
        d = super().ui()
        if self.market_value is not None:
            d["snippet"] = f"${self.market_value:,.2f} in positions" + (
                f", ${self.cash_value:,.2f} cash" if self.cash_value else "")
        return d


def _iso(dt) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:  # SQLite drops the zone; stored values are UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _sum_opt(values: List[Optional[float]]) -> Optional[float]:
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def _weights(market_values: List[float]) -> List[float]:
    """Percent weights in cents that sum to exactly 100.00 (largest remainder)."""
    total = sum(market_values)
    if total <= 0:
        return [0.0] * len(market_values)
    raw = [mv / total * 10000 for mv in market_values]
    cents = [int(r) for r in raw]
    short = 10000 - sum(cents)
    for i in sorted(range(len(raw)), key=lambda i: raw[i] - cents[i], reverse=True)[:short]:
        cents[i] += 1
    return [c / 100 for c in cents]


def load_linked_holdings(db, user_id: int) -> tuple[List[Fact], Dict[str, Any]]:
    from app.services.linked.models import LinkedAccount, LinkedConnection, LinkedHolding

    conns = db.query(LinkedConnection).filter(
        LinkedConnection.user_id == user_id, LinkedConnection.status != "pending").all()
    if not conns:
        return [], {"connected": False, "needs_reconnect": False, "as_of": None,
                    "totals": {"market_value": 0, "cash_value": 0, "positions": 0}, "holdings": []}
    accounts = db.query(LinkedAccount).filter(LinkedAccount.connection_id.in_([c.id for c in conns])).all()
    rows = (db.query(LinkedHolding).filter(LinkedHolding.account_id.in_([a.id for a in accounts])).all()
            if accounts else [])

    by_symbol: Dict[str, Dict[str, Any]] = {}
    for h in rows:
        if not h.symbol or h.market_value is None:
            continue
        g = by_symbol.setdefault(h.symbol.upper(), {"name": None, "type": None, "q": [], "mv": [], "cb": []})
        g["name"] = g["name"] or h.display_name
        g["type"] = g["type"] or h.security_type
        g["q"].append(h.quantity)
        g["mv"].append(h.market_value)
        g["cb"].append(h.cost_basis)
    aggregated = []
    for sym, g in by_symbol.items():
        aggregated.append({"symbol": sym, "name": g["name"], "type": g["type"],
                           "quantity": _sum_opt(g["q"]), "market_value": sum(g["mv"]),
                           "cost_basis": None if any(c is None for c in g["cb"]) else sum(g["cb"])})
    aggregated.sort(key=lambda r: r["market_value"], reverse=True)
    listed = aggregated[:MAX_HOLDINGS]
    for r, w in zip(listed, _weights([r["market_value"] for r in listed])):
        r["weight_pct"] = w

    # Price date when the broker gave one, else the last successful sync; never
    # "now", which would present stale data as fresh.
    as_of_dt = (max((h.as_of for h in rows if h.as_of is not None), default=None)
                or max((c.last_synced_at for c in conns if c.last_synced_at is not None), default=None))
    as_of = _iso(as_of_dt)
    totals = {"market_value": sum(h.market_value for h in rows if h.market_value is not None),
              "cash_value": sum(a.cash_value for a in accounts if a.cash_value is not None),
              "positions": len(rows)}
    facts: List[Fact] = [LinkedHoldingsFact(id=f"linked:{r['symbol']}", source="Linked brokerage", as_of=as_of or utcnow_iso(),
                                ticker=r["symbol"], name=r["name"], security_type=r["type"],
                                quantity=r["quantity"], market_value=r["market_value"],
                                weight_pct=r["weight_pct"], cost_basis=r["cost_basis"]) for r in listed]
    facts.append(LinkedTotalsFact(id="linked:totals", source="Linked brokerage", as_of=as_of or utcnow_iso(),
                                  market_value=totals["market_value"], cash_value=totals["cash_value"],
                                  positions=totals["positions"]))
    holdings = [{"symbol": r["symbol"], "name": r["name"], "type": r["type"], "quantity": r["quantity"],
                 "market_value": r["market_value"], "weight_pct": r["weight_pct"], "cost_basis": r["cost_basis"]}
                for r in listed]
    return facts, {"connected": True, "needs_reconnect": any(c.status == "login_required" for c in conns),
                   "as_of": as_of, "totals": totals, "holdings": holdings}


def _load_with_own_session(user_id: int, db_factory: Callable[[], Any]):
    db = db_factory()
    try:
        return load_linked_holdings(db, user_id)
    finally:
        db.close()


def linked_plugins(user_id: Optional[int], db_factory: Callable[[], Any]) -> Dict[str, Dict[str, Any]]:
    """Per-request plugin entries for ToolExecutor(extra=...); empty for an
    anonymous request or when linked accounts are disabled or not configured."""
    if user_id is None or not linked_ready():
        return {}

    async def _holdings(executor, args):
        return await asyncio.to_thread(_load_with_own_session, user_id, db_factory)

    return {"get_my_linked_holdings": {"spec": LINKED_HOLDINGS_SPEC, "handler": _holdings,
                                       "timeout_s": 5.0, "progress": None}}
