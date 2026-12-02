"""Copilot request pipeline.

  resolve tickers (server-side; UI symbol wins)
    -> router: lane / model tier / tool profile / cache policy             => SSE `route`
       canned (greeting, off topic) and site_action (UI action) need no LLM => SSE `action`
       site_help / account: help-center articles + account_status on the
       fast tier with the site prompt (no ticker packs)
    -> refusal gates (off-topic / unknown ticker / no data) — no LLM call
    -> TickerContextPacks in parallel (per-source timeouts, 60s cache)   => SSE `context`
    -> deep questions only: planner (capabilities -> tools discovered from
       the registry) + parallel prefetch with per-call timeouts             => SSE `plan`, `progress`, `tool`
    -> Claude tool-use loop (<= MAX_TOOL_ROUNDS, deep: DEEP_MAX_TOOL_ROUNDS
       and a DEEP_MAX_TOOL_CALLS budget), streamed                          => SSE `tool`, `token`
    -> post-checks: citation ids, numeric grounding, policy                => SSE `citation`, `done`
       deep: one grounding/structure repair round, then composer.finalize
       (untraceable figures blocked, required sections, server-rendered Sources)

Events are (name, payload) tuples; the API layer turns them into SSE.  The
data sources, the LLM chain and the memory store are injected so the eval
harness can run the exact same code offline with fixtures + a scripted model.
"""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Sequence, Tuple

from app.db import database
from app.services.copilot import (composer, free_brake, linked_tools, plan_routing, planner, route_log,
                                  router as copilot_router, site_kb, site_tools)
from app.services.copilot import actions as ui_actions
from app.services.copilot.context_pack import build_pack
from app.services.copilot.memory import ConversationMemory, InMemoryStore
from app.services.copilot.models import TickerContextPack
from app.services.copilot.postcheck import run_postcheck
from app.services.copilot.prompt import (cache_call_kwargs, history_messages, prompt_cache_enabled,
                                         system_message, system_prompt, user_turn)
from app.services.copilot.registry import FactRegistry, numbers_in_text
from app.services.copilot.resolver import Resolution, TickerResolver
from app.services.copilot.telemetry import Trace
from app.services.copilot import llm_stats
from app.services.copilot.tools import ToolExecutor, context_block, lc_tools, select_tool_profile

import logging
import os

logger = logging.getLogger(__name__)
# Models that rejected prompt-cache breakpoints (process lifetime).
_CACHE_REJECTED: set = set()

MAX_TOOL_ROUNDS = int(os.getenv("COPILOT_MAX_TOOL_ROUNDS", "4"))
GROUNDING_REPAIR = os.getenv("COPILOT_GROUNDING_REPAIR", "1").lower() not in ("0", "false", "no")
DISCLAIMER = "\n\n*Informational only, not financial advice.*"
OFF_TOPIC_REPLY = ("I'm QuantTrade's markets copilot, so I can help with stocks, ETFs, company financials "
                   "and the economy, and with using QuantTrade (your plan, settings, alerts, billing). "
                   "Try asking about a ticker.")
CANNED_REPLIES = {
    "off_topic": OFF_TOPIC_REPLY,
    "greeting": ("Hi! Ask me about a stock, an ETF or the market (for example \"How did NVDA do last quarter?\"), "
                 "or about using QuantTrade: your plan, settings, alerts or billing."),
    "empty": "Ask me about a ticker, the market, or how to use QuantTrade.",
    "abuse": ("I'm here to help with markets and with using QuantTrade. Ask me about a stock or your account "
              "whenever you're ready."),
}
# canned kinds that are refusals (the UI renders them as a calm info panel)
CANNED_REFUSALS = {"off_topic", "abuse"}
SITE_LLM_LANES = ("site_help", "account")

NEEDS_FILINGS = re.compile(
    r"\b(risk|risks|10-?k|10-?q|8-?k|filing|filings|guidance|guide[ds]?|segment|customer|customers|"
    r"concentration|business model|competition|competitor|litigation|lawsuit|md&a|capex|capital expenditure|"
    r"outlook|product|products|disclos\w*|supplier|exposure|sensitivity|strategy|management said|"
    r"rate sensitivity|net interest)\b", re.I)

Event = Tuple[str, Dict[str, Any]]


@dataclass
class CopilotRequest:
    message: str
    user_id: int
    symbol: Optional[str] = None
    conversation_id: Optional[str] = None
    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    # evaluation run (scripts/run_institutional_eval.py --live): every AI call is
    # charged to the eval budget only (ai_guard LLM_EVAL_DAILY_BUDGET_USD), never
    # to the system or user budgets. Not settable from the public API.
    eval: bool = False


@dataclass
class LLMHandle:
    provider: str
    model: str
    make: Callable[[], Any]          # -> LangChain chat model (bind_tools + astream)


def default_llm_chain(deep: bool = False, tier: Optional[str] = None, is_eval: bool = False,
                      model_tier: Optional[str] = None, user_id: Optional[int] = None,
                      decision: Optional[plan_routing.ChainDecision] = None) -> List[LLMHandle]:
    """Configured provider chain for a router model tier (fast = Haiku first,
    standard = the answer chain, deep = copilot_deep_candidates(): COPILOT_MODEL_DEEP
    first when set and the user tier may use it, pro / admin / eval).  Deep
    questions get the larger LLM_MAX_TOKENS_DEEP cap.  model_tier None keeps
    the pre-router behaviour (deep -> deep chain, else standard)."""
    from app.services.agentic.bedrock_client import build_copilot_llm
    if model_tier is None:
        model_tier = "deep" if deep else "standard"
    if decision is None:
        decision = plan_routing.decide(model_tier, user_tier=tier, user_id=user_id, is_eval=is_eval)
    cands = decision.candidates
    first_is_free = (decision.bucket == plan_routing.FREE_MODEL and bool(cands) and decision.free_model is not None
                     and cands[0].model == decision.free_model)

    def make(c, i):
        # the free-model token cap follows the routing decision, not the model id: a paid request, or a fallback
        # candidate that happens to be the same model, never gets it
        extra = {"free_cap": True} if (i == 0 and first_is_free) else {}
        return lambda: build_copilot_llm(c, deep=deep, **extra)
    return [LLMHandle(c.provider, c.model, make(c, i)) for i, c in enumerate(cands)]


def deep_token_cap(base_cap: int) -> int:
    try:
        return max(base_cap, int(os.getenv("LLM_MAX_TOKENS_DEEP", "6144")))
    except ValueError:
        return base_cap


class ModelRefusal(RuntimeError):
    """The model ended its turn with stop_reason "refusal" (5.5-family safety
    classifiers); the engine retries the question on the next chain entry."""


_REFUSAL_STOPS = ("refusal",)


def refusal_stop(msg: Any) -> Optional[str]:
    """stop_reason of a refused turn (Anthropic ``stop_reason`` / Bedrock
    Converse ``stopReason``), else None."""
    meta = getattr(msg, "response_metadata", None) or {}
    for k in ("stop_reason", "stopReason"):
        v = str(meta.get(k) or "").lower()
        if v in _REFUSAL_STOPS:
            return v
    return None


def chunk_text(chunk: Any) -> str:
    content = getattr(chunk, "content", chunk)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content
                       if isinstance(b, dict) and b.get("type") in ("text", "text_delta"))
    return ""


def structured_compat(pack: TickerContextPack) -> Optional[Dict[str, Any]]:
    """Legacy `structured_data` payload for the existing snapshot cards."""
    out: Dict[str, Any] = {"symbol": pack.ticker}
    q, f = pack.quote, pack.fundamentals
    if q:
        out["quote"] = {"price": q.price, "change": q.change, "change_percent": q.change_percent,
                        "volume": q.volume, "high": q.day_high, "low": q.day_low, "open": None,
                        "previous_close": q.previous_close, "data_source": q.source}
    if f and any(v is not None for k, v in f.model_dump().items() if k not in ("id", "kind", "source", "as_of", "ticker")):
        out["fundamentals"] = {k: v for k, v in {
            "market_cap": f.market_cap, "pe_ratio": f.pe_ratio, "forward_pe": f.forward_pe,
            "peg_ratio": f.peg_ratio, "price_to_book": f.price_to_book, "eps": f.eps_ttm, "beta": f.beta,
            # percentage points, like /enhanced/fundamentals (27.6 == 27.6 %)
            "dividend_yield": f.dividend_yield_pct,
            "week_52_high": f.week_52_high,
            "week_52_low": f.week_52_low, "profit_margin": f.profit_margin_pct,
            "operating_margin": f.operating_margin_pct, "roe": f.roe_pct, "debt_to_equity": f.debt_to_equity,
            "current_ratio": f.current_ratio, "target_price": f.target_price,
            "recommendation": f.recommendation, "revenue": f.revenue_ttm}.items() if v is not None}
        out["company"] = {k: v for k, v in {"name": f.company_name or pack.name, "sector": f.sector,
                                            "industry": f.industry, "market_cap": f.market_cap}.items() if v}
    return out if len(out) > 1 else None


class CopilotEngine:
    def __init__(self, db, *, sources=None, llm_chain: Optional[Sequence[LLMHandle]] = None,
                 memory_store=None, use_pack_cache: bool = True,
                 extra_tools: Optional[Dict[str, Dict[str, Any]]] = None,
                 chain_factory: Optional[Callable[[Optional[str], bool], Sequence[LLMHandle]]] = None,
                 account_loader: Optional[Callable[[int, Optional[str]], Any]] = None,
                 route_classifier: Optional[Callable[[str], Any]] = None):
        if sources is None:
            from app.services.copilot.sources import LiveSources
            sources = LiveSources()
        if memory_store is None:
            from app.services.copilot.memory import RedisMemoryStore
            memory_store = RedisMemoryStore()
        self.db = db
        self.sources = sources
        self.llm_chain = list(llm_chain) if llm_chain is not None else None
        self.memory = memory_store
        self.use_pack_cache = use_pack_cache
        self.extra_tools = dict(extra_tools or {})     # per-engine plugins (eval: recorded tools)
        self.last_plan: Optional[planner.Plan] = None
        self.resolver = TickerResolver(db)
        self.last_trace: Dict[str, Any] = {}
        self.last_messages: List[Any] = []
        # chain_factory(model_tier, deep) -> handles: overrides the configured
        # chain per router tier (llm_chain, when given, wins for every tier).
        self.chain_factory = chain_factory
        # account_loader(user_id, tier) -> AccountFact (async or sync); default
        # reads billing + ai_guard (site_tools.load_account).
        self.account_loader = account_loader
        self.route_classifier = route_classifier
        self.last_route: Optional[copilot_router.Route] = None
        self.last_registry: Optional[FactRegistry] = None

    # ── helpers ──────────────────────────────────────────────────────────────
    def _finish(self, trace: Trace, route: Optional[copilot_router.Route], **log: Any) -> Dict[str, Any]:
        """Finish the trace and write the route decision (copilot_route_events)."""
        bucket = trace.data.get("plan_bucket")
        if bucket:
            model, head = log.get("model"), trace.data.get("chain_head")
            trace.set(answered_by=model, fallback=bool(model and head and model != head),
                      postcheck_ok=log.get("postcheck_ok"), truncated=bool(trace.data.get("truncated")))
        data = trace.finish()
        self.last_trace = data
        if bucket:
            err = data.get("error")
            counted = err not in ("quota", "no_llm")
            failover = bool(data.get("fallback")) and bucket == plan_routing.FREE_MODEL
            free_brake.record(bucket, answered=bool(not err and log.get("model") and not failover),
                              postcheck_ok=log.get("postcheck_ok"), error=bool(counted and (err or failover)),
                              truncated=bool(data.get("truncated")),
                              applicable=not (route is not None and route.lane in copilot_router.SITE_LANES))
        if route is not None:
            log.setdefault("error", data.get("error"))
            log.setdefault("refusal", data.get("refusal"))
            route_log.record(route, data, **log)
        return data

    async def _canned(self, trace: Trace, req: CopilotRequest, text: str, refusal: Optional[str],
                      mem: ConversationMemory, conversation_id: str,
                      route: Optional[copilot_router.Route] = None,
                      actions: Sequence[Dict[str, Any]] = ()) -> AsyncIterator[Event]:
        if route is not None:
            yield "route", route.event(None)
        for a in actions:
            yield "action", a
        trace.mark("first_token")
        yield "token", {"text": text}
        trace.set(refusal=refusal, model=None)
        mem.turns += [{"role": "user", "content": req.message}, {"role": "assistant", "content": text}]
        if route is not None:
            mem.lane = route.lane
            mem.last_action = actions[-1] if actions else None
        await self.memory.save(req.user_id, conversation_id, mem)
        data = self._finish(trace, route)
        yield "done", {"request_id": req.request_id, "conversation_id": conversation_id, "model": None,
                       "provider": None, "refusal": refusal, "final_text": text, "citations": [],
                       "latency_ms": data["stages_ms"], "postcheck": None, "usage": {"llm_calls": 0},
                       "route": route.event(None) if route is not None else None,
                       "actions": list(actions)}

    async def _signals(self, req: CopilotRequest) -> copilot_router.RouteSignals:
        """Live router inputs: user tier, remaining token budget, global pause,
        circuit breakers (only for the configured chain; an injected chain is
        what it is)."""
        from app.services import ai_guard
        ctx = ai_guard.current_context()
        sig = copilot_router.RouteSignals(
            user_tier=ctx.tier if ctx else None, is_eval=bool(req.eval or (ctx and ctx.is_eval)),
            circuit_open=copilot_router.default_circuit_open if self.llm_chain is None else None)
        if ctx is not None and ctx.user_id and not ctx.system and not ctx.is_eval:
            try:
                u = await asyncio.wait_for(asyncio.to_thread(
                    ai_guard.usage_summary, ctx.user_id, ctx.tier, ctx.limits_override), 1.0)
                sig.tokens_remaining = u.get("tokens_remaining")
                sig.tokens_limit = u.get("tokens_limit")
                sig.budget_paused = bool(u.get("paused"))
            except Exception:  # noqa: BLE001 - signals never fail a request
                pass
        return sig

    async def _account(self, user_id: int, tier: Optional[str]):
        loader = self.account_loader
        if loader is None:
            return await site_tools.load_account_async(self.db, user_id, tier)
        out = loader(user_id, tier)
        if asyncio.iscoroutine(out):
            out = await out
        return out

    @staticmethod
    def _site_action_text(action: Dict[str, Any]) -> str:
        if action["type"] == "set_theme":
            return (f"Done: {action['theme']} mode is on. Use **Undo** in the notice if you change your mind, "
                    f"or switch it any time in Settings > Appearance.")
        return f"Tap **{action['label']}** below to go there."

    # ── main ─────────────────────────────────────────────────────────────────
    async def run(self, req: CopilotRequest) -> AsyncIterator[Event]:
        from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
        conversation_id = req.conversation_id or str(uuid.uuid4())
        if req.eval:
            from app.services import ai_guard
            cur = ai_guard.current_context()
            if cur is None or not cur.is_eval:
                ai_guard.set_context(ai_guard.eval_guard_context("copilot_eval"))
        trace = Trace(req.request_id, req.user_id)
        trace.set(conversation_id=conversation_id, question_chars=len(req.message or ""))
        deep = planner.is_deep(req.message)
        trace.set(deep=deep)

        with trace.stage("memory"):
            try:
                mem = await asyncio.wait_for(self.memory.load(req.user_id, conversation_id), 2.0)
            except Exception:
                mem = ConversationMemory()

        with trace.stage("resolve"):
            res: Resolution = await asyncio.to_thread(
                self.resolver.resolve, req.message, req.symbol, mem.tickers,
                planner.DEEP_MAX_TICKERS if deep else None)
        trace.set(tickers=res.symbols, unknown=res.unknown, ticker_sources=[t.source for t in res.tickers])

        # ── route ───────────────────────────────────────────────────────────
        with trace.stage("route"):
            signals = await self._signals(req)
            route = await copilot_router.decide_async(
                req.message, res, prev_lane=mem.lane or None, last_action=mem.last_action, signals=signals,
                deep=deep, classifier=self.route_classifier)
        self.last_route = route
        site = route.lane in SITE_LLM_LANES
        deep = route.lane == "deep"
        trace.set(route={"lane": route.lane, "tier": route.model_tier, "reason": route.reason,
                         "tool_profile": route.tool_profile, "cache_policy": route.cache_policy,
                         "adjustments": list(route.adjustments)}, deep=deep)
        if route.lane in copilot_router.SITE_LANES:
            yield "intent", {"intent": route.lane, "symbol": None, "symbols": [], "unknown": []}
        else:
            yield "intent", {"intent": "stock_analysis" if res.tickers else "text",
                             "symbol": res.primary.symbol if res.primary else None, "symbols": res.symbols,
                             "unknown": res.unknown}

        # HOOK(answer_cache): a semantic answer cache (separate module) looks up
        # here, keyed on route.lane + route.cache_policy (never for site_action /
        # "never" / per-user policies across users) and short-circuits on a hit.
        # route_log records cache_status ("none" until it exists).

        if route.lane == "canned":
            kind = route.canned or "off_topic"
            async for ev in self._canned(trace, req, CANNED_REPLIES.get(kind, OFF_TOPIC_REPLY),
                                         kind if kind in CANNED_REFUSALS else None, mem, conversation_id, route):
                yield ev
            return
        if route.lane == "site_action" and route.action:
            async for ev in self._canned(trace, req, self._site_action_text(route.action), None, mem,
                                         conversation_id, route, actions=[route.action]):
                yield ev
            return
        if not site and not res.tickers and not res.finance_related:
            async for ev in self._canned(trace, req, OFF_TOPIC_REPLY, "off_topic", mem, conversation_id, route):
                yield ev
            return
        if not site and not res.tickers and res.unknown:
            names = ", ".join(res.unknown[:3])
            text = (f"I couldn't find **{names}** in our symbol universe, so I have no price, filings or "
                    f"financials for it. Check the ticker spelling (share classes look like BRK.B), or tell "
                    f"me the company name.")
            async for ev in self._canned(trace, req, text, "unknown_ticker", mem, conversation_id, route):
                yield ev
            return

        # ── context packs (finance) / help articles + account (site) ────────
        filings_q = req.message if NEEDS_FILINGS.search(req.message or "") else None
        packs: Dict[str, TickerContextPack] = {}
        registry = FactRegistry()
        self.last_registry = registry
        site_blocks: List[str] = []
        site_actions: List[Dict[str, Any]] = []
        built: List[TickerContextPack] = []
        from app.services import ai_guard as _guard
        _ctx = _guard.current_context()
        if site:
            with trace.stage("site_kb"):
                query = req.message
                if route.reason.startswith("follow-up"):
                    prev_q = next((t["content"] for t in reversed(mem.turns) if t.get("role") == "user"), "")
                    query = f"{prev_q} {req.message}"
                kb = site_tools.kb_facts(query, 2)
                registry.add_all(kb)
                if kb:
                    site_blocks.append(context_block("site_kb", site_kb.kb_version(), site_tools.kb_payload(kb)))
                    hit = site_kb.best(query)
                    if hit is not None and route.lane == "site_help":
                        for link in hit.article.links[:2]:
                            a = (ui_actions.open_settings(link["path"].split("#", 1)[1]) if "#" in link["path"]
                                 else ui_actions.navigate(link["path"], f"Open {link['label']}"))
                            if a is not None:
                                site_actions.append(a)
                trace.docs([f.id for f in kb])
            if route.lane == "account":
                with trace.stage("account"):
                    try:
                        acct = await asyncio.wait_for(self._account(req.user_id, _ctx.tier if _ctx else None), 5.0)
                        registry.add(acct)
                        site_blocks.append(context_block("account", acct.as_of, site_tools.compact_fact(acct)))
                    except Exception as e:  # noqa: BLE001 - the model can still call account_status
                        trace.set(account_error=type(e).__name__)
            for a in site_actions:
                yield "action", a
        else:
            with trace.stage("context"):
                built = list(await asyncio.gather(*[
                    build_pack(rt, self.sources, filings_query=filings_q, use_cache=self.use_pack_cache)
                    for rt in res.tickers]))
        for p in built:
            packs[p.ticker] = p
            registry.add_all(p.facts())
            # names / identity notes are context too ("S&P 500", "merged in 2025")
            registry.extra_numbers += numbers_in_text(f"{p.name or ''} {p.identity.note or ''}")
            trace.docs([c.id for c in p.filings])
            yield "context", p.summary()
            sd = structured_compat(p)
            if sd:
                yield "structured_data", sd
        trace.set(pack_errors={p.ticker: p.errors for p in built}, pack_cached=[p.ticker for p in built if p.cached])

        if not site and res.tickers and all(p.is_empty() and p.identity.status == "ok" for p in built):
            text = (f"I don't have any market data, filings or financials for "
                    f"{', '.join(res.symbols)} right now, so I can't answer without guessing. "
                    f"Try again shortly or ask about another ticker.")
            async for ev in self._canned(trace, req, text, "no_data", mem, conversation_id, route):
                yield ev
            return

        # ── generation: tool-use loop ───────────────────────────────────────
        notes = [] if site else [f"{rt.symbol}: {rt.identity.note}" for rt in res.tickers if rt.identity.note]
        if res.unknown and not site:
            notes.append(f"Not found in symbol universe: {', '.join(res.unknown)}")
        async def pack_builder(rt):
            return await build_pack(rt, self.sources, use_cache=self.use_pack_cache)

        tool_extra = dict(self.extra_tools)
        if site:
            tier_now = _ctx.tier if _ctx else None
            tool_extra.update(site_tools.site_plugins(lambda: self._account(req.user_id, tier_now)))
        elif req.user_id and database.SessionLocal is not None:
            tool_extra.update(linked_tools.linked_plugins(req.user_id, database.SessionLocal))
        executor = ToolExecutor(self.sources, registry, self.resolver, packs, pack_builder,
                                timeout_s=planner.DEEP_TOOL_TIMEOUT_S if deep else None,
                                extra=tool_extra)

        # ── deep: plan + parallel prefetch ──────────────────────────────────
        plan: Optional[planner.Plan] = None
        extra_blocks: List[str] = []
        tool_calls_used = 0
        if deep:
            with trace.stage("plan"):
                plan = planner.build_plan(req.message, res.symbols, self.extra_tools)
            self.last_plan = plan
            yield "plan", plan.event()
            t_pf = time.perf_counter()
            with trace.stage("prefetch"):
                async for kind, data in planner.prefetch(plan, executor):
                    if kind == "progress":
                        yield "progress", data
                        if data["status"] == "running":
                            yield "tool", {"name": data["tool"], "args": data.get("args", {}),
                                           "status": "running", "id": data["id"], "label": data["label"]}
                        continue
                    call, facts, is_err = data["call"], data["facts"], data["is_error"]
                    tool_calls_used += 1
                    trace.tool(call.tool, call.args, int((time.perf_counter() - t_pf) * 1000), not is_err, len(facts))
                    trace.docs([f.id for f in facts if f.kind == "filing"])
                    if not is_err:
                        extra_blocks.append(data["content"])
                    yield "tool", {"name": call.tool, "args": call.args, "id": data["id"], "label": call.label,
                                   "status": "error" if is_err else "done", "facts": len(facts),
                                   "fact_ids": [f.id for f in facts][:20],
                                   "error": data["content"] if is_err else None}
            now_s = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
            extra_blocks.insert(0, context_block("plan", now_s, plan.llm_payload()))
            trace.set(plan=[{"cap": s.capability, "status": s.status, "tools": s.tools} for s in plan.steps])
            yield "plan", plan.event()

        if site:
            extra_blocks = site_blocks + extra_blocks
        messages: List[Any] = [SystemMessage(system_prompt(deep, site=site))]
        for role, content in history_messages(mem.turns):
            messages.append(HumanMessage(content) if role == "human" else _ai(content))
        messages.append(HumanMessage(user_turn(req.message, built, notes=notes, extra_blocks=extra_blocks)))

        if self.llm_chain is not None:
            chain = list(self.llm_chain)
        elif self.chain_factory is not None:
            chain = list(self.chain_factory(route.model_tier, deep))
        else:
            is_eval_req = bool(req.eval or (_ctx and _ctx.is_eval))
            decision = None
            try:
                decision = plan_routing.decide(route.model_tier or ("deep" if deep else "standard"),
                                               user_tier=_ctx.tier if _ctx else None, user_id=req.user_id,
                                               is_eval=is_eval_req)
            except Exception:  # noqa: BLE001 - routing never fails a request: today's chain
                logger.exception("plan routing failed; using the normal chain")
                decision = plan_routing.ChainDecision(
                    copilot_router.tier_candidates(route.model_tier or ("deep" if deep else "standard"),
                                                   user_tier=_ctx.tier if _ctx else None, is_eval=is_eval_req))
            chain = default_llm_chain(deep, tier=_ctx.tier if _ctx else None, is_eval=is_eval_req,
                                      model_tier=route.model_tier, user_id=req.user_id, decision=decision)
            if decision is not None and plan_routing.free_model():
                # feature on only: with COPILOT_FREE_MODEL unset the trace is exactly what main logs
                trace.set(plan_bucket=decision.bucket, free_model=decision.free_model,
                          free_brake_open=decision.braked)
        if not chain:
            llm_stats.stats.record(provider=None, model=None, ok=False, error="no LLM provider configured")
            top_id = next((fid for fid in registry.facts if fid.startswith("kb:")), None) if site else None
            art = site_kb.get_article(top_id[3:]) if top_id else None
            if art is not None and route.lane == "site_help":
                # the help article itself is the answer when no model is configured
                async for ev in self._canned(trace, req, art.render(), None, mem, conversation_id, route,
                                             actions=site_actions):
                    yield ev
                return
            yield "error", {"message": "No LLM provider is configured."}
            trace.set(error="no_llm"); self._finish(trace, route)
            return
        if trace.data.get("plan_bucket"):
            trace.set(chain_head=chain[0].model)
        yield "route", route.event(chain[0].model)

        parts: List[str] = []
        used: Optional[LLMHandle] = None
        emitted = False
        rounds = 0
        llm_calls = 0
        from app.services import ai_guard
        base_cap = ai_guard.io_caps()["max_tokens_sonnet"]
        meter = ai_guard.StreamMeter(deep_token_cap(base_cap) if deep else base_cap)
        # one of three fixed, byte-stable tool sets (cacheable prefix), see tools.TOOL_PROFILES
        tool_profile = route.tool_profile or select_tool_profile(req.message, deep)
        tools = lc_tools(tool_extra, profile=tool_profile)
        trace.set(tool_profile=tool_profile, tools_bound=len(tools))
        max_rounds = planner.DEEP_MAX_TOOL_ROUNDS if deep else MAX_TOOL_ROUNDS
        bound_llm = None
        call_kw: Dict[str, Any] = {}
        t_gen = time.perf_counter()
        first_token_ms: Optional[float] = None
        base_messages = len(messages)
        cut_by_cap = False               # answer cut by the token cap (stop_reason max_tokens / output meter)
        refused: List[str] = []          # models that refused this question (answer re-run on the next)

        for idx, handle in enumerate(chain):
            cache_on = False
            try:
                llm = handle.make().bind_tools(tools)
                used = handle
                bound_llm = llm
                # Provider-specific system message + cache breakpoints (no-op
                # for OpenAI / OpenRouter / scripted models).
                cache_on = prompt_cache_enabled(handle.provider) and handle.model not in _CACHE_REJECTED
                messages[0] = system_message(handle.provider, cache=cache_on, deep=deep, site=site)
                call_kw = cache_call_kwargs(handle.provider, cache=cache_on)
                trace.set(prompt_cache=cache_on, chain_index=idx)
                for rnd in range(max_rounds + 1):
                    rounds = rnd + 1
                    full = None
                    llm_calls += 1
                    with trace.stage(f"llm_round_{rnd}"):
                        async for chunk in llm.astream(messages, **call_kw):
                            t = chunk_text(chunk)
                            if t:
                                if not emitted:
                                    trace.mark("first_token")
                                    first_token_ms = (time.perf_counter() - t_gen) * 1000
                                emitted = True
                                parts.append(t)
                                yield "token", {"text": t}
                                if not meter.add(t):
                                    cut_by_cap = True
                                    break
                            full = chunk if full is None else full + chunk
                    if full is not None:
                        trace.usage(full)
                        if (getattr(full, "response_metadata", None) or {}).get("stop_reason") in ("max_tokens", "length"):
                            cut_by_cap = True
                    if full is not None and refusal_stop(full):
                        raise ModelRefusal(f"{handle.model} stop_reason=refusal")
                    calls = list(getattr(full, "tool_calls", None) or [])
                    if not calls:
                        break
                    if rnd == max_rounds:
                        note = "\n\n_(Stopped after the maximum number of data lookups.)_"
                        parts.append(note)
                        yield "token", {"text": note}
                        break
                    messages.append(full)
                    allowed = len(calls)
                    if deep:
                        allowed = max(0, min(len(calls), planner.DEEP_MAX_TOOL_CALLS - tool_calls_used))
                    tool_calls_used += allowed
                    for c in calls[:allowed]:
                        plug = executor.plugin(c["name"]) or {}
                        label = planner.progress_label(c["name"], c.get("args", {}), plug.get("spec"),
                                                       plug.get("progress"))
                        if deep:
                            yield "progress", {"label": label, "status": "running", "tool": c["name"], "id": c.get("id")}
                        yield "tool", {"name": c["name"], "args": c.get("args", {}), "status": "running",
                                       "id": c.get("id"), "label": label}
                    t_tools = time.perf_counter()
                    results = await asyncio.gather(
                        *[executor.run(c["name"], c.get("args", {})) for c in calls[:allowed]],
                        *[_over_budget() for _ in calls[allowed:]])
                    ms = int((time.perf_counter() - t_tools) * 1000)
                    trace.data["stages_ms"]["tools"] = trace.data["stages_ms"].get("tools", 0) + ms
                    for c, (content, facts, is_err) in zip(calls, results):
                        trace.tool(c["name"], c.get("args", {}), ms, not is_err, len(facts))
                        trace.docs([f.id for f in facts if f.kind == "filing"])
                        messages.append(ToolMessage(content=content, tool_call_id=c.get("id") or c["name"],
                                                    status="error" if is_err else "success"))
                        yield "tool", {"name": c["name"], "args": c.get("args", {}), "id": c.get("id"),
                                       "status": "error" if is_err else "done", "facts": len(facts),
                                       "fact_ids": [f.id for f in facts][:20],
                                       "error": content if is_err else None}
                        if deep:
                            yield "progress", {"tool": c["name"], "id": c.get("id"), "facts": len(facts),
                                               "status": "error" if is_err else "done",
                                               "label": c["name"].replace("_", " "),
                                               "error": content[:200] if is_err else None}
                    if parts and not parts[-1].endswith("\n"):
                        parts.append("\n\n")
                        yield "token", {"text": "\n\n"}
                break
            except ai_guard.AIQuotaError as e:
                yield "error", {"message": e.detail, "status": e.status_code}
                trace.set(error="quota"); self._finish(trace, route)
                return
            except ModelRefusal:
                # Safety classifier declined: retry the whole question on the next
                # model (deep Opus 5.5 -> Sonnet).  Drop this model's turns (its
                # thinking blocks are bound to it) and any partial text; the
                # replacement answer is sent as final_text in `done`.
                refused.append(handle.model)
                trace.data.setdefault("provider_errors", []).append(f"{handle.provider}:{handle.model}:refusal")
                del messages[base_messages:]
                parts.clear()
                rounds = 0
                if idx == len(chain) - 1:
                    llm_stats.stats.record(provider=handle.provider, model=handle.model, ok=False,
                                           latency_ms=(time.perf_counter() - t_gen) * 1000,
                                           first_token_ms=first_token_ms, error="refusal")
                    yield "error", {"message": "The model declined to answer this question."}
                    trace.set(error="refusal", refused=refused); self._finish(trace, route)
                    return
                continue
            except Exception as e:
                trace.data.setdefault("provider_errors", []).append(f"{handle.provider}:{handle.model}:{type(e).__name__}")
                if (cache_on and not emitted and rounds <= 1 and "cach" in str(e).lower()
                        and handle.model not in _CACHE_REJECTED):
                    # Model/endpoint rejected the cache breakpoints: remember
                    # that and retry the same model once without them.
                    logger.warning("prompt caching rejected by %s:%s (%s); retrying uncached",
                                   handle.provider, handle.model, str(e)[:160])
                    _CACHE_REJECTED.add(handle.model)
                    chain.insert(idx + 1, handle)
                    continue
                if emitted or rounds > 1 or idx == len(chain) - 1:
                    llm_stats.stats.record(provider=handle.provider, model=handle.model, ok=False,
                                           latency_ms=(time.perf_counter() - t_gen) * 1000,
                                           first_token_ms=first_token_ms, error=type(e).__name__)
                    yield "error", {"message": f"The language model failed ({type(e).__name__}). Please retry."}
                    trace.set(error=type(e).__name__)
                    self._finish(trace, route, model=handle.model, provider=handle.provider)
                    return
                continue          # fall through to the next provider (nothing streamed yet)

        self.last_messages = messages
        llm_stats.stats.record(provider=used.provider if used else None, model=used.model if used else None,
                               ok=True, latency_ms=(time.perf_counter() - t_gen) * 1000,
                               first_token_ms=first_token_ms)
        streamed = "".join(parts).strip()       # exactly what the client has received as tokens
        if trace.data.get("plan_bucket"):       # feature on: an empty or cut answer is a failure the brake must see
            trace.set(truncated=bool(cut_by_cap or not streamed))
        answer = streamed or "I couldn't produce an answer from the available data."
        repaired = False
        if deep and GROUNDING_REPAIR and bound_llm is not None:
            untraced = composer.untraceable(answer, registry, req.message)
            missing = [m for m in composer.missing_sections(answer) if m != "sources"]
            if untraced or missing:
                yield "progress", {"label": "Verifying every figure against tool outputs", "status": "running",
                                   "id": "verify"}
                rep_msgs = list(messages) + [_ai(answer), HumanMessage(
                    composer.repair_instruction(untraced, missing, plan))]
                fixed: List[str] = []
                try:
                    llm_calls += 1
                    with trace.stage("llm_repair"):
                        rfull = None
                        async for chunk in bound_llm.astream(rep_msgs, **call_kw):
                            rfull = chunk if rfull is None else rfull + chunk
                            t = chunk_text(chunk)
                            if t:
                                fixed.append(t)
                        if rfull is not None:
                            trace.usage(rfull)
                except Exception as e:                  # keep the original; finalize still blocks
                    trace.data.setdefault("provider_errors", []).append(f"repair:{type(e).__name__}")
                new = "".join(fixed).strip()
                if new:
                    answer, repaired = new, True
                yield "progress", {"label": "Verifying every figure against tool outputs", "status": "done",
                                   "id": "verify"}
            trace.set(repair_untraced=len(untraced), repair_missing=missing, repaired=repaired)
        with trace.stage("postcheck"):
            pc = (composer.finalize(answer, registry, req.message, plan) if deep
                  else run_postcheck(answer, registry, req.message))
        final = pc.text
        if not site and "not financial advice" not in final.lower():
            final += DISCLAIMER
            if not pc.changed and not repaired:
                yield "token", {"text": DISCLAIMER}
        # an empty model turn streamed nothing, so the fallback must be sent as final_text;
        # after a refusal the client holds the refused model's partial tokens
        changed = (final != streamed) and (pc.changed or repaired or not streamed) or (bool(refused) and emitted)

        citations = []
        for n, fid in enumerate(pc.cited_ids, 1):
            f = registry.get(fid)
            if f is not None:
                c = {"n": n, **f.ui()}
                citations.append(c)
                yield "citation", c

        mem.turns += [{"role": "user", "content": req.message}, {"role": "assistant", "content": final[:4000]}]
        if not site:
            mem.tickers = res.symbols or mem.tickers
        mem.lane = route.lane
        mem.last_action = None
        try:
            await asyncio.wait_for(self.memory.save(req.user_id, conversation_id, mem), 2.0)
        except Exception:
            pass

        trace.set(model=used.model if used else None, provider=used.provider if used else None,
                  refused=refused or None, rounds=rounds, llm_calls=llm_calls, output_tokens_est=meter.tokens,
                  cited=pc.cited_ids, invalid_citations=pc.invalid_citations,
                  unverified_numbers=pc.unverified_numbers, policy_flags=pc.policy_flags)
        postcheck_ok = not (pc.unverified_numbers or pc.invalid_citations or pc.policy_flags or pc.leak_blocked
                            or getattr(pc, "removed_numbers", None))
        # HOOK(answer_cache): store here when postcheck_ok and route.cache_policy allows it.
        data = self._finish(trace, route, model=used.model if used else None,
                            provider=used.provider if used else None, postcheck_ok=postcheck_ok)
        yield "done", {
            "request_id": req.request_id, "conversation_id": conversation_id,
            "model": used.model if used else None, "provider": used.provider if used else None,
            "final_text": final if changed else None, "answer_replaced": changed,
            "citations": citations, "postcheck": pc.summary(), "latency_ms": data["stages_ms"],
            "usage": {"llm_calls": llm_calls, "tool_rounds": max(0, rounds - 1),
                      "tool_calls": len(data["tools"]), "output_tokens_est": meter.tokens},
            "refusal": None,
            "deep": deep,
            "plan": plan.event() if plan is not None else None,
            "route": route.event(used.model if used else None),
            "actions": site_actions,
        }


async def _over_budget():
    return ("tool budget exhausted for this question; answer with the data already returned and say "
            "which computations were not run", [], True)


def _ai(content: str):
    from langchain_core.messages import AIMessage
    return AIMessage(content)
