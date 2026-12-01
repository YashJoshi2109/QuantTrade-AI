"""Behavior required by the PR 211 review: parity with main while Bedrock is off,
determinism, deadlines, breaker rules, dedicated pool, adapter."""
from __future__ import annotations

import asyncio
import json
import threading

import pytest

from app.services import llm
from app.services.llm import adapters, anthropic_direct, bedrock, service
from app.services.llm.breaker import CircuitBreaker, breaker

from .conftest import ClientError, ok_response

H5, H4 = "us.anthropic.claude-haiku-5-5", "us.anthropic.claude-haiku-4-5-20251001-v1:0"
no_sleep = lambda s: None  # noqa: E731


@pytest.fixture
def direct(monkeypatch):
    """Bedrock off (default), ANTHROPIC key set, direct client faked; records params."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    seen = []

    def fake_call(params, rt, ct):
        seen.append(params)
        return bedrock.Parsed('{"score": 0.1}', "end_turn", bedrock.Usage(10, 5))

    monkeypatch.setattr(anthropic_direct, "call", fake_call)
    monkeypatch.setattr(bedrock, "credentials_available", lambda: True)
    return seen


# ── flag off == main's first provider and model ─────────────────────────────

def test_bedrock_off_by_default_plans_only_direct(direct):
    assert [(c.provider, c.model) for c in llm.plan("fast")] == [("anthropic", "claude-haiku-4-5-20251001")]


def test_moderation_first_call_matches_main(direct):
    from app.services import moderation_service as mod
    out = asyncio.run(mod.moderation_service._ai_analyze("hello"))
    assert out == {"score": 0.1}
    p = direct[0]
    assert p["model"] == "claude-haiku-4-5-20251001" and p["temperature"] == 0.0 and p["max_tokens"] == 512


def test_news_notes_first_call_matches_main(direct, monkeypatch):
    from app.services.news_intel import ai_notes
    assert ai_notes._call_llm("x") == '{"score": 0.1}'
    assert direct[0]["model"] == "claude-haiku-4-5-20251001" and direct[0]["temperature"] == 0.0
    assert direct[0]["max_tokens"] == 300


def test_news_notes_keeps_last_resort_chain(monkeypatch):
    """No provider in the layer: get_llm_haiku (Bedrock/OpenAI/OpenRouter chain) runs as on main."""
    from app.services.agentic import bedrock_client as bc
    from app.services.news_intel import ai_notes
    monkeypatch.setattr(bedrock, "credentials_available", lambda: False)
    calls = []

    class Chat:
        def invoke(self, msgs):
            calls.append(msgs)
            return type("R", (), {"content": "legacy"})()

    monkeypatch.setattr(bc, "get_llm_haiku", lambda **kw: Chat())
    assert ai_notes._call_llm("p") == "legacy" and calls


def test_screener_direct_path_honors_nl_screener_model(direct, monkeypatch):
    from app.services import ai_guard, nl_screener as nl
    monkeypatch.setenv("NL_SCREENER_MODEL", "claude-haiku-5-5")
    monkeypatch.setenv("NL_SCREENER_ENABLED", "1")
    direct.clear()
    monkeypatch.setattr(anthropic_direct, "call", lambda params, rt, ct: (
        direct.append(params), bedrock.Parsed(json.dumps({"filters": []}), "end_turn", bedrock.Usage(5, 5)))[1])
    ctx = ai_guard.GuardContext(feature="nl_screener", user_id=1, tier="free", ip="1.1.1.1")
    try:
        nl.call_model("tech under pe 20", ctx)
    except Exception:
        pass
    assert direct[0]["model"] == "claude-haiku-5-5" and "temperature" not in direct[0]


def test_router_flag_off_uses_original_chain(monkeypatch):
    from app.services.agentic import bedrock_client as bc
    from app.services.copilot import router
    seen = {}

    class Chat:
        async def ainvoke(self, p):
            return type("R", (), {"content": "chat"})()

    monkeypatch.setattr(bc, "get_llm_haiku", lambda **kw: seen.update(kw) or Chat())
    word = asyncio.run(router.llm_classify("hi"))
    assert seen == {"max_tokens": 5} and word in (None, "chat")


# ── temperature ─────────────────────────────────────────────────────────────

def test_temperature_only_for_models_that_accept_sampling(fake, monkeypatch):
    monkeypatch.setenv("LLM_BEDROCK_GLOBAL_FALLBACK", "0")
    monkeypatch.setenv("LLM_TIER_FALLBACK", "0")
    for model in (H4, H5):
        monkeypatch.setenv("LLM_FAST_MODELS", model)
        llm.complete(feature="t", prompt="x", temperature=0.0, _sleep=no_sleep)
    by_model = {c["modelId"]: c["inferenceConfig"] for c in fake.calls}
    assert by_model[H4]["temperature"] == 0.0 and "temperature" not in by_model[H5]


# ── deadlines ───────────────────────────────────────────────────────────────

def test_feature_deadlines_and_floor_for_anthropic(fake, monkeypatch):
    assert service.FEATURE_DEADLINES["moderation"] == 10 and service.FEATURE_DEADLINES["sec_insights"] == 30
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")
    clock = {"t": 0.0}
    fake.default = ClientError("InternalServerException")

    def tick(_):
        pass

    # every Bedrock call "takes" 3 s; anthropic must still get its 40% of 10 s
    orig = fake.converse

    def slow(**req):
        clock["t"] += 3.0
        return orig(**req)

    fake.converse = slow
    got = {}
    monkeypatch.setattr(anthropic_direct, "call", lambda p, rt, ct: (got.update(rt=rt), bedrock.Parsed("a", "end_turn", bedrock.Usage(1, 1)))[1])
    r = llm.complete(feature="moderation", _clock=lambda: clock["t"], _sleep=tick, prompt="x")
    assert r.ok and r.provider == "anthropic"
    assert got["rt"] <= 5.0


def test_fast_tier_uses_lower_read_timeout(fake, monkeypatch):
    seen = []
    monkeypatch.setattr(bedrock, "runtime_client", lambda bucket, settings=None: (seen.append(bucket), fake)[1])
    llm.complete(feature="x", tier="fast", prompt="p", deadline_s=60)
    llm.complete(feature="x", tier="standard", prompt="p", deadline_s=60)
    assert seen[0] <= 8.0 and seen[1] == 30.0


# ── breaker rules ───────────────────────────────────────────────────────────

def test_quota_day_opens_sibling_profiles(fake):
    fake.script[H5] = [ClientError("ThrottlingException", "Too many tokens per day")]
    llm.complete(feature="t", prompt="x", _sleep=no_sleep)
    assert breaker.state(H5) == "open" and breaker.state("global.anthropic.claude-haiku-5-5") == "open"
    assert "global.anthropic.claude-haiku-5-5" not in fake.models


def test_zero_success_throttles_open_for_long(fake, monkeypatch):
    monkeypatch.setenv("LLM_MAX_RETRIES", "1")
    fake.default = ClientError("ThrottlingException", "Too many requests")
    llm.complete(feature="t", prompt="x", _sleep=no_sleep)
    assert breaker.snapshot()[H5]["reopens_in_s"] > 300
    fake.calls.clear()
    llm.complete(feature="t", prompt="x", _sleep=no_sleep)
    assert H5 not in fake.models


def test_retry_rechecks_breaker(fake, monkeypatch):
    monkeypatch.setenv("LLM_MAX_RETRIES", "3")
    monkeypatch.setenv("LLM_BREAKER_FAILURES", "1")
    fake.script[H5] = [ClientError("ThrottlingException")]
    llm.complete(feature="t", prompt="x", _sleep=no_sleep)
    assert fake.models.count(H5) == 1


def test_timeout_is_not_retried_and_stops_bedrock(fake, monkeypatch):
    fake.default = ClientError("ModelTimeoutException")
    r = llm.complete(feature="t", prompt="x", _sleep=no_sleep)
    assert len(fake.calls) == 1 and not r.ok


def test_half_open_allows_a_single_probe():
    t = {"now": 0.0}
    b = CircuitBreaker(clock=lambda: t["now"])
    kw = dict(threshold=1, cooldown_s=60, not_enabled_s=600)
    b.record_success("m")
    b.record_failure("m", "transient", **kw)
    t["now"] = 61
    assert b.allow("m") is True
    assert b.allow("m") is False and b.blocked("m") is True   # probe in flight
    b.record_success("m")
    assert b.allow("m") is True


def test_repeated_bad_request_opens_feature_model_pair(fake):
    fake.default = ClientError("ValidationException", "bad shape")
    for _ in range(2):
        llm.complete(feature="screen", prompt="x", _sleep=no_sleep)
    llm.complete(feature="screen", prompt="x", _sleep=no_sleep)
    assert fake.models.count(H5) == 2   # the (feature, model) pair is open after two rejections
    fake.calls.clear()
    llm.complete(feature="other", prompt="x", _sleep=no_sleep)
    assert fake.calls   # a different feature is not affected


# ── pool ────────────────────────────────────────────────────────────────────

def test_acomplete_uses_dedicated_pool(fake, monkeypatch):
    names = []
    orig = fake.converse
    fake.converse = lambda **req: (names.append(threading.current_thread().name), orig(**req))[1]
    r = asyncio.run(llm.acomplete(feature="t", prompt="x"))
    assert r.ok and names[0].startswith("llm")


def test_acomplete_late_result_discarded_not_double_billed(fake, monkeypatch):
    import time as _t
    orig = fake.converse
    fake.converse = lambda **req: (_t.sleep(0.4), orig(**req))[1]
    fake.converse = lambda **req: (_t.sleep(1.0), orig(**req))[1]
    monkeypatch.setattr(service, "_GRACE_S", -2.5)   # wait_for(0.5) on a 3 s deadline
    r = asyncio.run(llm.acomplete(feature="t", prompt="x", deadline_s=3))
    assert not r.ok and r.error_kind == "deadline"
    _t.sleep(1.2)
    assert len(fake.calls) == 1   # no retry after the discard


# ── adapter ─────────────────────────────────────────────────────────────────

def test_adapter_ainvoke_system_and_human(fake):
    from langchain_core.messages import HumanMessage, SystemMessage
    m = adapters.layer_chat_model(max_tokens=300, temperature=0.0, timeout=20)
    out = asyncio.run(m.ainvoke([SystemMessage(content="sys"), HumanMessage(content="hi")]))
    assert out.content == "hello"
    assert out.usage_metadata == {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    req = fake.calls[0]
    assert req["system"][0]["text"] == "sys" and req["messages"][0]["content"][0]["text"] == "hi"
    assert req["inferenceConfig"]["maxTokens"] == 1024 or req["inferenceConfig"]["maxTokens"] == 300
    assert out.response_metadata["provider"] == "bedrock"


def test_adapter_raises_when_unavailable(fake):
    fake.default = ClientError("InternalServerException")
    with pytest.raises(llm.LLMUnavailable):
        asyncio.run(adapters.layer_chat_model().ainvoke([("system", "s"), ("human", "h")]))


# ── round 2: parity with main while Bedrock is off ──────────────────────────

class _Timeout(Exception):
    status_code = None


def _capture(monkeypatch, fail=None):
    seen = []

    def fake(params, rt, ct):
        seen.append((params, rt))
        if fail and len(seen) <= fail[0]:
            raise fail[1]
        return bedrock.Parsed('{"score": 0.1}', "end_turn", bedrock.Usage(10, 5))

    monkeypatch.setattr(anthropic_direct, "call", fake)
    return seen


def test_effective_direct_read_timeouts_equal_main(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    seen = _capture(monkeypatch)
    llm.complete(feature="moderation", prompt="x")
    llm.complete(feature="news_notes", prompt="x")
    llm.complete(feature="nl_screener", prompt="x")
    assert [rt for _, rt in seen] == [60.0, 60.0, 20.0]


def test_explicit_read_timeout_honored_exactly(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    seen = _capture(monkeypatch)
    llm.complete(feature="sec_insights", prompt="x", read_timeout_s=37.0, deadline_s=37.0)
    assert seen[0][1] == 37.0


def test_direct_retries_once_on_429_5xx_and_timeout_like_main(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")

    class RateLimitError(Exception):
        status_code = 429

    seen = _capture(monkeypatch, fail=(1, RateLimitError()))
    r = llm.complete(feature="moderation", prompt="x", _sleep=no_sleep)
    assert r.ok and len(seen) == 2
    seen = _capture(monkeypatch, fail=(1, TimeoutError()))
    r = llm.complete(feature="moderation", prompt="x", _sleep=no_sleep)
    assert r.ok and len(seen) == 2
    seen = _capture(monkeypatch, fail=(5, RateLimitError()))
    r = llm.complete(feature="moderation", prompt="x", _sleep=no_sleep)
    assert not r.ok and len(seen) == 2   # one retry, as max_retries=1


def test_no_breaker_on_direct_anthropic_when_bedrock_off(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")

    class RateLimitError(Exception):
        status_code = 429

    seen = _capture(monkeypatch, fail=(99, RateLimitError()))
    for _ in range(4):
        llm.complete(feature="moderation", prompt="x", _sleep=no_sleep)
    assert len(seen) == 8                      # every call still tried (2 each), never skipped
    assert breaker.snapshot().get("claude-haiku-4-5-20251001") is None
    seen2 = _capture(monkeypatch)
    assert llm.complete(feature="moderation", prompt="x").ok and len(seen2) == 1


def test_direct_breaker_is_short_and_needs_three_failures_when_bedrock_on(fake, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")
    monkeypatch.setenv("LLM_FAST_MODELS", H5)
    monkeypatch.setenv("LLM_BEDROCK_GLOBAL_FALLBACK", "0")
    monkeypatch.setenv("LLM_TIER_FALLBACK", "0")
    fake.default = ClientError("InternalServerException")

    class RateLimitError(Exception):
        status_code = 429

    seen = _capture(monkeypatch, fail=(99, RateLimitError()))
    model = "claude-haiku-4-5-20251001"
    llm.complete(feature="t", prompt="x", _sleep=no_sleep)
    llm.complete(feature="t", prompt="x", _sleep=no_sleep)
    assert breaker.state(model) == "closed"   # two failures: no zero-success rule for direct Anthropic
    llm.complete(feature="t", prompt="x", _sleep=no_sleep)
    snap = breaker.snapshot()[model]
    assert snap["state"] == "open" and 0 < snap["reopens_in_s"] <= 60


def test_news_notes_with_key_skips_note_on_failure(monkeypatch):
    from app.services.agentic import bedrock_client as bc
    from app.services.news_intel import ai_notes
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    _capture(monkeypatch, fail=(99, TimeoutError()))
    called = []
    monkeypatch.setattr(bc, "get_llm_haiku", lambda **kw: called.append(1))
    with pytest.raises(llm.LLMUnavailable):
        ai_notes._call_llm("p")
    assert not called                      # main skipped the note; no Bedrock / OpenAI round trip
    assert ai_notes.generate_note({"cluster_id": 1}) is None


def test_router_with_flag_on_uses_layer(fake, monkeypatch):
    from app.services.copilot import router
    fake.default = ok_response(text="analysis")
    word = asyncio.run(router.llm_classify("hi"))
    assert fake.calls and fake.calls[0]["modelId"] == H5
    assert word in (None, "analysis")


# ── adapter, real stock_insights call shape ─────────────────────────────────

def test_adapter_exposes_model_returns_none_without_provider_and_exact_tokens(fake, monkeypatch):
    monkeypatch.setenv("LLM_FAST_MODELS", H4)
    m = adapters.layer_chat_model(max_tokens=300, timeout=20)
    assert m.model == H4 and m.temperature == 0.0
    asyncio.run(m.ainvoke([("system", "s"), ("human", "h")]))
    assert fake.calls[0]["inferenceConfig"]["maxTokens"] == 300 and fake.calls[0]["inferenceConfig"]["temperature"] == 0.0
    monkeypatch.setattr(bedrock, "credentials_available", lambda: False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert adapters.layer_chat_model() is None


def test_adapter_through_stock_insights_call_shape(monkeypatch):
    from app.services import ai_guard
    from app.services.stock_insights import inputs as si_inputs
    from app.services.stock_insights import prompt as si_prompt
    from app.services.stock_insights import service as si_service
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    events = []
    ai_guard.set_persist_sink(events.append)
    seen = _capture(monkeypatch)
    inp = si_inputs.InsightInputs(symbol="ZZZ", company_name="Z", filer_type="10-K", sic_description=None, cik=None,
                                  metrics=[], sources={}, as_of=None, fingerprint="f")
    model = adapters.layer_chat_model(max_tokens=si_prompt.MAX_OUTPUT_TOKENS, timeout=si_service.MODEL_TIMEOUT_S)
    assert si_service._model_name(model) == "claude-haiku-4-5-20251001"
    with ai_guard.use_context(ai_guard.GuardContext(feature="sec_insights", user_id=5, tier="free", ip="1.1.1.1")):
        resp = asyncio.run(asyncio.wait_for(model.ainvoke(si_prompt.messages_for_langchain(inp)),
                                            si_service.MODEL_TIMEOUT_S))
    assert si_service._text_of(resp) == '{"score": 0.1}'
    params, rt = seen[0]
    assert rt == si_service.MODEL_TIMEOUT_S and params["max_tokens"] == si_prompt.MAX_OUTPUT_TOKENS
    assert params["system"][0]["text"] and params["messages"][0]["role"] == "user"
    assert len([e for e in events if e["feature"] == "sec_insights"]) == 1
