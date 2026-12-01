from __future__ import annotations

import pytest

from app.services import ai_guard, llm
from app.services.llm import anthropic_direct, bedrock
from app.services.llm.breaker import breaker
from .conftest import ClientError, ok_response

H5, H4 = "us.anthropic.claude-haiku-5-5", "us.anthropic.claude-haiku-4-5-20251001-v1:0"
S5, S4 = "us.anthropic.claude-sonnet-5-5", "us.anthropic.claude-sonnet-4-6"
no_sleep = lambda s: None  # noqa: E731


def call(**kw):
    kw.setdefault("feature", "t")
    kw.setdefault("tier", "fast")
    kw.setdefault("prompt", "hi")
    kw.setdefault("_sleep", no_sleep)
    return llm.complete(**kw)


# ── model selection ─────────────────────────────────────────────────────────

def test_plan_order_fast(fake):
    ids = [c.model for c in llm.plan("fast")]
    assert ids == [H5, "global.anthropic.claude-haiku-5-5", H4, "global.anthropic.claude-haiku-4-5-20251001-v1:0"]


def test_plan_standard_falls_to_fast_tier(fake):
    ids = [c.model for c in llm.plan("standard")]
    assert ids[0] == S5 and S4 in ids and H5 in ids
    assert ids.index(S4) < ids.index(H5)


def test_plan_without_global_or_tier_fallback(fake, monkeypatch):
    monkeypatch.setenv("LLM_BEDROCK_GLOBAL_FALLBACK", "0")
    monkeypatch.setenv("LLM_TIER_FALLBACK", "0")
    assert [c.model for c in llm.plan("standard")] == [S5, S4]


def test_plan_env_override(fake, monkeypatch):
    monkeypatch.setenv("LLM_FAST_MODELS", "us.anthropic.claude-x, us.anthropic.claude-y")
    monkeypatch.setenv("LLM_BEDROCK_GLOBAL_FALLBACK", "0")
    assert [c.model for c in llm.plan("fast")] == ["us.anthropic.claude-x", "us.anthropic.claude-y"]


def test_plan_no_credentials_is_empty(monkeypatch):
    monkeypatch.setattr(bedrock, "credentials_available", lambda: False)
    assert llm.plan("fast") == []


def test_plan_adds_anthropic_only_with_key(fake, monkeypatch):
    assert all(c.provider == "bedrock" for c in llm.plan("fast"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    last = llm.plan("fast")[-1]
    assert (last.provider, last.model) == ("anthropic", "claude-haiku-4-5-20251001")
    monkeypatch.setenv("LLM_ANTHROPIC_FALLBACK", "0")
    assert all(c.provider == "bedrock" for c in llm.plan("fast"))


def test_bedrock_disabled_by_flag_and_prefer_openai(fake, monkeypatch):
    monkeypatch.setenv("LLM_BEDROCK_ENABLED", "0")
    assert llm.plan("fast") == []
    monkeypatch.delenv("LLM_BEDROCK_ENABLED")
    monkeypatch.setenv("PREFER_OPENAI", "1")
    assert llm.plan("fast") == []


# ── happy path, request shape, accounting ───────────────────────────────────

def test_complete_ok_request_shape_and_usage(fake):
    r = call(system="be brief", prompt="hello", max_tokens=300)
    assert r.ok and r.text == "hello" and r.provider == "bedrock" and r.model == H5
    req = fake.calls[0]
    assert req["modelId"] == H5
    assert req["messages"] == [{"role": "user", "content": [{"text": "hello"}]}]
    assert req["system"] == [{"text": "be brief"}]
    assert req["inferenceConfig"]["maxTokens"] == 1024   # 5.x models think: headroom floor
    assert "temperature" not in req["inferenceConfig"]
    assert r.usage == {"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 0, "cache_write_tokens": 0}
    # 100 * 0.10/1M + 20 * 0.50/1M
    assert r.cost_usd == pytest.approx(100 * 0.10e-6 + 20 * 0.50e-6)
    assert not r.degraded


def test_max_tokens_not_inflated_for_4x(fake, monkeypatch):
    monkeypatch.setenv("LLM_FAST_MODELS", H4)
    call(max_tokens=200)
    assert fake.calls[0]["inferenceConfig"]["maxTokens"] == 200


def test_prompt_cache_points_on_large_system(fake, monkeypatch):
    big = "x" * 5000
    call(system=big)
    assert fake.calls[0]["system"][-1] == {"cachePoint": {"type": "default"}}
    fake.calls.clear()
    call(system="short")
    assert all("cachePoint" not in b for b in fake.calls[0]["system"])
    fake.calls.clear()
    monkeypatch.setenv("LLM_PROMPT_CACHE", "0")
    call(system=big)
    assert all("cachePoint" not in b for b in fake.calls[0]["system"])


def test_cache_prefix_on_first_user_message(fake):
    call(messages=[{"role": "user", "content": "y" * 5000}], cache_prefix=True)
    content = fake.calls[0]["messages"][0]["content"]
    assert content[1] == {"cachePoint": {"type": "default"}}


def test_cache_tokens_are_priced(fake, monkeypatch):
    monkeypatch.setenv("LLM_FAST_MODELS", H4)
    fake.default = ok_response(inp=0, out=0, cache_read=1_000_000, cache_write=1_000_000)
    r = call()
    assert r.usage["cache_read_tokens"] == 1_000_000
    # haiku 4.5: $1/M input: read 0.1x, write 1.25x
    assert r.cost_usd == pytest.approx(0.1 + 1.25)


def test_effort_and_output_format_only_where_supported(fake, monkeypatch):
    call(effort="low", output_format={"type": "json_schema", "schema": {}})
    assert fake.calls[0]["additionalModelRequestFields"]["output_config"]["effort"] == "low"
    fake.calls.clear()
    monkeypatch.setenv("LLM_FAST_MODELS", H4)
    call(effort="low")
    assert "additionalModelRequestFields" not in fake.calls[0]


def test_reasoning_blocks_are_not_returned(fake):
    fake.default = {"output": {"message": {"content": [
        {"reasoningContent": {"reasoningText": {"text": "secret thoughts"}}}, {"text": "answer"}]}},
        "stopReason": "end_turn", "usage": {"inputTokens": 1, "outputTokens": 1}}
    assert call().text == "answer"


# ── retry / backoff / deadline ──────────────────────────────────────────────

def test_throttle_retries_same_model_then_succeeds(fake):
    fake.script[H5] = [ClientError("ThrottlingException"), ok_response("second")]
    sleeps = []
    r = call(_sleep=sleeps.append)
    assert r.ok and r.text == "second" and fake.models == [H5, H5]
    assert len(sleeps) <= 1 and all(0 <= x <= 2.0 for x in sleeps)


def test_throttle_exhausted_falls_to_next_model(fake):
    fake.script[H5] = [ClientError("ThrottlingException")]
    fake.script["global.anthropic.claude-haiku-5-5"] = [ClientError("ThrottlingException")]
    r = call()
    assert r.ok and r.model == H4 and r.degraded
    assert fake.models.count(H5) == 2   # first try + 1 retry


def test_fallback_order_us_then_global_then_smaller_model(fake, monkeypatch):
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")
    S5G, S4G = "global.anthropic.claude-sonnet-5-5", "global.anthropic.claude-sonnet-4-6"
    for m in (S5, S5G, S4, S4G, H5, "global.anthropic.claude-haiku-5-5"):
        fake.script[m] = [ClientError("ThrottlingException")]
    r = call(tier="standard")
    assert fake.models == [S5, S5G, S4, S4G, H5, "global.anthropic.claude-haiku-5-5", H4]
    assert r.ok and r.model == H4


def test_all_fail_returns_unavailable_never_raw_error(fake):
    fake.default = ClientError("InternalServerException", "secret-internal-detail AKIAXXXX")
    r = call()
    assert not r.ok and r.message == llm.UNAVAILABLE_MESSAGE and r.error_kind == "unavailable"
    assert "AKIA" not in repr(r) and "secret" not in repr(r)


def test_raise_on_unavailable(fake):
    fake.default = ClientError("InternalServerException")
    with pytest.raises(llm.LLMUnavailable):
        call(raise_on_unavailable=True)


def test_bad_request_does_not_try_other_bedrock_models(fake):
    fake.default = ClientError("ValidationException", "malformed input")
    r = call()
    assert not r.ok and len(fake.calls) == 1 and r.error_kind == "bad_request"


def test_cache_rejection_retries_without_cache_points(fake):
    big = "z" * 5000
    fake.script[H5] = [ClientError("ValidationException", "cachePoint not supported"), ok_response("fine")]
    r = call(system=big)
    assert r.ok and r.text == "fine"
    assert any("cachePoint" in str(c) for c in fake.calls[:1])
    assert "cachePoint" not in str(fake.calls[1])
    assert breaker.state(H5) == "closed"


def test_deadline_stops_retry_chain(fake):
    clock = {"t": 0.0}
    fake.default = ClientError("ThrottlingException")

    def tick(_s):
        clock["t"] += 100

    r = call(deadline_s=10, _clock=lambda: clock["t"], _sleep=tick)
    assert not r.ok
    assert len(fake.calls) < 8   # chain was cut, not exhausted


def test_deadline_too_short_for_any_call(fake):
    r = call(deadline_s=0.5)
    assert not r.ok and r.error_kind == "deadline" and fake.calls == []


def test_timeout_bucket_fits_remaining_time():
    assert bedrock.timeout_bucket(30, 100) == 30.0
    assert bedrock.timeout_bucket(30, 12) == 10.0
    assert bedrock.timeout_bucket(30, 1.5) is None


def test_disabled_feature(fake, monkeypatch):
    monkeypatch.setenv("LLM_DISABLED_FEATURES", "news_notes, other")
    r = call(feature="news_notes")
    assert not r.ok and r.error_kind == "disabled" and fake.calls == []
    assert call(feature="moderation").ok


# ── circuit breaker ─────────────────────────────────────────────────────────

def test_not_enabled_opens_breaker_and_skips_model(fake):
    fake.script[H5] = [ClientError("AccessDeniedException", "anthropic.claude-haiku-5-5 is not available for this account")]
    fake.script["global.anthropic.claude-haiku-5-5"] = [ClientError("AccessDeniedException", "not available for this account")]
    r1 = call()
    assert r1.ok and r1.model == H4
    assert breaker.state(H5) == "open"
    fake.calls.clear()
    r2 = call()
    assert r2.ok and H5 not in fake.models   # no network call to the open model
    assert ("us.anthropic.claude-haiku-5-5", "skipped_open") in r2.attempts


def test_quota_per_day_counts_as_not_enabled(fake):
    fake.script[H4] = [ClientError("ThrottlingException", "Too many tokens per day, please wait")]
    breaker.force_open(H5, 60)
    breaker.force_open("global.anthropic.claude-haiku-5-5", 60)
    call()
    assert breaker.state(H4) == "open"


def test_transient_failures_open_after_threshold_then_half_open(fake, monkeypatch):
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")
    monkeypatch.setenv("LLM_TIER_FALLBACK", "0")
    fake.script[H5] = [ClientError("ThrottlingException")]
    fake.script["global.anthropic.claude-haiku-5-5"] = [ClientError("ThrottlingException")]
    fake.script[H4] = [ClientError("ThrottlingException")]
    fake.script["global.anthropic.claude-haiku-4-5-20251001-v1:0"] = [ClientError("ThrottlingException")]
    for _ in range(3):
        call()
    assert breaker.state(H5) == "open"
    fake.calls.clear()
    call()
    assert fake.calls == []   # all open: no network at all, so an outage costs no latency


def test_breaker_half_open_trial_and_close():
    t = {"now": 0.0}
    from app.services.llm.breaker import CircuitBreaker
    b = CircuitBreaker(clock=lambda: t["now"])
    kw = dict(threshold=2, cooldown_s=60, not_enabled_s=600)
    assert b.record_failure("m", "transient", **kw) is False
    assert b.record_failure("m", "transient", **kw) is True
    assert not b.allow("m")
    t["now"] = 61
    assert b.allow("m") and b.state("m") == "half_open"
    b.record_failure("m", "transient", **kw)       # trial failed: re-open at once
    assert not b.allow("m")
    t["now"] = 200
    assert b.allow("m")
    b.record_success("m")
    assert b.state("m") == "closed"


# ── direct Anthropic fallback ───────────────────────────────────────────────

def test_anthropic_fallback_used_last(fake, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")
    fake.default = ClientError("InternalServerException")
    seen = {}

    def fake_call(params, read_t, conn_t):
        seen["params"] = params
        return bedrock.Parsed("direct", "end_turn", bedrock.Usage(10, 5))

    monkeypatch.setattr(anthropic_direct, "call", fake_call)
    r = call(system="s")
    assert r.ok and r.provider == "anthropic" and r.model == "claude-haiku-4-5-20251001"
    assert seen["params"]["system"][0]["text"] == "s"


def test_anthropic_direct_classify():
    class E(Exception):
        status_code = 429
    assert anthropic_direct.classify(E()) == "throttled"
    E.status_code = 401
    assert anthropic_direct.classify(E()) == "not_enabled"
    E.status_code = 529
    assert anthropic_direct.classify(E()) == "unavailable"


# ── budget enforcement ──────────────────────────────────────────────────────

def test_feature_budget_blocks_when_exhausted(fake, monkeypatch):
    monkeypatch.setenv("LLM_FEATURE_BUDGETS_USD", "capped:0.0000001,free:5")
    with pytest.raises(ai_guard.AIQuotaError) as ei:
        call(feature="capped", max_tokens=1000)
    assert ei.value.reason == "feature_day" and fake.calls == []
    assert call(feature="free").ok


def test_feature_budget_settles_to_real_cost(fake, monkeypatch):
    monkeypatch.setenv("LLM_FEATURE_BUDGETS_USD", "b:1")
    call(feature="b")
    key = ai_guard._k("llm", "feature", "b", "cost", ai_guard._day())
    used, _ = ai_guard._run(lambda st: st.get_many([key]))
    assert used[0] == ai_guard._micro(100 * 0.10e-6 + 20 * 0.50e-6)


def test_failed_calls_refund_reservation(fake, monkeypatch):
    monkeypatch.setenv("LLM_FEATURE_BUDGETS_USD", "b:1")
    fake.default = ClientError("InternalServerException")
    call(feature="b")
    key = ai_guard._k("llm", "feature", "b", "cost", ai_guard._day())
    used, _ = ai_guard._run(lambda st: st.get_many([key]))
    assert used[0] == 0
    gkey = ai_guard._k("g", "cost", ai_guard._day())
    g, _ = ai_guard._run(lambda st: st.get_many([gkey]))
    assert g[0] == 0


def test_global_budget_error_propagates(fake, monkeypatch):
    monkeypatch.setenv("LLM_DAILY_BUDGET_USD", "0")
    with pytest.raises(ai_guard.AIQuotaError):
        call()


def test_usage_missing_charges_estimate(fake):
    fake.default = {"output": {"message": {"content": [{"text": "abc"}]}}, "stopReason": "end_turn"}
    r = call(prompt="x" * 400)
    assert r.ok and r.cost_usd > 0


# ── streaming ───────────────────────────────────────────────────────────────

def test_stream_assembles_text_and_usage(fake):
    s = llm.stream(feature="copilot", tier="standard", prompt="hi")
    assert "".join(s) == "hello"
    assert s.result.ok and s.result.usage["input_tokens"] == 50 and s.result.model == S5


def test_stream_falls_back_before_first_delta(fake):
    fake.script[S5] = [ClientError("ThrottlingException")]
    fake.script["global.anthropic.claude-sonnet-5-5"] = [ClientError("ThrottlingException")]
    s = llm.stream(feature="copilot", tier="standard", prompt="hi")
    assert "".join(s) == "hello" and s.result.model == S4


def test_stream_error_after_partial_text_ends_stream(fake):
    fake.stream_events[S5] = [{"contentBlockDelta": {"delta": {"text": "par"}}},
                              {"modelStreamErrorException": {"message": "x"}}]
    s = llm.stream(feature="copilot", tier="standard", prompt="hi")
    assert "".join(s) == "par"
    assert not s.result.ok and fake.models == [S5]   # no replay after text was shown


def test_stream_early_close_bills_partial(fake, monkeypatch):
    s = llm.stream(feature="copilot", tier="standard", prompt="hi")
    it = iter(s)
    next(it)
    it.close()
    gkey = ai_guard._k("g", "cost", ai_guard._day())
    g, _ = ai_guard._run(lambda st: st.get_many([gkey]))
    assert g[0] > 0


def test_stream_unavailable(fake):
    fake.default = ClientError("InternalServerException")
    s = llm.stream(feature="copilot", tier="fast", prompt="hi")
    assert "".join(s) == "" and not s.result.ok and s.result.message == llm.UNAVAILABLE_MESSAGE


@pytest.mark.asyncio
async def test_acomplete(fake):
    r = await llm.acomplete(feature="t", tier="fast", prompt="hi")
    assert r.ok


def test_denied_model_skips_its_global_profile(fake):
    fake.script[H5] = [ClientError("AccessDeniedException", "not available for this account")]
    r = call()
    assert "global.anthropic.claude-haiku-5-5" not in fake.models
    assert r.ok and r.model == H4
