"""Copilot request telemetry: token usage accumulation and retrieval-path notes."""
import asyncio

from langchain_core.messages import AIMessage

from app.services.copilot import telemetry


def test_trace_accumulates_usage_per_round():
    t = telemetry.Trace("r", 1)
    m = AIMessage("x", usage_metadata={"input_tokens": 1200, "output_tokens": 50, "total_tokens": 1250,
                                       "input_token_details": {"cache_read": 1000, "cache_creation": 0}})
    t.usage(m)
    t.usage(m)
    assert t.data["usage"] == {"input_tokens": 400, "output_tokens": 100, "cache_read_tokens": 2000,
                               "cache_write_tokens": 0}
    t.usage(object())                                   # no usage: ignored, never raises


def test_note_retrieval_records_on_the_current_trace():
    async def run():
        t = telemetry.Trace("r2", None)
        await asyncio.gather(asyncio.to_thread(lambda: None), _note("vector"), _note("bm25_fallback"), _note("vector"))
        return t

    async def _note(p):
        telemetry.note_retrieval(p)

    t = asyncio.run(run())
    assert t.data["retrieval_paths"] == ["vector", "bm25_fallback"]
