"""The status detail names the one flag that switched Bedrock off."""
import pytest

from app.services.llm import health


def _status(monkeypatch, **env):
    for k in ("LLM_BEDROCK_ENABLED", "PREFER_OPENAI"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return health.status()


def test_prefer_openai_is_named_not_joined_with_or(monkeypatch):
    st, detail, _ = _status(monkeypatch, LLM_BEDROCK_ENABLED="1", PREFER_OPENAI="1")
    assert st == "not_configured"
    assert "PREFER_OPENAI=1 is set (emergency switch)" in detail
    assert "overrides LLM_BEDROCK_ENABLED=1" in detail
    assert " or " not in detail


def test_flag_off_is_named(monkeypatch):
    st, detail, _ = _status(monkeypatch, LLM_BEDROCK_ENABLED="0")
    assert st == "not_configured"
    assert "LLM_BEDROCK_ENABLED is off" in detail and "PREFER_OPENAI" not in detail


@pytest.mark.parametrize("val", ["0", "false", "", "off"])
def test_prefer_openai_falsy_values_do_not_disable(monkeypatch, val):
    _, detail, snap = _status(monkeypatch, LLM_BEDROCK_ENABLED="1", PREFER_OPENAI=val)
    assert snap["bedrock_enabled"] is True
    assert "switched off" not in detail
