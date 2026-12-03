"""Opt-in Claude 5.5 models: request shape (no thinking-off, no sampling, no
forced tool_choice, explicit effort), deep model gated to pro / admin, and
refusal -> fallback.  No provider is called (fake AWS creds, scripted LLMs)."""
import asyncio
from unittest.mock import patch

import pytest

from app.services.agentic import bedrock_client as bc

_CREDS_PATH = "app.services.agentic.bedrock_client._aws_credentials_available"


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    from app.config import settings
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "NEXT_PUBLIC_OPENROUTER_API_KEY",
              "COPILOT_MODEL_DEEP", "COPILOT_EFFORT", "COPILOT_DEEP_EFFORT", "LLM_MAX_TOKENS_THINKING",
              "COPILOT_DEEP_MODEL_TIERS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", None)
    monkeypatch.setattr(bc, "bedrock_model_available", lambda m: True)
    for k, v in {"AWS_ACCESS_KEY_ID": "AKIAFAKE", "AWS_SECRET_ACCESS_KEY": "fake", "AWS_REGION": "us-east-2",
                 "PREFER_OPENAI": "0"}.items():
        monkeypatch.setenv(k, v)
    with patch(_CREDS_PATH, return_value=True):
        yield


def test_traits():
    for m in ("us.anthropic.claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5", "us.anthropic.claude-sonnet-5"):
        assert not bc.accepts_sampling(m), m
    assert bc.accepts_sampling("us.anthropic.claude-haiku-4-5-20251001-v1:0")
    assert bc.thinking_always_on("us.anthropic.claude-opus-5-5") and bc.thinking_always_on("claude-sonnet-5-5")
    assert not bc.thinking_always_on("us.anthropic.claude-sonnet-5")
    assert not bc.forced_tool_choice_allowed("claude-sonnet-5-5")
    assert bc.forced_tool_choice_allowed("claude-sonnet-5")


def test_default_chain_is_unchanged_without_env():
    assert bc.COPILOT_MODEL_PRIMARY == "us.anthropic.claude-sonnet-5"
    assert bc.copilot_effort("us.anthropic.claude-sonnet-5") is None          # current request shape kept
    llm = bc.build_copilot_llm(bc.LLMCandidate("bedrock", "us.anthropic.claude-sonnet-5"))
    assert not llm.additional_model_request_fields and llm.max_tokens == 2048


def test_sonnet_55_primary_on_bedrock(monkeypatch):
    monkeypatch.setattr(bc, "COPILOT_MODEL_PRIMARY", "us.anthropic.claude-sonnet-5-5")
    chain = bc.copilot_llm_candidates()
    assert chain[0] == bc.LLMCandidate("bedrock", "us.anthropic.claude-sonnet-5-5")
    llm = bc.build_copilot_llm(chain[0])
    assert llm.model_id == "us.anthropic.claude-sonnet-5-5"
    assert llm.temperature is None and llm.top_p is None                    # sampling params 400
    assert llm.additional_model_request_fields == {"output_config": {"effort": "low"}}
    assert "thinking" not in (llm.additional_model_request_fields or {})    # cannot be disabled; adaptive
    assert llm.max_tokens == 3072                                          # room for thinking tokens


def test_effort_env_and_invalid_values(monkeypatch):
    monkeypatch.setenv("COPILOT_EFFORT", "medium")
    assert bc.copilot_effort("claude-sonnet-5-5") == "medium"
    monkeypatch.setenv("COPILOT_EFFORT", "off")
    assert bc.copilot_effort("claude-sonnet-5-5") is None
    assert bc.copilot_effort("claude-opus-5-5", deep=True) == "medium"
    monkeypatch.setenv("COPILOT_DEEP_EFFORT", "high")
    assert bc.copilot_effort("claude-opus-5-5", deep=True) == "high"


def test_opus_55_deep_direct_api(monkeypatch):
    pytest.importorskip("langchain_anthropic")
    from app.config import settings
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-test")
    llm = bc.build_copilot_llm(bc.LLMCandidate("anthropic", "claude-opus-5-5"), deep=True)
    assert llm.effort == "medium" and llm.thinking is None and llm.temperature is None
    assert llm.max_tokens >= 6144
    payload = llm._get_request_payload([("human", "q")])
    assert payload["output_config"] == {"effort": "medium"}
    # We never set `thinking` ourselves.  langchain-anthropic releases that default it when an effort
    # is set send the adaptive shape, which is what Opus 5.5 does anyway; "disabled" and a fixed
    # budget are the shapes the model rejects.
    assert payload.get("thinking", {}).get("type") in (None, "adaptive")
    assert "temperature" not in payload and "tool_choice" not in payload


def test_helper_factories_drop_sampling_for_55(monkeypatch):
    monkeypatch.setattr(bc, "BEDROCK_HAIKU_MODEL", "us.anthropic.claude-haiku-5-5")
    llm = bc.get_llm_haiku()
    first = llm.runnable if hasattr(llm, "runnable") else llm
    assert first.model_id == "us.anthropic.claude-haiku-5-5" and first.temperature is None


def test_deep_model_only_for_pro_admin_and_eval(monkeypatch):
    monkeypatch.setenv("COPILOT_MODEL_DEEP", "bedrock:us.anthropic.claude-opus-5-5")
    opus = bc.LLMCandidate("bedrock", "us.anthropic.claude-opus-5-5")
    assert bc.copilot_deep_candidates(tier="pro")[0] == opus
    assert bc.copilot_deep_candidates(tier="admin")[0] == opus
    assert bc.copilot_deep_candidates(tier="free", is_eval=True)[0] == opus
    free = bc.copilot_deep_candidates(tier="free")
    assert opus not in free and free == bc.copilot_llm_candidates()
    # the fallback after Opus is the normal Sonnet chain
    assert bc.copilot_deep_candidates(tier="pro")[1].model == bc.COPILOT_MODEL_PRIMARY


# ── engine: refusal -> next model ──────────────────────────────────────────

def _engine(chain):
    from app.services.copilot.engine import CopilotEngine
    from app.services.copilot.evalkit import FixtureSources, fixture_db
    from app.services.copilot.memory import InMemoryStore
    return CopilotEngine(fixture_db(), sources=FixtureSources(), memory_store=InMemoryStore(),
                         llm_chain=chain, use_pack_cache=False)


def _events(eng, msg="What is AAPL's P/E?"):
    from app.services.copilot.engine import CopilotRequest

    async def go():
        return [ev async for ev in eng.run(CopilotRequest(message=msg, user_id=1))]
    return asyncio.run(go())


def test_refusal_falls_back_to_next_model_and_replaces_partial_text():
    from app.services.copilot.engine import LLMHandle
    from app.services.copilot.evalkit import ScriptedLLM
    opus = ScriptedLLM([{"text": "I can't help", "stop_reason": "refusal"}])
    sonnet = ScriptedLLM([{"text": "Apple's P/E is in data [fund:AAPL]."}])
    eng = _engine([LLMHandle("bedrock", "us.anthropic.claude-opus-5-5", lambda: opus),
                   LLMHandle("bedrock", "us.anthropic.claude-sonnet-5-5", lambda: sonnet)])
    events = _events(eng)
    assert not [d for n, d in events if n == "error"]
    done = [d for n, d in events if n == "done"][-1]
    assert done["model"] == "us.anthropic.claude-sonnet-5-5"
    assert done["answer_replaced"] is True and "I can't help" not in done["final_text"]
    assert eng.last_trace["refused"] == ["us.anthropic.claude-opus-5-5"]
    # the fallback model never sees the refused model's turn
    assert all("I can't help" not in str(m.content) for m in sonnet.seen[0])


def test_refusal_on_last_model_is_an_error():
    from app.services.copilot.engine import LLMHandle
    from app.services.copilot.evalkit import ScriptedLLM
    only = ScriptedLLM([{"text": "", "stop_reason": "refusal"}])
    events = _events(_engine([LLMHandle("bedrock", "us.anthropic.claude-sonnet-5-5", lambda: only)]))
    errs = [d for n, d in events if n == "error"]
    assert errs and "declined" in errs[0]["message"]


def test_refusal_stop_reads_both_metadata_shapes():
    from langchain_core.messages import AIMessageChunk
    from app.services.copilot.engine import refusal_stop
    assert refusal_stop(AIMessageChunk(content="", response_metadata={"stop_reason": "refusal"})) == "refusal"
    assert refusal_stop(AIMessageChunk(content="", response_metadata={"stopReason": "refusal"})) == "refusal"
    assert refusal_stop(AIMessageChunk(content="", response_metadata={"stop_reason": "end_turn"})) is None
