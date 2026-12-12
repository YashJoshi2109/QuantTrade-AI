"""Retrieval eval: label integrity + a BM25 regression floor (offline, no paid calls).

The full per-leg report (dense / hybrid / reranked, v2 vs v3) is
``scripts/eval_retrieval.py``; the dense leg needs a local embedding model, so
only the production sparse (BM25) leg runs here.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import corpus  # noqa: E402
import harness  # noqa: E402


@pytest.fixture(scope="module")
def cases():
    return corpus.cases()


def test_cases_are_labeled_against_recorded_filings(cases):
    accs = {f["accession"] for f in corpus.manifest()}
    assert len(cases) >= 100
    assert len({c["id"] for c in cases}) == len(cases)
    assert len({c["ticker"] for c in cases}) >= 10
    assert {c["kind"] for c in cases} == {"text", "table"}
    for c in cases:
        assert c["accession"] in accs and c["question"].strip()
        ld = corpus.load(c["accession"])
        # gold spans are reproducible from the verbatim anchor with the current parser
        assert corpus.gold_spans(ld, c) == c["gold"], c["id"]
        a, b = c["gold"][0]
        if c["kind"] == "text":
            assert ld.doc.text[a:b].startswith(c["anchor"]), c["id"]
        else:
            assert c["anchor"] in ld.doc.text[a:b], c["id"]


def test_fixtures_parse_into_sections_and_tables():
    for f in corpus.manifest():
        ld = corpus.load(f["accession"])
        keys = {s.key for s in ld.sections}
        assert ("I-1A" in keys) if f["form"] == "10-K" else ("I-2" in keys), f["file"]
        if f["ticker"] != "JPM":                       # JPM prints its financials in an exhibit
            assert any(c.kind == "table" for c in ld.chunks), f["file"]


def test_bm25_leg_regression_floor(cases):
    m = harness.evaluate("v3", ["bm25"], cases=cases)["bm25"]
    # measured 2026-11-28: recall@5 0.821, recall@10 0.910, MRR@10 0.673, nDCG@10 0.668
    assert m["recall@5"] >= 0.78 and m["recall@10"] >= 0.88
    assert m["mrr@10"] >= 0.62 and m["ndcg@10"] >= 0.60


def test_contextual_header_helps_bm25(cases):
    with_h = harness.evaluate("v3", ["bm25"], cases=cases)["bm25"]
    without = harness.evaluate("v3-noheader", ["bm25"], cases=cases)["bm25"]
    assert with_h["mrr@10"] > without["mrr@10"]
