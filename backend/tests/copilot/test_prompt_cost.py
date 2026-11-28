"""Copilot token cost: prompt budget, compact payload, prompt caching, and
cache-aware usage accounting in ai_guard.  No real LLM is called."""
from __future__ import annotations

import asyncio
import json

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.services import ai_guard
from app.services.ai_guard import GuardContext
from app.services.copilot.evalkit import FixtureSources, ScriptedLLM, fixture_db
from app.services.copilot.prompt import (cache_call_kwargs, history_messages, system_message,
                                         system_prompt, user_turn)
from app.services.copilot.tools import CORE_TOOLS, TOOL_PROFILES, lc_tools, select_tool_profile
from .prod_like import prod_like_history, prod_like_pack

QUESTION = "What is Apple's P/E and how did revenue grow last quarter?"


def _est(s: str) -> int:
    return ai_guard.estimate_tokens(s)          # char/4, the guard's own estimator


def _prompt_parts(with_filings: bool):
    """The prompt the engine really sends for QUESTION: a simple (non-deep)
    question binds the fixed ``core`` tool profile, not all 38 tool schemas."""
    pack = prod_like_pack(with_filings=with_filings)
    profile = select_tool_profile(QUESTION, deep=False)
    assert profile == "core"
    prefix = system_prompt() + json.dumps(lc_tools(profile=profile), separators=(",", ":"))
    hist = "".join(c for _, c in history_messages(prod_like_history()))
    turn = user_turn(QUESTION, [pack])
    return prefix, hist, turn


# ── prompt budget ────────────────────────────────────────────────────────────
# Before the trim a production-sized AAPL pack + history was ~8.2k tokens per
# model call (~10.1k with filing passages), re-sent on every tool round.
#
# Re-baselined 2026-11 (tool profiles).  The 4.6k / 6.0k totals were set when
# the prefix was ~1.2k tokens (9 tools, shorter system prompt).  Since then the
# system prompt grew to ~0.9k and the catalogue to 38 tools (~5.5k of schemas),
# so every call carried a ~6.4k prefix (totals 9.2k / 10.7k, these tests failed).
# Requests now bind one fixed tool profile; a simple question gets ``core``
# (11 tools, ~1.2k), so the prefix is ~2.1k and the totals ~5.0k / ~6.5k.
# The totals are raised to 5.2k / 6.6k: the extra ~0.4-0.6k over the old budget
# is the cached prefix (read at 0.1x, 0.05x on Sonnet 5.5).  The UNCACHED
# budgets, which drive cost, are unchanged (3.4k / 4.8k).

@pytest.mark.parametrize("with_filings,budget,uncached_budget", [(False, 5200, 3400), (True, 6600, 4800)])
def test_representative_aapl_prompt_stays_under_budget(with_filings, budget, uncached_budget):
    prefix, hist, turn = _prompt_parts(with_filings)
    total = _est(prefix) + _est(hist) + _est(turn)
    assert total <= budget, f"prompt {total} tokens > {budget}"
    # the part that is not served from the prompt cache
    assert _est(hist) + _est(turn) <= uncached_budget
    # the cached prefix must clear Anthropic's 1024-token minimum to be cacheable at all
    assert _est(prefix) >= 1024


def test_prompt_budget_with_real_tokenizer():
    tiktoken = pytest.importorskip("tiktoken")
    enc = tiktoken.get_encoding("cl100k_base")
    prefix, hist, turn = _prompt_parts(True)
    assert len(enc.encode(prefix + hist + turn)) <= 6600      # see the re-baseline note above


def test_compact_payload_keeps_grounding():
    pack = prod_like_pack(with_filings=True)
    p = pack.llm_payload()
    shown = p["financial_statements"]
    assert [s["id"] for s in shown][:4] == [s.id for s in pack.statements if s.fiscal_quarter][:4]
    assert sum(1 for s in shown if s["period_label"].startswith("FY")) == 2
    latest = shown[0]
    assert {"revenue", "net_income", "gross_margin_pct", "revenue_yoy_pct", "period_end", "filed"} <= set(latest)
    assert "source" not in latest and "fiscal_year" not in latest and "period" not in latest
    assert "get_financials" in p["financial_statements_more"]
    assert len(p["news_last_7d"]) == 5
    assert all("url" not in n and len(n.get("summary", "")) <= 250 for n in p["news_last_7d"])
    assert all(len(c["text"]) <= 1410 and c["id"].startswith("filing:") for c in p["filing_excerpts"])
    # nulls / empty sections are dropped entirely
    assert "identity" not in p and all(v is not None for v in p.values())
    # fundamentals keep the valuation fields the evaluation asked about
    assert p["fundamentals"]["pe_ratio"] == 35.2 and p["fundamentals"]["ev_to_ebitda"] == 26.1
    # numbers are serialised without float noise but still match the registry within tolerance
    assert isinstance(latest["revenue"], int)
    assert abs(latest["revenue"] - pack.statements[0].revenue) < 1


def test_get_financials_tool_still_returns_every_period():
    from app.services.copilot.registry import FactRegistry
    from app.services.copilot.tools import ToolExecutor
    pack = prod_like_pack()
    ex = ToolExecutor(None, FactRegistry(), None, {"AAPL": pack}, None)
    content, facts, err = asyncio.run(ex.run("get_financials", {"ticker": "AAPL"}))
    assert not err and len(facts) == len(pack.statements) == 11
    assert content.count('"id":"fs:AAPL:') == 11


def test_history_is_capped():
    h = history_messages(prod_like_history())
    assert len(h) == 4 and all(len(c) <= 905 for _, c in h)


# ── prompt caching ───────────────────────────────────────────────────────────

def test_cache_breakpoints_per_provider():
    a = system_message("anthropic")
    assert isinstance(a.content, list) and a.content[0]["cache_control"] == {"type": "ephemeral"}
    assert a.content[0]["text"] == system_prompt()
    assert cache_call_kwargs("anthropic") == {"cache_control": {"type": "ephemeral"}}
    assert cache_call_kwargs("bedrock") == {"cache_control": {"type": "ephemeral"}}
    assert isinstance(system_message("bedrock").content, str)
    for p in ("openai", "openrouter", "scripted"):
        assert cache_call_kwargs(p) == {} and isinstance(system_message(p).content, str)


def test_cache_can_be_disabled(monkeypatch):
    monkeypatch.setenv("COPILOT_PROMPT_CACHE", "0")
    assert cache_call_kwargs("anthropic") == {} and isinstance(system_message("anthropic").content, str)


def test_anthropic_request_payload_has_stable_prefix_breakpoint():
    """The real langchain-anthropic payload: breakpoint on the system block
    (caches tools + system) and a second one covering the newest message;
    per-request data comes after the stable prefix.

    langchain-anthropic >= 1.4 sends the call-level ``cache_control`` as the
    top-level (automatic) cache_control field instead of tagging the last
    content block; the API places that breakpoint on the last cacheable block,
    i.e. the same position.  Either form is accepted."""
    pytest.importorskip("langchain_anthropic")
    from langchain_anthropic import ChatAnthropic
    llm = ChatAnthropic(model="claude-sonnet-5", api_key="sk-test-not-used", max_tokens=64)
    msgs = [system_message("anthropic"), HumanMessage(user_turn(QUESTION, [prod_like_pack()]))]
    payload = llm._get_request_payload(msgs, tools=lc_tools(), **cache_call_kwargs("anthropic"))
    assert payload["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "<context source=" not in json.dumps(payload["system"])
    last = payload["messages"][-1]["content"]
    block_bp = isinstance(last, list) and last[-1].get("cache_control") == {"type": "ephemeral"}
    assert block_bp or payload.get("cache_control") == {"type": "ephemeral"}
    assert [t["name"] for t in payload["tools"]] == [t["name"] for t in lc_tools()]


def test_bedrock_converse_gets_cache_points():
    pytest.importorskip("langchain_aws")
    from langchain_aws import ChatBedrockConverse
    llm = ChatBedrockConverse(model="us.anthropic.claude-sonnet-5", region_name="us-east-1",
                              aws_access_key_id="x", aws_secret_access_key="y")
    system = [{"text": system_prompt()}]
    msgs = [{"role": "user", "content": [{"text": "q"}]}]
    params = {"toolConfig": {"tools": [{"toolSpec": {"name": t["name"]}} for t in lc_tools()]}}
    llm._apply_cache_points(cache_call_kwargs("bedrock")["cache_control"], system, msgs, params)
    assert system[-1] == {"cachePoint": {"type": "default"}}
    assert msgs[-1]["content"][-1] == {"cachePoint": {"type": "default"}}
    assert params["toolConfig"]["tools"][-1] == {"cachePoint": {"type": "default"}}


class RecordingLLM(ScriptedLLM):
    def __init__(self, steps, fail_with=None):
        super().__init__(steps)
        self.kwargs = []
        self.fail_with = fail_with

    async def astream(self, messages, **kw):
        self.kwargs.append(kw)
        if self.fail_with is not None:
            err, self.fail_with = self.fail_with, None
            self.seen.append(list(messages))
            raise err
        async for ch in super().astream(messages, **kw):
            yield ch


def _run(provider, llm, model="m"):
    from app.services.copilot.engine import CopilotEngine, CopilotRequest, LLMHandle
    from app.services.copilot.memory import InMemoryStore
    eng = CopilotEngine(fixture_db(), sources=FixtureSources(), memory_store=InMemoryStore(),
                        llm_chain=[LLMHandle(provider, model, lambda: llm)], use_pack_cache=False)

    async def go():
        return [ev async for ev in eng.run(CopilotRequest(message="What is AAPL's P/E?", user_id=1))]
    return asyncio.run(go()), eng


def test_engine_sends_cache_breakpoints_every_round_for_anthropic():
    llm = RecordingLLM([{"tool_calls": [{"name": "get_quote", "args": {"ticker": "MSFT"}}]},
                        {"text": "Apple P/E is in data [fund:AAPL]."}])
    events, eng = _run("anthropic", llm)
    assert not [d for n, d in events if n == "error"]
    assert llm.kwargs == [{"cache_control": {"type": "ephemeral"}}] * 2
    for msgs in llm.seen:
        assert msgs[0].content[0]["cache_control"] == {"type": "ephemeral"}
    assert eng.last_trace["prompt_cache"] is True


def test_engine_sends_no_cache_params_to_openai():
    llm = RecordingLLM([{"text": "Apple [fund:AAPL]."}])
    _run("openai", llm)
    assert llm.kwargs == [{}] and isinstance(llm.seen[0][0].content, str)


def test_engine_retries_uncached_when_cache_points_rejected():
    from app.services.copilot import engine as eng_mod
    eng_mod._CACHE_REJECTED.discard("nocache-model")
    err = RuntimeError("ValidationException: cachePoint is not supported for this model")
    llm = RecordingLLM([{"text": "Apple [fund:AAPL]."}], fail_with=err)
    events, eng = _run("bedrock", llm, model="nocache-model")
    assert not [d for n, d in events if n == "error"]
    assert llm.kwargs[0] == {"cache_control": {"type": "ephemeral"}} and llm.kwargs[1] == {}
    assert "nocache-model" in eng_mod._CACHE_REJECTED
    eng_mod._CACHE_REJECTED.discard("nocache-model")


def test_cache_rejection_does_not_trip_bedrock_breaker():
    from app.services.agentic.bedrock_client import is_model_not_enabled_error
    assert not is_model_not_enabled_error(RuntimeError("ValidationException: cachePoint not supported by model"))


# ── cache-aware accounting ──────────────────────────────────────────────────

def _msg(um):
    return AIMessage(content="ok", usage_metadata=um)


def test_usage_breakdown_anthropic_inclusive_input():
    # langchain-anthropic: input_tokens = uncached + cache_read + cache_creation
    u = ai_guard.usage_breakdown_from_langchain(_msg({
        "input_tokens": 5300, "output_tokens": 400, "total_tokens": 5700,
        "input_token_details": {"cache_read": 1200, "cache_creation": 4000}}))
    assert (u.input_tokens, u.cache_read_tokens, u.cache_write_tokens, u.output_tokens) == (100, 1200, 4000, 400)


def test_usage_breakdown_bedrock_exclusive_input():
    # langchain-aws passes Bedrock inputTokens through (excludes cache), totalTokens counts it
    u = ai_guard.usage_breakdown_from_langchain(_msg({
        "input_tokens": 100, "output_tokens": 400, "total_tokens": 5700,
        "input_token_details": {"cache_read": 1200, "cache_creation": 4000}}))
    assert (u.input_tokens, u.cache_read_tokens, u.cache_write_tokens) == (100, 1200, 4000)


def test_usage_breakdown_raw_anthropic_response_metadata():
    m = AIMessage(content="x", response_metadata={"usage": {
        "input_tokens": 50, "output_tokens": 10, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 0}})
    u = ai_guard.usage_breakdown_from_langchain(m)
    assert (u.input_tokens, u.cache_read_tokens, u.output_tokens) == (50, 900, 10)


def test_cost_prices_cache_reads_and_writes():
    m = "claude-sonnet-5"        # $2 / $10 per 1M
    assert ai_guard.estimate_cost(m, cache_read_tokens=1_000_000) == pytest.approx(0.2)
    assert ai_guard.estimate_cost(m, cache_write_tokens=1_000_000) == pytest.approx(2.5)
    assert ai_guard.estimate_cost(m, 1_000_000, 1_000_000) == pytest.approx(12.0)
    assert ai_guard.weighted_tokens(100, 400, 1200, 4000) == 100 + 400 + 120 + 5000


@pytest.mark.parametrize("model,pin,pout,read,write", [
    # Claude 5.5 family, per 1M tokens: input, output, cache read, cache write (5-min, 1.25x)
    ("claude-sonnet-5-5", 2.0, 10.0, 0.10, 2.50),
    ("us.anthropic.claude-sonnet-5-5", 2.0, 10.0, 0.10, 2.50),
    ("claude-opus-5-5", 4.0, 20.0, 0.20, 5.00),
    ("global.anthropic.claude-opus-5-5", 4.0, 20.0, 0.20, 5.00),
    ("claude-haiku-5-5", 0.10, 0.50, 0.01, 0.125),
    ("us.anthropic.claude-haiku-5-5", 0.10, 0.50, 0.01, 0.125),
    # unchanged rows next to them
    ("us.anthropic.claude-sonnet-5", 2.0, 10.0, 0.20, 2.50),
    ("us.anthropic.claude-sonnet-4-6", 3.0, 15.0, 0.30, 3.75),
    ("us.anthropic.claude-haiku-4-5-20251001-v1:0", 1.0, 5.0, 0.10, 1.25),
    ("claude-opus-5", 5.0, 25.0, 0.50, 6.25),
])
def test_claude_family_prices_and_cache_multipliers(model, pin, pout, read, write):
    M = 1_000_000
    assert ai_guard.estimate_cost(model, M) == pytest.approx(pin)
    assert ai_guard.estimate_cost(model, 0, M) == pytest.approx(pout)
    assert ai_guard.estimate_cost(model, cache_read_tokens=M) == pytest.approx(read)
    assert ai_guard.estimate_cost(model, cache_write_tokens=M) == pytest.approx(write)


def test_weighted_tokens_use_the_models_cache_read_rate():
    # Sonnet 5.5 reads at 0.05x, so a user is charged half the cached-prefix tokens of Sonnet 5
    assert ai_guard.weighted_tokens(0, 0, 10_000, 0, model="claude-sonnet-5-5") == 500
    assert ai_guard.weighted_tokens(0, 0, 10_000, 0, model="claude-sonnet-5") == 1000
    assert ai_guard.weighted_tokens(0, 0, 0, 1000, model="claude-opus-5-5") == 1250


def test_every_configured_model_has_a_price(monkeypatch):
    """Startup check: no configured chat / embedding model may fall through to
    the conservative fallback price (that silently mis-bills the breakers)."""
    from app.services.agentic import bedrock_client as bc
    assert bc.unpriced_configured_models() == []
    # the opt-in 5.5 upgrade ids are priced too
    for mid in ("us.anthropic.claude-sonnet-5-5", "us.anthropic.claude-opus-5-5", "claude-sonnet-5-5",
                "claude-opus-5-5", "us.anthropic.claude-haiku-5-5", "global.anthropic.claude-sonnet-5-5"):
        assert ai_guard.price_key(mid) is not None, mid
    monkeypatch.setenv("COPILOT_MODEL_DEEP", "bedrock:us.anthropic.claude-opus-5-5")
    assert "us.anthropic.claude-opus-5-5" in bc.configured_model_ids()
    assert bc.unpriced_configured_models() == []
    assert ai_guard.unpriced_models(["some-new-model-x"]) == ["some-new-model-x"]


def test_commit_charges_user_cost_equivalent_tokens():
    events = []
    ai_guard.set_persist_sink(events.append)
    ctx = GuardContext(feature="copilot", user_id=7, tier="free")
    res = ai_guard.reserve("anthropic", "claude-sonnet-5", est_input_tokens=6000, est_output_tokens=2048, ctx=ctx)
    cost = res.commit(100, 400, cache_read_tokens=1200, cache_write_tokens=4000)
    assert cost == pytest.approx((100 + 120 + 5000) / 1e6 * 2 + 400 / 1e6 * 10)
    u = ai_guard.usage_summary(7, "free")
    assert u["tokens_used"] == 5620                       # not 5700 raw tokens
    assert u["input_tokens"] == 5300 and u["output_tokens"] == 400
    assert u["cost_usd"] == pytest.approx(cost, abs=1e-4)
    assert events[-1]["input_tokens"] == 5300 and events[-1]["cost_usd"] == pytest.approx(cost, abs=1e-6)
    g = ai_guard.global_summary()
    assert g["today_spent_usd"] == pytest.approx(cost, abs=1e-4)   # global $ budget still reconciled


class _CachedChat(BaseChatModel):
    @property
    def _llm_type(self):
        return "fake-cached"

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        return ChatResult(generations=[ChatGeneration(message=_msg({
            "input_tokens": 1500, "output_tokens": 300, "total_tokens": 1800,
            "input_token_details": {"cache_read": 1400, "cache_creation": 0}}))])


def test_callback_reconciles_cache_reads():
    ctx = GuardContext(feature="copilot", user_id=8, tier="free")
    llm = _CachedChat(callbacks=[ai_guard.GuardCallbackHandler("anthropic", "claude-sonnet-5", 2048, ctx=ctx)])
    llm.invoke([SystemMessage("s"), HumanMessage("q")])
    u = ai_guard.usage_summary(8, "free")
    assert u["tokens_used"] == 100 + 140 + 300


# ── tool profiles ───────────────────────────────────────────────────────────

def test_tool_profiles_are_fixed_and_byte_stable():
    core = lc_tools(profile="core")
    assert [t["name"] for t in core] == [t["name"] for t in lc_tools() if t["name"] in CORE_TOOLS]
    assert len(core) == len(CORE_TOOLS) <= 12
    assert set(TOOL_PROFILES["core"]) < set(TOOL_PROFILES["portfolio"])
    assert len(lc_tools(profile="full")) == len(lc_tools()) >= 38
    for prof in TOOL_PROFILES:
        a = json.dumps(lc_tools(profile=prof), separators=(",", ":"))
        b = json.dumps(lc_tools(profile=prof), separators=(",", ":"))
        assert a == b                               # same bytes on every request
    # the core prefix is a fraction of the full catalogue
    assert _est(json.dumps(core)) < 0.3 * _est(json.dumps(lc_tools()))


@pytest.mark.parametrize("question,deep,profile", [
    ("What is Apple's P/E and how did revenue grow last quarter?", False, "core"),
    ("Compare NVDA and AMD margins", False, "core"),
    ("What is TSLA's beta and max drawdown?", False, "core"),
    ("How correlated is my portfolio of AAPL, MSFT and NVDA?", False, "portfolio"),
    ("Backtest an RSI strategy on SPY", False, "portfolio"),
    ("What is MSFT's DCF intrinsic value?", False, "full"),
    ("What changed in NVDA's 10-K risk factors?", False, "full"),
    ("anything", True, "full"),
])
def test_tool_profile_selection(question, deep, profile):
    assert select_tool_profile(question, deep) == profile


def test_engine_binds_the_selected_profile_without_forced_tool_choice():
    llm = RecordingLLM([{"text": "Apple P/E is in data [fund:AAPL]."}])
    bound = []
    orig = llm.bind_tools

    def spy(tools, **kw):
        bound.append((tools, kw))
        return orig(tools, **kw)
    llm.bind_tools = spy
    events, eng = _run("anthropic", llm)
    assert not [d for n, d in events if n == "error"]
    tools, kw = bound[0]
    assert [t["name"] for t in tools] == [t["name"] for t in lc_tools(profile="core")]
    assert "tool_choice" not in kw              # 5.5 models 400 on forced tool_choice
    assert eng.last_trace["tool_profile"] == "core"


# ── tier defaults fit the question allowance ────────────────────────────────

def test_free_tier_tokens_fit_its_requests(monkeypatch):
    for k in ("LLM_FREE_TOKENS_PER_DAY", "LLM_FREE_REQ_PER_DAY"):
        monkeypatch.delenv(k, raising=False)
    lim = ai_guard.tier_limits("free")
    prefix, hist, turn = _prompt_parts(True)        # core tool profile (what a simple question binds)
    out = 600
    # round 0: prefix read from cache, history + pack written; round 1 (tool
    # call): everything so far read, ~800 tokens of tool result written.
    one_round = ai_guard.weighted_tokens(0, out, _est(prefix), _est(hist) + _est(turn))
    two_rounds = one_round + ai_guard.weighted_tokens(0, out, _est(prefix + hist + turn), 800)
    per_q = (one_round + two_rounds) / 2
    reservation = _est(prefix + hist + turn) + ai_guard.io_caps()["max_tokens_sonnet"]
    assert lim["req_per_day"] * per_q + reservation <= lim["tokens_per_day"]
    # and the token cap is not so loose that it no longer bounds spend: <= 2x the allowance
    assert lim["tokens_per_day"] <= 2 * lim["req_per_day"] * two_rounds


def test_token_env_override_still_wins(monkeypatch):
    monkeypatch.setenv("LLM_FREE_TOKENS_PER_DAY", "12345")
    assert ai_guard.tier_limits("free")["tokens_per_day"] == 12345
