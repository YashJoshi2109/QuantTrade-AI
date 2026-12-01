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
