"""Typed tools the answer model can call (max COPILOT_MAX_TOOL_ROUNDS rounds).

Most questions are answered from the ticker context pack that is already in
the prompt; tools exist for data that is not in it (another ticker, older
statements, filing text, macro, market movers).  Every tool result is a list
of facts with ids, registered for citation / grounding checks, and returned to
the model as JSON inside a <context> block (data, never instructions).
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional

from app.services.copilot import fundamentals_tools
from app.services.copilot import quant_tools
from app.services.copilot.filings_rag.tools import (FILINGS_TOOL_NAMES, FILINGS_TOOL_SPECS,
                                                    FILINGS_TOOL_TIMEOUTS)
from app.services.copilot.models import Fact, TickerContextPack, compact_fact
from app.services.copilot.registry import FactRegistry

logger = logging.getLogger(__name__)

TOOL_TIMEOUT_S = 8.0
SYNC_BUDGET_S = 6.0          # a tool waiting on a fundamentals/SEC sync (inside TOOL_TIMEOUT_S)

_T = {"type": "string", "description": "Ticker symbol, e.g. AAPL or BRK.B"}

TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "get_quote", "description": "Latest price, change % and timestamp for a ticker.",
     "input_schema": {"type": "object", "properties": {"ticker": _T}, "required": ["ticker"], "additionalProperties": False}},
    {"name": "get_fundamentals", "description": "Valuation and key stats (P/E, EV/EBITDA, margins, market cap, analyst target) for a ticker.",
     "input_schema": {"type": "object", "properties": {"ticker": _T}, "required": ["ticker"], "additionalProperties": False}},
    {"name": "get_financials", "description": "SEC financial statements (last 8 fiscal quarters + 3 fiscal years, with margins and YoY growth) for a company.",
     "input_schema": {"type": "object", "properties": {"ticker": _T}, "required": ["ticker"], "additionalProperties": False}},
    {"name": "get_forecast", "description": ("QuantTrade statistical price forecast for 1, 5, 20 and 60 trading days: 80% range (p10-p90), "
                    "95% range, each horizon's historical hit rate, and whether it beat the ARIMA(0,1,0) "
                    "random walk in walk-forward tests. p50/P(up) only exist for horizons with an edge. "
                    "Experimental; never a signal or advice."),
     "input_schema": {"type": "object", "properties": {"ticker": _T}, "required": ["ticker"], "additionalProperties": False}},
    {"name": "get_news", "description": "Classified news for a ticker from the last N days (impact, sentiment, category).",
     "input_schema": {"type": "object", "properties": {"ticker": _T, "days": {"type": "integer", "minimum": 1, "maximum": 14}},
                      "required": ["ticker"], "additionalProperties": False}},
    {"name": "search_filings", "description": "Search one company's SEC filings (10-K/10-Q/8-K) for passages. Always scoped to the given ticker.",
     "input_schema": {"type": "object", "properties": {
         "ticker": _T, "query": {"type": "string"},
         "filing_type": {"type": "string", "enum": ["10-K", "10-Q", "8-K"]},
         "section": {"type": "string", "enum": ["Business", "Risk Factors", "MD&A", "Quantitative Market Risk", "Financial Statements"]}},
         "required": ["ticker", "query"], "additionalProperties": False}},
    {"name": "compare_tickers", "description": "Side-by-side quote, key stats and latest statement for 2-3 tickers.",
     "input_schema": {"type": "object", "properties": {"tickers": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 3}},
                      "required": ["tickers"], "additionalProperties": False}},
    {"name": "get_macro", "description": "Latest US macro indicators from FRED with observation dates.",
     "input_schema": {"type": "object", "properties": {"indicators": {"type": "array", "items": {
         "type": "string", "enum": ["FED_RATE", "10Y_YIELD", "CPI_YOY", "UNEMPLOYMENT", "GDP_GROWTH", "VIX"]}}},
         "required": ["indicators"], "additionalProperties": False}},
    {"name": "get_market_movers", "description": "Today's top gainers or losers, optionally filtered by sector and minimum market cap (USD).",
     "input_schema": {"type": "object", "properties": {
         "direction": {"type": "string", "enum": ["gainers", "losers"]},
         "sector": {"type": "string"}, "min_market_cap": {"type": "number"}},
         "required": ["direction"], "additionalProperties": False}},
]
# Per-tool time limits for tools that legitimately take longer than TOOL_TIMEOUT_S.
TOOL_TIMEOUTS: Dict[str, float] = {}
# Fundamentals engine (SEC XBRL statements, forensic / capital-efficiency / distress / peer analytics)
TOOL_SPECS += fundamentals_tools.TOOL_SPECS
TOOL_TIMEOUTS.update({n: fundamentals_tools.TOOL_TIMEOUT_S for n in fundamentals_tools.TOOL_NAMES})
# Quant / risk engine (app.services.quant)
TOOL_SPECS += quant_tools.QUANT_TOOL_SPECS
TOOL_TIMEOUTS.update({n: quant_tools.QUANT_TOOL_TIMEOUT_S for n in quant_tools.QUANT_TOOL_NAMES})
TOOL_TIMEOUTS["analyze_portfolio_risk"] = quant_tools.PORTFOLIO_TOOL_TIMEOUT_S
# Valuation engine tools (app.services.copilot.valuation_tools)
from app.services.copilot.valuation_tools import (TOOL_TIMEOUT_S as _VAL_TIMEOUT_S,  # noqa: E402
                                                  VALUATION_TOOL_NAMES, VALUATION_TOOL_SPECS, run_valuation_tool)
TOOL_SPECS.extend(VALUATION_TOOL_SPECS)
TOOL_TIMEOUTS.update({n: _VAL_TIMEOUT_S for n in VALUATION_TOOL_NAMES})
# SEC filings RAG (verbatim excerpts + citations, section diffs, disclosures)
TOOL_SPECS += FILINGS_TOOL_SPECS
# per-tool timeouts; filings tools may download + parse several 10-Ks on first use
TOOL_TIMEOUTS.update(FILINGS_TOOL_TIMEOUTS)
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}

# ── pluggable tools ──────────────────────────────────────────────────────────
# Engines (fundamentals_*, valuation_*, quant_*, filings_* ...) can register a
# tool without touching TOOL_SPECS / _dispatch:
#
#     register_tool(spec, handler, timeout_s=30, progress="Running {n_sims:,} simulations for {ticker}")
#
# ``handler(executor, args)`` is async and returns ``(facts, payload)`` exactly
# like a built-in tool; raise LookupError for "data not available".  The
# planner (planner.py) discovers every tool from ``all_tool_specs()``.
PLUGIN_TOOLS: Dict[str, Dict[str, Any]] = {}


def register_tool(spec: Dict[str, Any], handler, *, timeout_s: Optional[float] = None,
                  progress: Optional[str] = None) -> None:
    if not spec.get("name") or not spec.get("input_schema"):
        raise ValueError("tool spec needs name and input_schema")
    PLUGIN_TOOLS[spec["name"]] = {"spec": spec, "handler": handler, "timeout_s": timeout_s, "progress": progress}


def unregister_tool(name: str) -> None:
    PLUGIN_TOOLS.pop(name, None)


def all_tool_specs(extra: Optional[Dict[str, Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Built-in specs + registered plugins (+ per-request extras), by unique name."""
    out: Dict[str, Dict[str, Any]] = {t["name"]: t for t in TOOL_SPECS}
    for plugins in (PLUGIN_TOOLS, extra or {}):
        for name, p in plugins.items():
            out.setdefault(name, p["spec"])
    return list(out.values())


# ── tool profiles ────────────────────────────────────────────────────────────
# Tool schemas sit at the front of the prompt-cache prefix (tools -> system ->
# messages), so the bound tool list must be byte-identical between requests
# that share a cache entry.  Instead of a per-request subset, each request
# binds one of three FIXED profiles (fixed names, fixed order = TOOL_SPECS
# order), so there are at most three cached prefixes per model:
#
#   core       the tools a simple question needs beyond its ticker pack
#              (another ticker, filing text, macro, movers, history, risk)
#   portfolio  core + the portfolio / factor / backtest quant tools
#   full       every tool (deep questions, or a capability core lacks)
#
# select_tool_profile() picks one from is_deep + the planner's capability
# patterns; it never depends on anything else in the request.
CORE_TOOLS = (
    "get_quote", "get_fundamentals", "get_financials", "get_forecast", "get_news", "compare_tickers",
    "get_macro", "get_market_movers", "get_financial_history", "get_risk_metrics", "sec_filing_passages",
)
PORTFOLIO_TOOLS = CORE_TOOLS + (
    "analyze_portfolio_risk", "factor_regression", "analyze_price_behavior", "backtest_strategy",
    "treasury_yield_curve", "get_my_linked_holdings",
)
# site: the site assistant lanes (router site_help / account); its tools
# (site_help, account_status) are per-request plugins passed as ``extra``.
TOOL_PROFILES: Dict[str, Optional[tuple]] = {"core": CORE_TOOLS, "portfolio": PORTFOLIO_TOOLS, "full": None,
                                             "site": ()}
# Planner capabilities the core profile can answer (a matched capability outside
# this set needs the full tool list).
CORE_CAPABILITIES = frozenset({"statements", "growth_margins", "market_value", "multiples", "risk_metrics",
                               "macro_factors"})
PORTFOLIO_CAPABILITIES = CORE_CAPABILITIES | {"portfolio", "volatility_regime", "backtest"}


def select_tool_profile(message: str, deep: bool) -> str:
    """Profile for one request: deep -> full; otherwise the smallest fixed
    profile that covers every capability the question names."""
    if deep:
        return "full"
    import re
    from app.services.copilot import planner
    caps = {c.key for c in planner.CAPABILITIES if re.search(c.pattern, message or "", re.I)}
    if caps <= CORE_CAPABILITIES:
        return "core"
    if caps <= PORTFOLIO_CAPABILITIES:
        return "portfolio"
    return "full"


def lc_tools(extra: Optional[Dict[str, Dict[str, Any]]] = None, profile: str = "full") -> List[Dict[str, Any]]:
    """Anthropic-format tool dicts (accepted by bind_tools on Bedrock/Anthropic/OpenAI).

    ``profile`` limits the list to one fixed TOOL_PROFILES set (order preserved);
    per-request ``extra`` tools are kept in every profile."""
    names = TOOL_PROFILES.get(profile)
    if profile not in TOOL_PROFILES:
        raise ValueError(f"unknown tool profile {profile!r}")
    keep = set(names) | set(extra or {}) if names is not None else None
    return [{"name": t["name"], "description": t["description"], "input_schema": t["input_schema"]}
            for t in all_tool_specs(extra) if keep is None or t["name"] in keep]


def _escape(s: str) -> str:
    # '<' inside data can never open/close a context tag
    return s.replace("<", "\\u003c").replace(">", "\\u003e")


def context_block(source: str, as_of: Optional[str], payload: Any) -> str:
    body = _escape(json.dumps(payload, default=str, separators=(",", ":")))
    return f'<context source="{source}" as_of="{as_of or "n/a"}">\n{body}\n</context>'


class ToolExecutor:
    def __init__(self, sources, registry: FactRegistry, resolver, packs: Dict[str, TickerContextPack],
                 build_pack, *, timeout_s: Optional[float] = None,
                 extra: Optional[Dict[str, Dict[str, Any]]] = None):
        self.sources = sources
        self.timeout_s = timeout_s         # per-call default (deep questions get a longer one)
        self.extra = dict(extra or {})     # per-request plugins (eval harness / recorded tools)
        self.registry = registry
        self.resolver = resolver           # TickerResolver (for symbol validation)
        self.packs = packs                 # already-built packs, reused
        self.build_pack = build_pack       # async (ResolvedTicker) -> pack
        self.calls: List[Dict[str, Any]] = []
        # Tool calls in one model turn run concurrently (asyncio.gather), but the
        # resolver uses the request's single SQLAlchemy Session, which must never
        # be used from two threads at once. Serialize the lookups.
        self._db_lock = asyncio.Lock()

    async def _pack(self, ticker: str) -> Optional[TickerContextPack]:
        from app.services.copilot.resolver import normalize_symbol
        t = normalize_symbol(ticker)
        if t in self.packs:
            return self.packs[t]
        async with self._db_lock:
            row = await asyncio.to_thread(self.resolver.lookup, t)
        if row is None:
            return None
        rt = self.resolver._make(row, t, "tool")
        pack = await self.build_pack(rt)
        self.packs[rt.symbol] = pack
        return pack

    async def _refill(self, pack: TickerContextPack, kind: str) -> None:
        """The pack was built without this section (its sync may still be
        running in the background): join/trigger the bounded sync, then
        re-read the DB once.  Equities only."""
        sync = getattr(self.sources, "sync", None)
        if pack.asset_type != "equity" or sync is None:
            return
        if pack.errors.get(kind, "").startswith("not applicable"):
            return
        status = await sync(kind, pack.ticker, SYNC_BUDGET_S)
        loader = self.sources.fundamentals if kind == "fundamentals" else self.sources.statements
        val = await loader(pack.ticker)
        if val:
            setattr(pack, kind, val)
            pack.errors.pop(kind, None)
            self.registry.add_all([val] if kind == "fundamentals" else val)
        elif status == "pending":
            pack.errors[kind] = "not in data yet (data sync still running; ask again shortly)"

    async def run(self, name: str, args: Dict[str, Any]) -> tuple[str, List[Fact], bool]:
        """Returns (tool_result_text, facts, is_error)."""
        plugin = self.plugin(name)
        if name not in TOOL_NAMES and plugin is None and name not in {t["name"] for t in TOOL_SPECS}:
            return f"unknown tool {name}", [], True
        try:
            work = plugin["handler"](self, args or {}) if plugin is not None else self._dispatch(name, args or {})
            facts, payload = await asyncio.wait_for(work, self.timeout_for(name))
        except asyncio.TimeoutError:
            return f"{name} timed out", [], True
        except LookupError as e:
            return str(e), [], True
        except Exception as e:
            logger.warning("tool %s failed: %s", name, e)
            return f"{name} unavailable ({type(e).__name__})", [], True
        self.registry.add_all(facts)
        as_of = max((f.as_of or "" for f in facts), default="") or None
        return context_block(f"tool:{name}", as_of, payload), facts, False

    def plugin(self, name: str) -> Optional[Dict[str, Any]]:
        return self.extra.get(name) or PLUGIN_TOOLS.get(name)

    def timeout_for(self, name: str) -> float:
        p = self.plugin(name)
        if p is not None and p.get("timeout_s"):
            return float(p["timeout_s"])
        if name in TOOL_TIMEOUTS:                                  # engine-declared per-tool limit
            return max(float(TOOL_TIMEOUTS[name]), float(self.timeout_s or 0))
        spec = next((t for t in TOOL_SPECS if t["name"] == name), None)
        if spec is not None and spec.get("timeout_s"):          # optional key on a built-in spec
            return max(float(spec["timeout_s"]), float(self.timeout_s or 0))
        return float(self.timeout_s or TOOL_TIMEOUT_S)

    async def _dispatch(self, name: str, a: Dict[str, Any]):
        if name in fundamentals_tools.TOOL_NAMES:
            return await fundamentals_tools.dispatch(name, a, pack=self._pack, sources=self.sources)
        if name in quant_tools.QUANT_TOOL_NAMES:
            return await quant_tools.dispatch(self, name, a)
        if name in VALUATION_TOOL_NAMES:
            return await run_valuation_tool(self, name, a)
        if name == "get_macro":
            facts = await self.sources.macro(list(a.get("indicators") or []))
            if not facts:
                raise LookupError("macro data not available (FRED not configured or no observations)")
            return facts, [compact_fact(f) for f in facts]
        if name == "get_market_movers":
            f = await self.sources.movers(a.get("direction", "losers"), a.get("sector"), a.get("min_market_cap"))
            if f is None:
                raise LookupError("market movers not available")
            return [f], compact_fact(f)
        if name in FILINGS_TOOL_NAMES:
            from app.services.copilot.filings_rag.tools import run_filings_tool
            return await run_filings_tool(self, name, a)
        if name == "compare_tickers":
            packs = [await self._pack(t) for t in (a.get("tickers") or [])[:3]]
            missing = [t for t, p in zip(a.get("tickers") or [], packs) if p is None]
            if missing:
                raise LookupError(f"unknown ticker(s): {', '.join(missing)}")
            facts, rows = [], []
            for p in packs:
                for f in (p.quote, p.fundamentals, p.statements[0] if p.statements else None):
                    if f is not None:
                        facts.append(f)
                rows.append({"ticker": p.ticker, "quote": compact_fact(p.quote) if p.quote else None,
                             "fundamentals": compact_fact(p.fundamentals) if p.fundamentals else None,
                             "latest_statement": compact_fact(p.statements[0]) if p.statements else None})
            return facts, rows

        ticker = a.get("ticker") or ""
        pack = await self._pack(ticker)
        if pack is None:
            raise LookupError(f"ticker {ticker!r} not found in our symbol universe")
        t = pack.ticker
        # section missing from the pack: join/trigger its sync, re-read once
        if name == "get_fundamentals" and pack.fundamentals is None:
            await self._refill(pack, "fundamentals")
        elif name == "get_financials" and not pack.statements:
            await self._refill(pack, "statements")

        if name == "get_quote":
            if pack.quote is None:
                raise LookupError(f"no quote for {t}: {pack.errors.get('quote', 'not in data')}")
            return [pack.quote], compact_fact(pack.quote)
        if name == "get_fundamentals":
            if pack.fundamentals is None:
                raise LookupError(f"no fundamentals for {t}")
            return [pack.fundamentals], compact_fact(pack.fundamentals)
        if name == "get_financials":
            if not pack.statements:
                raise LookupError(f"no SEC financial statements for {t}: {pack.errors.get('statements', 'not in data')}")
            return list(pack.statements), [compact_fact(s) for s in pack.statements]
        if name == "get_forecast":
            if pack.forecast is None:
                # the pack may predate a fit that has since finished: re-read the cache once
                fc = await self.sources.forecast(t)
                if fc is not None:
                    pack.forecast = fc
                    pack.errors.pop("forecast", None)
            if pack.forecast is None:
                raise LookupError(f"no forecast for {t} yet ({pack.errors.get('forecast', 'not computed')}); "
                                  "it is being computed, ask again in a minute")
            return [pack.forecast], compact_fact(pack.forecast)
        if name == "get_news":
            days = int(a.get("days") or 7)
            news = pack.news if days == 7 else await self.sources.news(t, days=days)
            return list(news), [compact_fact(n) for n in news]
        if name == "search_filings":
            if pack.asset_type != "equity":
                raise LookupError(f"{t} is an {pack.asset_type}; it has no SEC company filings")
            ft = [a["filing_type"]] if a.get("filing_type") else None
            chunks = await self.sources.filings(t, a.get("query") or "", filing_types=ft,
                                                section=a.get("section"), limit=4)
            return list(chunks), [compact_fact(c) for c in chunks]
        raise LookupError(f"unhandled tool {name}")


# Free / public datasets (SEC Form 4, 13F, FSDS point-in-time, FINRA, Treasury
# curve + FRED/BLS, Fama-French regressions, filing language metrics):
# registered as plugins through register_tool.
from app.services.copilot import public_data_tools as _public_data_tools  # noqa: E402

_public_data_tools.register()
