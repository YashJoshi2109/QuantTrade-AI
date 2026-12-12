"""COPILOT_BEDROCK: separate switch that keeps Bedrock out of the Copilot chat
while the background LLM provider layer keeps using it. Nothing calls AWS."""
from unittest.mock import patch

import pytest

_CREDS_PATH = "app.services.agentic.bedrock_client._aws_credentials_available"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    from app.config import settings
    from app.services.agentic import bedrock_client as bc
    for k in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "COPILOT_BEDROCK", "COPILOT_MODEL_DEEP"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PREFER_OPENAI", "0")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAFAKE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake")
    monkeypatch.setenv("AWS_REGION", "us-east-2")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(bc, "bedrock_model_available", lambda m: True)
    bc.reset_breaker()
    with patch(_CREDS_PATH, return_value=True):
        yield
    bc.reset_breaker()


def _providers(chain):
    return [c.provider for c in chain]


@pytest.mark.parametrize("value", [None, "", "  ", "1", "true", "YES", "on", "garbage"])
def test_on_or_unset_keeps_bedrock_first(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("COPILOT_BEDROCK", value)
    from app.services.agentic import bedrock_client as bc
    assert _providers(bc.copilot_llm_candidates()) == ["bedrock", "bedrock", "anthropic", "openai"]


@pytest.mark.parametrize("value", ["0", "false", "No", "OFF", " off "])
def test_off_has_no_bedrock_and_anthropic_first(monkeypatch, value):
    monkeypatch.setenv("COPILOT_BEDROCK", value)
    from app.services.agentic import bedrock_client as bc
    chain = bc.copilot_llm_candidates()
    assert _providers(chain) == ["anthropic", "openai"]
    assert chain[0].model == bc.COPILOT_MODEL_ANTHROPIC


def test_prefer_openai_wins_even_when_switch_on(monkeypatch):
    monkeypatch.setenv("COPILOT_BEDROCK", "1")
    monkeypatch.setenv("PREFER_OPENAI", "1")
    from app.services.agentic import bedrock_client as bc
    assert "bedrock" not in _providers(bc.copilot_llm_candidates())


def test_deep_model_respects_switch(monkeypatch):
    monkeypatch.setenv("COPILOT_MODEL_DEEP", "bedrock:us.anthropic.claude-opus-5-5")
    from app.services.agentic import bedrock_client as bc
    assert bc.copilot_deep_candidates(tier="pro")[0].model == "us.anthropic.claude-opus-5-5"
    monkeypatch.setenv("COPILOT_BEDROCK", "0")
    deep = bc.copilot_deep_candidates(tier="pro")
    assert "bedrock" not in _providers(deep)
    assert deep == bc.copilot_llm_candidates()


def test_deep_anthropic_model_still_used_when_off(monkeypatch):
    monkeypatch.setenv("COPILOT_BEDROCK", "0")
    monkeypatch.setenv("COPILOT_MODEL_DEEP", "anthropic:claude-opus-5-5")
    from app.services.agentic import bedrock_client as bc
    assert bc.copilot_deep_candidates(tier="pro")[0] == bc.LLMCandidate("anthropic", "claude-opus-5-5")


def test_router_fast_candidates_respect_switch(monkeypatch):
    from app.services.copilot import router
    assert "bedrock" in _providers(router.fast_candidates())
    monkeypatch.setenv("COPILOT_BEDROCK", "0")
    assert "bedrock" not in _providers(router.fast_candidates())


def test_other_features_still_pick_bedrock_when_chat_switch_off(monkeypatch):
    """get_llm_sonnet/haiku serve other features, not the chat answer chain."""
    monkeypatch.setenv("COPILOT_BEDROCK", "0")
    from app.services.agentic import bedrock_client as bc
    llm = bc.get_llm_haiku()
    first = llm.runnable if hasattr(llm, "fallbacks") else llm
    assert type(first).__name__ == "ChatBedrockConverse"
