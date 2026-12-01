"""Fixtures for the LLM provider layer tests.  No network: Bedrock is a fake client."""
from __future__ import annotations

import pytest

from app.services import ai_guard
from app.services.llm import anthropic_direct, bedrock, health
from app.services.llm.breaker import breaker

ENV_KEYS = ("LLM_", "BEDROCK_BREAKER_TTL_S", "PREFER_OPENAI", "ANTHROPIC_API_KEY")


class ClientError(Exception):
    """Shape of botocore.exceptions.ClientError (code in .response)."""

    def __init__(self, code: str, message: str = "boom") -> None:
        super().__init__(f"An error occurred ({code}): {message}")
        self.response = {"Error": {"Code": code, "Message": message}}


def ok_response(text="hello", inp=100, out=20, cache_read=0, cache_write=0, stop="end_turn"):
    return {
        "output": {"message": {"role": "assistant", "content": [{"text": text}]}},
        "stopReason": stop,
        "usage": {"inputTokens": inp, "outputTokens": out, "totalTokens": inp + out + cache_read + cache_write,
                  "cacheReadInputTokens": cache_read, "cacheWriteInputTokens": cache_write},
        "metrics": {"latencyMs": 123},
    }


class FakeBedrock:
    """script: model id -> list of (response dict | Exception), consumed in order,
    the last entry repeats.  Records every request."""

    def __init__(self, script=None, default=None):
        self.script = script or {}
        self.default = default
        self.calls = []
        self.stream_events = {}

    def _next(self, model):
        seq = self.script.get(model)
        if seq is None:
            if self.default is None:
                return ok_response()
            return self.default
        item = seq[0] if len(seq) == 1 else seq.pop(0)
        return item

    def converse(self, **req):
        self.calls.append(req)
        item = self._next(req["modelId"])
        if isinstance(item, Exception):
            raise item
        return item

    def converse_stream(self, **req):
        self.calls.append(req)
        item = self._next(req["modelId"])
        if isinstance(item, Exception):
            raise item
        events = self.stream_events.get(req["modelId"])
        if events is None:
            events = [{"contentBlockDelta": {"delta": {"text": "he"}}},
                      {"contentBlockDelta": {"delta": {"text": "llo"}}},
                      {"messageStop": {"stopReason": "end_turn"}},
                      {"metadata": {"usage": {"inputTokens": 50, "outputTokens": 5}, "metrics": {"latencyMs": 9}}}]
        return {"stream": iter(events)}

    @property
    def models(self):
        return [c["modelId"] for c in self.calls]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    import os
    for k in list(os.environ):
        if k.startswith(ENV_KEYS):
            monkeypatch.delenv(k, raising=False)
    breaker.reset()
    health.reset()
    bedrock.reset_clients()
    anthropic_direct.reset()
    ai_guard.set_persist_sink(lambda e: None)
    yield
    breaker.reset()


@pytest.fixture
def fake(monkeypatch):
    f = FakeBedrock()
    monkeypatch.setenv("LLM_BEDROCK_ENABLED", "1")
    monkeypatch.setenv("LLM_BEDROCK_GLOBAL_FALLBACK", "1")
    monkeypatch.setattr(bedrock, "credentials_available", lambda: True)
    monkeypatch.setattr(bedrock, "runtime_client", lambda bucket, settings=None: f)
    return f
