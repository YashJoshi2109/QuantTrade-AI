"""Qdrant filing index down: cached health state, fast fallback to live BM25
over EDGAR (filings_rag), and the state exposed on /copilot/health and the
system status probe.  No network: Qdrant probes and EDGAR are faked."""
from __future__ import annotations

import asyncio
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services.copilot import retrieval, vector_health as vh
from app.services.copilot.filings_rag import edgar
from app.services.copilot.filings_rag.store import FilingsService
from app.services.copilot.models import FilingChunkFact

from . import filings_fixtures as F


@pytest.fixture(autouse=True)
def _reset_state():
    vh.reset()
    yield
    vh.reset()


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("COPILOT_FILINGS_VECTOR", "on")


def _probe_seq(monkeypatch, results):
    calls = []

    def fake():
        calls.append(time.time())
        return dict(results[min(len(calls) - 1, len(results) - 1)])
    monkeypatch.setattr(vh, "_probe", fake)
    return calls


DOWN = {"status": vh.DOWN, "detail": "ResponseHandlingException: Connection reset by peer", "chunks": None}
UP = {"status": vh.OK, "detail": "1234 chunks", "chunks": 1234}


# ── cached health state ─────────────────────────────────────────────────────

def test_unconfigured_never_probes(monkeypatch):
    monkeypatch.delenv("COPILOT_FILINGS_VECTOR", raising=False)
    calls = _probe_seq(monkeypatch, [UP])
    assert vh.available() is False
    assert vh.state()["status"] == vh.UNCONFIGURED and calls == []
    assert vh.state()["retrieval"] == "bm25_live_edgar"


def test_down_state_is_cached_between_requests(monkeypatch, configured):
    calls = _probe_seq(monkeypatch, [DOWN, UP])
    assert vh.available() is False
    for _ in range(5):
        assert vh.available() is False            # served from cache: one probe only
    assert len(calls) == 1
    s = vh.state()
    assert s["status"] == vh.DOWN and s["down_since"] and "Connection reset" in s["detail"]
    # after the TTL the next request re-probes and sees the recovery
    monkeypatch.setattr(vh, "DOWN_TTL_S", 0.0)
    assert vh.available() is True and len(calls) == 2 and vh.state()["down_since"] is None


def test_mark_down_skips_qdrant_for_later_requests(monkeypatch, configured):
    calls = _probe_seq(monkeypatch, [UP])
    assert vh.available() is True
    vh.mark_down(ConnectionResetError("[Errno 104] Connection reset by peer"))
    assert vh.available() is False and len(calls) == 1
    assert vh.cached_available() is False


def test_describe_never_leaks_url_or_key():
    e = RuntimeError("https://abc.us-east-2-0.aws.cloud.qdrant.io:6333 api-key=SECRETKEY Connection reset by peer")
    d = vh._describe(e)
    assert "SECRET" not in d and "qdrant.io" not in d and "Connection reset by peer" in d


# ── retrieval: fail fast ────────────────────────────────────────────────────

def test_search_filings_raises_fast_when_index_down(monkeypatch, configured):
    _probe_seq(monkeypatch, [DOWN])

    def boom(*a, **k):
        raise AssertionError("Qdrant must not be called while the index is down")
    monkeypatch.setattr(retrieval, "_dense", boom)
    monkeypatch.setattr(retrieval, "_sparse", boom)
    with pytest.raises(retrieval.VectorIndexUnavailable):
        asyncio.run(retrieval.search_filings("risk factors", ["NVDA"]))


def test_both_legs_failing_marks_index_down(monkeypatch, configured):
    _probe_seq(monkeypatch, [UP])

    def reset(*a, **k):
        raise ConnectionResetError("[Errno 104] Connection reset by peer")
    monkeypatch.setattr(retrieval, "_dense", reset)
    monkeypatch.setattr(retrieval, "_sparse", reset)
    monkeypatch.setattr("app.services.agentic.bedrock_client.embed_query", lambda q: [0.0] * 4)
    with pytest.raises(retrieval.VectorIndexUnavailable):
        asyncio.run(retrieval.search_filings("risk factors", ["NVDA"]))
    assert vh.state()["status"] == vh.DOWN


# ── live BM25 fallback ─────────────────────────────────────────────────────

@pytest.fixture
def fake_edgar():
    p = F.FakeEdgar()
    edgar.set_provider(p)
    yield p
    edgar.set_provider(None)


def test_fallback_search_returns_verbatim_filing_chunks(fake_edgar):
    from app.services.copilot.filings_rag import fallback
    out = fallback.search("wafer supply suppliers fabrication", F.TICKER, svc=FilingsService(fake_edgar))
    assert out and all(isinstance(c, FilingChunkFact) for c in out)
    top = out[0]
    assert top.ticker == F.TICKER and top.filing_type == "10-K" and top.accession == F.ACC_K25
    assert top.id.startswith("filing:") and "wafer" in top.text.lower()
    assert top.source.startswith("SEC 10-K (EDGAR, accession")
    assert sum(len(c.text.split()) for c in out) * 1.3 <= 3500 + 200


def test_fallback_section_filter_maps_tool_section_names(fake_edgar):
    from app.services.copilot.filings_rag import fallback
    out = fallback.search("customers revenue", F.TICKER, section="Risk Factors", svc=FilingsService(fake_edgar))
    assert out and all("1A" in (c.section or "") for c in out)


def test_live_sources_filings_falls_back_when_qdrant_down(monkeypatch, configured, fake_edgar):
    from app.services.copilot.sources import LiveSources
    _probe_seq(monkeypatch, [DOWN])
    t0 = time.perf_counter()
    out = asyncio.run(LiveSources().filings(F.TICKER, "wafer supply", limit=3))
    assert out and out[0].accession == F.ACC_K25
    assert time.perf_counter() - t0 < 5


def test_live_sources_filings_falls_back_on_empty_index(monkeypatch, fake_edgar):
    from app.services.copilot.sources import LiveSources

    async def empty(*a, **k):
        return []
    monkeypatch.setattr(retrieval, "search_filings", empty)
    assert asyncio.run(LiveSources().filings(F.TICKER, "wafer supply", limit=3))
    monkeypatch.setenv("COPILOT_FILINGS_FALLBACK", "0")
    assert asyncio.run(LiveSources().filings(F.TICKER, "wafer supply", limit=3)) == []


def test_pack_waits_longer_only_on_the_fallback_path(monkeypatch, configured):
    from app.services.copilot import context_pack as cp
    assert cp.filing_timeout() == max(cp.FILING_TIMEOUT_S, cp.FILING_FALLBACK_TIMEOUT_S)   # never checked
    _probe_seq(monkeypatch, [UP])
    vh.refresh()
    assert cp.filing_timeout() == cp.FILING_TIMEOUT_S


# ── exposure: /copilot/health + status probe ────────────────────────────────

def _health_client():
    from app.api import copilot as copilot_api
    app = FastAPI()
    app.include_router(copilot_api.router, prefix="/api/v1")
    return TestClient(app)


def test_health_reports_degraded_with_fallback(monkeypatch, configured):
    _probe_seq(monkeypatch, [DOWN])
    monkeypatch.setattr("app.services.agentic.bedrock_client.get_embedder", lambda: object())
    body = _health_client().get("/api/v1/copilot/health").json()
    assert body["healthy"] is False and body["status"] == "degraded"
    assert body["checks"]["qdrant"].startswith("error: ResponseHandlingException")
    assert body["filings_retrieval"] == "bm25_live_edgar" and "BM25" in body["fallback"]
    assert body["vector_index"]["status"] == "down" and body["vector_index"]["down_since"]


def test_health_ok_when_index_up(monkeypatch, configured):
    _probe_seq(monkeypatch, [UP])
    monkeypatch.setattr("app.services.agentic.bedrock_client.get_embedder", lambda: object())
    body = _health_client().get("/api/v1/copilot/health").json()
    assert body["healthy"] is True and body["status"] == "ok" and body["fallback"] is None
    assert body["checks"]["qdrant"] == "ok (1234 chunks)"


def test_status_probe_degraded_not_down(monkeypatch, configured):
    from app.services import system_probes as sp
    from app.services.system_status import DEGRADED, NOT_CONFIGURED, OK, ProbeContext
    published = []
    monkeypatch.setattr(sp, "publish_copilot_metric", published.append)
    _probe_seq(monkeypatch, [DOWN, UP])
    ctx = ProbeContext()
    r = asyncio.run(sp.probe_copilot_rag(ctx))
    assert r.status == DEGRADED and "falls back" in r.detail and r.meta["retrieval"] == "bm25_live_edgar"
    r = asyncio.run(sp.probe_copilot_rag(ctx))
    assert r.status == OK and published == ["down", "ok"]
    monkeypatch.setenv("COPILOT_FILINGS_VECTOR", "off")
    assert asyncio.run(sp.probe_copilot_rag(ctx)).status == NOT_CONFIGURED
    assert "copilot_rag" in {p.id for p in sp.default_probes()}


def test_cloudwatch_metric_is_opt_in(monkeypatch):
    from app.services import system_probes as sp
    sent = []

    class CW:
        def put_metric_data(self, **kw):
            sent.append(kw)
    monkeypatch.setitem(sp._CW, "client", CW())
    monkeypatch.setitem(sp._CW, "disabled", False)
    monkeypatch.delenv("COPILOT_CLOUDWATCH_METRICS", raising=False)
    sp.publish_copilot_metric("down")
    assert sent == []
    monkeypatch.setenv("COPILOT_CLOUDWATCH_METRICS", "1")
    sp.publish_copilot_metric("down")
    sp.publish_copilot_metric("unconfigured")
    assert len(sent) == 1 and sent[0]["Namespace"] == "QuantTrade/Copilot"
    assert sent[0]["MetricData"][0] == {"MetricName": "VectorIndexUp", "Value": 0.0, "Unit": "Count"}
