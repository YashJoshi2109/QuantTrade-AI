"""Ticker-scoped retrieval + SEC index invariants (Qdrant mocked)."""
import asyncio
from types import SimpleNamespace

import pytest

from app.services.copilot import bm25, retrieval, sec_index


def test_bm25_encodes_deterministically():
    i1, v1 = bm25.encode_document("Revenue increased; revenues grew. Revenue!")
    i2, _ = bm25.encode_document("Revenue increased; revenues grew. Revenue!")
    assert i1 == i2 and len(i1) == len(v1) and all(v > 0 for v in v1)
    qi, qv = bm25.encode_query("the revenue")
    assert qi and set(qi) <= set(i1) and qv == [1.0] * len(qi)


def test_search_without_ticker_never_queries():
    assert asyncio.run(retrieval.search_filings("risk factors", [])) == []


def test_filter_always_contains_ticker():
    f = retrieval._filter(["tsla"], None, None)
    assert f.must[0].key == "ticker" and f.must[0].match.any == ["TSLA"]


def _hit(i, ticker, model="openai:text-embedding-3-small:1536", filed="2026-01-29"):
    return retrieval.Hit(i, {"ticker": ticker, "embed_model": model, "filed_date": filed, "text": f"text {i}",
                             "parent_id": None, "filing_type": "10-K", "section": "Risk Factors",
                             "accession": "a", "fiscal_year": 2025}, 1.0)


def _search_env(monkeypatch, dense, sparse, fetch=None):
    monkeypatch.setenv("EMBED_MODEL", "openai:text-embedding-3-small:1536")
    from app.services.agentic import bedrock_client as bc
    monkeypatch.setattr(bc, "embed_query", lambda q: [0.1] * 1536)
    monkeypatch.setattr(retrieval, "_dense", lambda v, f, n: dense)
    monkeypatch.setattr(retrieval, "_sparse", lambda i, v, f, n: sparse)
    monkeypatch.setattr(retrieval, "_fetch", fetch or (lambda ids: {}))
    # Qdrant is mocked above: report the (cached) index health as up
    from app.services.copilot import vector_health
    monkeypatch.setattr(vector_health, "available", lambda: True)


def test_off_ticker_and_model_drift_dropped(monkeypatch):
    _search_env(monkeypatch, [_hit("a", "TSLA"), _hit("b", "AMZN"), _hit("c", "TSLA", model="bedrock:titan:1024")],
                [_hit("d", "TSLA")])
    out = asyncio.run(retrieval.search_filings("risk", ["TSLA"], limit=5))
    assert {c.ticker for c in out} == {"TSLA"}
    assert {c.id for c in out} == {"filing:a", "filing:d"}


def _v3(i, start, end, prev=None, nxt=None, kind="text", text=None):
    h = _hit(i, "TSLA")
    h.payload.update(char_start=start, char_end=end, document="t.htm", prev_id=prev, next_id=nxt, kind=kind,
                     text=text or f"text {i}", subheading="Demand")
    return h


def test_overlapping_spans_collapse_and_neighbours_expand(monkeypatch):
    # table chunk "t" covers the same rows as text chunk "a": only the better-ranked one survives
    hits = [_v3("a", 0, 100, nxt="n1"), _v3("t", 50, 90, kind="table", text="| row | 1 |"), _v3("b", 500, 600)]
    neigh = {"n1": {**_v3("n1", 101, 200).payload, "text": "next words"}}
    _search_env(monkeypatch, hits, [], fetch=lambda ids: {i: neigh[i] for i in ids if i in neigh})
    out = asyncio.run(retrieval.search_filings("demand", ["TSLA"], limit=5))
    assert [c.id for c in out] == ["filing:a", "filing:b"]
    assert out[0].text == "text a\nnext words" and (out[0].char_start, out[0].char_end) == (0, 200)
    assert out[0].subheading == "Demand" and out[0].document == "t.htm"
    assert "char_start" not in out[0].model_dump()           # offsets are not grounding numbers


def test_rerank_is_off_by_default_and_env_gated(monkeypatch):
    monkeypatch.delenv("COPILOT_RERANK", raising=False)
    assert retrieval.rerank_mode() == "off"
    monkeypatch.setenv("COPILOT_RERANK", "cohere")
    assert retrieval.rerank_mode() == "cohere"
    monkeypatch.setenv("COPILOT_RERANK", "bogus")
    assert retrieval.rerank_mode() == "off"
    calls = []
    monkeypatch.setenv("COPILOT_RERANK", "haiku")
    monkeypatch.setattr(retrieval, "rerank_order", lambda m, q, docs, n: calls.append(m) or list(reversed(range(len(docs)))))
    _search_env(monkeypatch, [_v3(x, k * 1000, k * 1000 + 10) for k, x in enumerate("abcdef")], [])
    from app.services import ai_guard

    def search_as(tier):
        with ai_guard.use_context(ai_guard.GuardContext(feature="copilot", user_id=1, tier=tier)):
            return asyncio.run(retrieval.search_filings("demand", ["TSLA"], limit=2))

    out = search_as("pro")
    assert calls == ["haiku"] and [c.id for c in out] == ["filing:f", "filing:e"]
    out = search_as("free")                     # free plan: plain hybrid order, no rerank call
    assert calls == ["haiku"] and [c.id for c in out] != ["filing:f", "filing:e"]


def test_haiku_rerank_parses_order(monkeypatch):
    from types import SimpleNamespace as NS
    from app.services.agentic import bedrock_client as bc
    monkeypatch.setattr(bc, "anthropic_configured", lambda: True)
    monkeypatch.setattr(bc, "_anthropic_llm", lambda *a, **k: NS(invoke=lambda p: NS(content='{"order": [3, 1, 9]}')))
    assert retrieval.rerank_order("haiku", "q", ["a", "b", "c"], 2) == [2, 0, 1]


def test_recency_decay_orders_newer_first():
    assert retrieval.recency_weight("2026-11-01") > retrieval.recency_weight("2022-11-01")


@pytest.fixture
def k25():
    """The synthetic FY2025 10-K, loaded through filings_rag (no network)."""
    from app.services.copilot.filings_rag.store import FilingsService
    from . import filings_fixtures as F
    svc = FilingsService(F.FakeEdgar())
    ref = next(r for r in svc.filings(F.TICKER, ["10-K"], 3) if r.accession == F.ACC_K25)
    return svc.load(ref)


def test_v3_chunks_carry_spans_headers_and_neighbours(k25):
    chunks = sec_index.build_chunks(k25)
    assert sec_index.CHUNKS_COLLECTION == "sec_chunks_v3" and chunks
    ids = {c.id for c in chunks}
    for c in chunks:
        p = c.payload
        if p["kind"] == "text":                                   # verbatim span of the parsed filing
            assert k25.doc.text[p["char_start"]:p["char_end"]] == p["text"]
        assert c.header.startswith("FIXTURE CORP 10-K FY") and p["section_label"] in c.header
        assert c.embed_text.startswith(c.header) and c.header not in p["text"]
        assert p["prev_id"] in ids | {None} and p["next_id"] in ids | {None}
    assert {"Risk Factors", "MD&A"} <= {c.payload["section"] for c in chunks}
    # ids are deterministic content hashes
    assert [c.id for c in sec_index.build_chunks(k25)] == [c.id for c in chunks]


class FakeQdrant:
    def __init__(self, existing=()):
        self.existing = set(existing)
        self.upserts = []

    def retrieve(self, coll, ids, with_payload=False, with_vectors=False):
        return [SimpleNamespace(id=i) for i in ids if i in self.existing]

    def upsert(self, coll, points):
        self.upserts.append((coll, points))
        self.existing.update(p.id for p in points)


def test_index_skips_existing_and_refuses_zero_vectors(monkeypatch, k25):
    spec = SimpleNamespace(dim=4, key="openai:test:4")
    q = FakeQdrant()
    monkeypatch.setattr(sec_index, "qdrant", lambda: q)
    embedded = []

    def embed(texts):
        embedded.extend(texts)
        return [[0.1, 0.2, 0.3, 0.4] for _ in texts]

    n = sec_index.index_document(k25, embed, spec)
    assert n > 0
    pts = [p for c, ps in q.upserts if c == sec_index.CHUNKS_COLLECTION for p in ps]
    assert all(p.payload["embed_model"] == "openai:test:4" and p.payload["embed_dim"] == 4 for p in pts)
    assert all(sec_index.SPARSE in p.vector for p in pts)
    assert all(t.startswith("FIXTURE CORP 10-K") for t in embedded)      # contextual header is embedded
    # re-ingest: everything exists -> no embedding call, nothing written
    before = len(embedded)
    assert sec_index.index_document(k25, embed, spec) == 0 and len(embedded) == before

    q2 = FakeQdrant()
    monkeypatch.setattr(sec_index, "qdrant", lambda: q2)
    with pytest.raises(RuntimeError, match="refusing"):
        sec_index.index_document(k25, lambda ts: [[0.0] * 4 for _ in ts], spec)
    with pytest.raises(RuntimeError, match="refusing"):
        sec_index.index_document(k25, lambda ts: [[0.1] * 3 for _ in ts], spec)
    assert not q2.upserts


def test_sec_refresh_indexes_through_filings_rag(monkeypatch):
    from app.services.copilot import sec_refresh
    from app.services.copilot.filings_rag.store import FilingsService
    from . import filings_fixtures as F
    svc = FilingsService(F.FakeEdgar())
    monkeypatch.setattr(sec_index, "accession_indexed", lambda t, a: False)
    seen = []
    monkeypatch.setattr(sec_index, "index_document", lambda ld, e, s: seen.append((ld.form, ld.ref.accession)) or 1)
    n = asyncio.run(sec_refresh.refresh_ticker(F.TICKER, None, None, None, svc=svc))
    forms = [f for f, _ in seen]
    assert n == len(seen) and forms.count("10-K") == 3 and "10-Q" in forms     # 3 years of annual reports
    assert "EX-99.1" in forms                                   # earnings 8-K press release
    assert sec_refresh._seen_key("AAPL") == f"copilot:sec:seen:{sec_index.CHUNKS_COLLECTION}:AAPL"


def test_sec_refresh_selects_only_new_accessions():
    from app.services.copilot.sec_refresh import select_new
    F = lambda acc, form, d: SimpleNamespace(accession_num=acc, filing_type=form, filed_date=d)
    fl = [F("k1", "10-K", "2026-01-29"), F("k0", "10-K", "2025-01-29"), F("q3", "10-Q", "2026-10-22"),
          F("q2", "10-Q", "2026-07-22"), F("q1", "10-Q", "2026-04-22"), F("q0", "10-Q", "2025-10-22"),
          F("s", "S-8", "2026-05-01")]
    first = [f.accession_num for f in select_new(fl, set(), first_run=True)]
    assert first == ["q3", "q2", "q1", "k1", "k0"]          # newest 3 10-Qs, both 10-Ks; S-8 never
    later = [f.accession_num for f in select_new(fl, {"k1", "q3", "q2", "q1", "q0", "k0"}, first_run=False)]
    assert later == []
    # depth is the same on every run: q0 (4th 10-Q) is never pulled in later
    assert [f.accession_num for f in select_new(fl, {"k1", "q3", "q2", "q1", "k0"})] == []


def test_sec_refresh_forms_and_depth():
    from app.services.copilot.sec_refresh import FORM_DEPTH, LISTED_FORMS, select_new
    assert {"20-F", "40-F", "6-K", "10-K/A"} <= set(FORM_DEPTH) and "10-K/A" not in LISTED_FORMS
    F = lambda acc, form, d: SimpleNamespace(accession_num=acc, filing_type=form, filed_date=d)
    fl = [F(f"a{y}", "20-F", f"{y}-04-01") for y in range(2021, 2027)] + [
        F("x1", "6-K", "2026-11-01"), F("x2", "6-K", "2026-10-01"), F("x3", "6-K", "2026-09-01"),
        F("ka2", "10-K/A", "2026-04-20"), F("ka1", "10-K/A", "2025-04-20")]
    got = [f.accession_num for f in select_new(fl, set())]
    assert got == ["x1", "x2", "ka2", "a2026", "a2025", "a2024"]


def test_sec_refresh_universe_priority(monkeypatch):
    from app.services import stock_briefs
    from app.services.copilot import sec_refresh
    monkeypatch.setattr(stock_briefs, "universe_symbols", lambda: ["zts", "AAPL", "ZBRA"])
    u = sec_refresh.universe()
    assert u[:len(sec_refresh.UNIVERSE)] == sec_refresh.UNIVERSE and u[-2:] == ["ZTS", "ZBRA"]
    assert len(u) == len(set(u))


def test_sec_refresh_stops_at_capacity(monkeypatch):
    from app.services.copilot import sec_refresh
    from app.services.agentic import bedrock_client as bc
    monkeypatch.setattr(sec_index, "ensure_collections", lambda d: None)
    monkeypatch.setattr(sec_index, "chunk_count", lambda: sec_refresh.MAX_CHUNKS)
    monkeypatch.setattr(bc, "embedding_spec", lambda: SimpleNamespace(dim=1536, key="openai:x:1536"))
    called = []

    async def fake_refresh(*a, **k):
        called.append(a[0])
        return 1

    monkeypatch.setattr(sec_refresh, "refresh_ticker", fake_refresh)
    st = asyncio.run(sec_refresh.run_once(None, tickers=["AAPL", "MSFT"]))
    assert st["stopped"] == "capacity" and called == []


def test_existing_collection_gets_quantized_once(monkeypatch):
    calls = []
    c = SimpleNamespace(update_collection=lambda name, **kw: calls.append(kw))
    monkeypatch.setenv("COPILOT_QDRANT_QUANTIZE", "1")
    plain = SimpleNamespace(config=SimpleNamespace(quantization_config=None))
    assert sec_index.ensure_storage_layout(c, plain) is True
    assert calls and calls[0]["quantization_config"].scalar.always_ram is True
    done = SimpleNamespace(config=SimpleNamespace(quantization_config=object()))
    assert sec_index.ensure_storage_layout(c, done) is False and len(calls) == 1
    monkeypatch.setenv("COPILOT_QDRANT_QUANTIZE", "0")
    assert sec_index.ensure_storage_layout(c, plain) is False


def test_sec_refresh_frees_each_parsed_filing(monkeypatch):
    """The news-worker must not keep parsed filings around (512 MB container)."""
    from app.services.copilot import sec_refresh
    from app.services.copilot.filings_rag.store import FilingsService
    from . import filings_fixtures as F
    svc = FilingsService(F.FakeEdgar())
    monkeypatch.setattr(sec_index, "accession_indexed", lambda t, a: False)
    held = []
    monkeypatch.setattr(sec_index, "index_document", lambda ld, e, s: held.append(len(svc._mem)) or 1)
    released = []
    real = sec_refresh.release_memory
    monkeypatch.setattr(sec_refresh, "release_memory", lambda s=None: (real(s), released.append(len(svc._mem))))
    asyncio.run(sec_refresh.refresh_ticker(F.TICKER, None, None, None, svc=svc))
    assert released and all(n == 0 for n in released)      # cache emptied after every filing
    assert max(held) <= 2                                   # at most a filing + its press release


def test_filings_mem_docs_env(monkeypatch):
    import importlib
    from app.services.copilot.filings_rag import store
    monkeypatch.setenv("FILINGS_MEM_DOCS", "1")
    assert importlib.reload(store).MEM_DOCS == 1
    monkeypatch.delenv("FILINGS_MEM_DOCS")
    assert importlib.reload(store).MEM_DOCS == 16
