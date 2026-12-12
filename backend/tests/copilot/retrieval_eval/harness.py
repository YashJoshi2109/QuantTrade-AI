"""Retrieval eval harness: labeled questions over recorded real SEC filings.

Chunkings ("configs")
  v2            the previous Qdrant index (sec_index v2, frozen copy below):
                BeautifulSoup get_text of the primary document truncated at
                5 MB, regex item split, 280-word sentence packs, no header,
                no tables.  Chunks are mapped back onto the parsed filing text
                (whitespace-insensitive) so they can be graded by char span.
  v3            the unified chunker (filings_rag.parse.split_sections +
                index.chunk_section) over every section, contextual header
                "{company} {form} FY{fy} · {section} · {subheading}" in front
                of each chunk for BM25 + embedding, markdown table chunks.
  v3-noheader   v3 without the contextual header (ablation)
  v3-notables   v3 without table chunks (ablation)

Legs (each ticker-scoped: the pool is every chunk of that ticker's filings)
  bm25      the production sparse leg: bm25.encode_document weights x IDF
            (Qdrant Modifier.IDF), query = unit weights (bm25.encode_query)
  dense     cosine over embeddings (default: local all-MiniLM-L6-v2, a
            free offline proxy for the production text-embedding-3-small;
            --embedder openai records the production model, opt-in, paid)
  hybrid    RRF (k=60) of the top-30 of both legs, x recency weight (prod)
  reranked  hybrid top-30 -> reranker -> order (local cross-encoder proxy,
            or cohere / haiku opt-in, paid)

Metrics per case (relevant = a chunk whose span overlaps a gold span):
  recall@k  1 if any relevant chunk is in the top k (hit rate)
  MRR@10    1 / rank of the first relevant chunk (0 beyond 10)
  nDCG@10   binary gains, ideal = min(#relevant in pool, 10)
  cov@5     share of the gold span's chars covered by the top-5 context
            (after neighbour expansion when enabled)
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from app.services.copilot import bm25

import corpus  # noqa: E402  (sys.path: tests/copilot/retrieval_eval)

CACHE = Path(os.getenv("RETRIEVAL_EVAL_CACHE", str(corpus.HERE / ".cache")))
TODAY = date(2026, 11, 28)            # fixed: recency weights are deterministic
CANDIDATES = 30
RRF_K = 60


@dataclass
class EvalChunk:
    accession: str
    start: int                        # span in the parsed filing text (-1: unmapped)
    end: int
    text: str                         # what retrieval sees (header + body)
    filed: str
    kind: str = "text"
    expand: Tuple[int, int] = (-1, -1)   # (start, end) after neighbour expansion


@dataclass
class Pool:
    ticker: str
    chunks: List[EvalChunk] = field(default_factory=list)


# ── v2 (frozen copy of the previous sec_index chunker) ───────────────────────

_V2_PATTERNS = [(re.compile(r"item\s+1[.\s:](?!a)", re.I), "Business"), (re.compile(r"item\s+1a[.\s:]", re.I), "Risk Factors"),
                (re.compile(r"item\s+7[.\s:](?!a)", re.I), "MD&A"), (re.compile(r"item\s+7a[.\s:]", re.I), "Quantitative Market Risk"),
                (re.compile(r"item\s+8[.\s:]", re.I), "Financial Statements"), (re.compile(r"item\s+9a[.\s:]", re.I), "Controls"),
                (re.compile(r"item\s+2[.\s:]\s*management", re.I), "MD&A (10-Q)"), (re.compile(r"item\s+2\.02", re.I), "8-K 2.02")]
_V2_SENT = re.compile(r"(?<=[.!?])\s+(?=[A-Z(\"'])")


def _v2_text(raw: bytes) -> str:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(raw[:5 * 1024 * 1024], "html.parser")       # MAX_FILING_BYTES truncation
    for tag in soup(["script", "style", "ix:header", "xbrli:xbrl", "xbrl"]):
        tag.decompose()
    for tag in soup(["ix:nonnumeric", "ix:nonfraction"]):
        tag.unwrap()
    return soup.get_text(separator="\n", strip=True)


def _v2_pack(sentences: List[str], max_words: int, overlap: int) -> List[str]:
    chunks, cur, n = [], [], 0
    for s in sentences:
        w = len(s.split())
        if w > max_words:
            if cur:
                chunks.append(" ".join(cur)); cur, n = [], 0
            words = s.split()
            chunks += [" ".join(words[i:i + max_words]) for i in range(0, len(words), max_words)]
            continue
        if n + w > max_words and cur:
            chunks.append(" ".join(cur))
            cur = cur[-overlap:] if overlap else []
            n = sum(len(x.split()) for x in cur)
        cur.append(s)
        n += w
    if cur:
        chunks.append(" ".join(cur))
    return chunks


def v2_chunks(text: str) -> List[str]:
    bounds = sorted((m.start(), name) for rx, name in _V2_PATTERNS for m in rx.finditer(text))
    secs = []
    for i, (start, name) in enumerate(bounds):
        end = bounds[i + 1][0] if i + 1 < len(bounds) else len(text)
        body = text[start:end].strip()
        if len(body.split()) >= 40:
            secs.append(body)
    out = []
    for body in secs or [text.strip()]:
        sentences = [s.strip() for s in _V2_SENT.split(re.sub(r"\s+", " ", body)) if s.strip()]
        for p in _v2_pack(sentences, 2400, 0):
            out += _v2_pack([s.strip() for s in _V2_SENT.split(p) if s.strip()], 280, 1)
    return list(dict.fromkeys(out))


class _NoWs:
    """Whitespace-free view of a text with an offset map back to the original."""

    def __init__(self, text: str):
        keep = [i for i, ch in enumerate(text) if not ch.isspace()]
        self.s = "".join(text[i] for i in keep)
        self.pos = keep

    def find(self, snippet: str, frm: int = 0) -> Tuple[int, int]:
        probe = re.sub(r"\s+", "", snippet)
        if len(probe) < 30:
            return -1, -1
        k = self.s.find(probe[:60], frm)
        if k < 0:
            return -1, -1
        e = min(len(self.pos) - 1, k + len(probe) - 1)
        return self.pos[k], self.pos[e] + 1


# ── pools ────────────────────────────────────────────────────────────────────

def build_pools(config: str, expand_words: int = 0) -> Dict[str, Pool]:
    from app.services.copilot.filings_rag.index import chunk_body, document_chunks, expand_span
    pools: Dict[str, Pool] = {}
    for f in corpus.manifest():
        ld = corpus.load(f["accession"])
        pool = pools.setdefault(f["ticker"], Pool(f["ticker"]))
        if config == "v2":
            raw = gzip.decompress((corpus.FIXTURES / f["file"]).read_bytes())
            view = _NoWs(ld.doc.text)
            for t in v2_chunks(_v2_text(raw)):
                a, b = view.find(t)
                pool.chunks.append(EvalChunk(f["accession"], a, b, t, f["filing_date"], expand=(a, b)))
            continue
        chunks = document_chunks(ld.doc, ld.sections, ld.form, tables=(config != "v3-notables"))
        for i, c in enumerate(chunks):
            head = ld.header(c) if config != "v3-noheader" else ""
            body = chunk_body(ld.doc, c)
            ex = (c.start, c.end)
            if expand_words and c.kind == "text":
                lo, hi = expand_span(chunks, i, expand_words, ld.doc)
                ex = (chunks[lo].start, chunks[hi].end)
            pool.chunks.append(EvalChunk(f["accession"], c.start, c.end, (head + "\n" + body) if head else body,
                                         f["filing_date"], c.kind, ex))
    return pools


# ── legs ─────────────────────────────────────────────────────────────────────

class SparseLeg:
    """Production sparse scoring: Qdrant IDF x bm25.encode_document weights."""

    def __init__(self, pool: Pool):
        self.docs = [dict(zip(*bm25.encode_document(c.text))) for c in pool.chunks]
        df: Dict[int, int] = {}
        for d in self.docs:
            for t in d:
                df[t] = df.get(t, 0) + 1
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - k + 0.5) / (k + 0.5)) for t, k in df.items()}

    def rank(self, query: str, top: int) -> List[int]:
        q, _ = bm25.encode_query(query)
        sc = [(sum(self.idf.get(t, 0.0) * d.get(t, 0.0) for t in q), i) for i, d in enumerate(self.docs)]
        sc = [(s, i) for s, i in sc if s > 0]
        sc.sort(key=lambda x: (-x[0], x[1]))
        return [i for _, i in sc[:top]]


class Embedder:
    """Cached embeddings (local MiniLM proxy by default; OpenAI opt-in)."""

    def __init__(self, name: str = "minilm"):
        self.name = name
        self._model = None
        CACHE.mkdir(parents=True, exist_ok=True)

    def _encode(self, texts: List[str]) -> List[List[float]]:
        if self.name == "minilm":
            if self._model is None:
                from sentence_transformers import SentenceTransformer
                self._model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2", device="cpu")
            return [list(map(float, v)) for v in self._model.encode(texts, batch_size=64, normalize_embeddings=True)]
        if self.name == "openai":                     # opt-in, paid (~$0.02 per 1M tokens)
            from openai import OpenAI
            r = OpenAI().embeddings.create(model="text-embedding-3-small", input=[t[:8000] for t in texts])
            return [_unit(d.embedding) for d in r.data]
        raise ValueError(self.name)

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        key = hashlib.sha1(("\x1e".join([self.name, *texts])).encode()).hexdigest()[:20]
        p = CACHE / f"emb_{self.name}_{key}.json.gz"
        if p.exists():
            return json.loads(gzip.decompress(p.read_bytes()))
        out: List[List[float]] = []
        for i in range(0, len(texts), 256):
            out += [[round(x, 5) for x in v] for v in self._encode(list(texts[i:i + 256]))]
        p.write_bytes(gzip.compress(json.dumps(out).encode()))
        return out


def _unit(v: Sequence[float]) -> List[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


class DenseLeg:
    def __init__(self, pool: Pool, embedder: Embedder):
        self.vecs = embedder.embed([c.text for c in pool.chunks])
        self.embedder = embedder

    def rank(self, query: str, top: int, qvec: Optional[List[float]] = None) -> List[int]:
        q = qvec or self.embedder.embed([query])[0]
        sc = sorted(((sum(a * b for a, b in zip(q, v)), i) for i, v in enumerate(self.vecs)), key=lambda x: (-x[0], x[1]))
        return [i for _, i in sc[:top]]


def recency(filed: str) -> float:
    from app.services.copilot.retrieval import recency_weight
    return recency_weight(filed, today=TODAY)


def hybrid(pool: Pool, sparse: List[int], dense: List[int]) -> List[int]:
    score: Dict[int, float] = {}
    for lst in (sparse, dense):
        for r, i in enumerate(lst):
            score[i] = score.get(i, 0.0) + 1.0 / (RRF_K + r + 1)
    return [i for i, _ in sorted(((i, s * recency(pool.chunks[i].filed)) for i, s in score.items()),
                                 key=lambda x: (-x[1], x[0]))]


def dedupe(pool: Pool, ranking: List[int]) -> List[int]:
    from app.services.copilot.filings_rag.retrieve import dedupe_overlaps
    return dedupe_overlaps(ranking, lambda i: (pool.chunks[i].accession, pool.chunks[i].start, pool.chunks[i].end)
                           if pool.chunks[i].start >= 0 else (f"unmapped{i}", 0, 1))


# ── rerankers ────────────────────────────────────────────────────────────────

def reranker(name: str) -> Callable[[str, List[str]], List[int]]:
    """fn(query, docs) -> doc indices, best first."""
    if name == "ce":                                    # local proxy (free)
        from sentence_transformers import CrossEncoder
        m = CrossEncoder("cross-encoder/ms-marco-MiniLM-L-6-v2", device="cpu")

        def ce(q, docs):
            s = m.predict([(q, d[:2000]) for d in docs], batch_size=32)
            return sorted(range(len(docs)), key=lambda i: -float(s[i]))
        return ce
    if name in ("cohere", "haiku"):                     # production rerankers (paid, opt-in)
        from app.services.copilot.retrieval import rerank_order
        return lambda q, docs: rerank_order(name, q, docs, len(docs))
    raise ValueError(name)


# ── metrics ──────────────────────────────────────────────────────────────────

def relevant(c: EvalChunk, case: Dict) -> bool:
    return c.accession == case["accession"] and c.start >= 0 and any(c.start < b and a < c.end for a, b in case["gold"])


def coverage(pool: Pool, top: List[int], case: Dict) -> float:
    gold = [(a, b) for a, b in case["gold"]]
    total = sum(b - a for a, b in gold)
    spans = sorted(pool.chunks[i].expand for i in top if pool.chunks[i].accession == case["accession"]
                   and pool.chunks[i].expand[0] >= 0)
    covered = 0
    for a, b in gold:
        pos = a
        for s, e in spans:
            if e <= pos or s >= b:
                continue
            s = max(s, pos)
            e = min(e, b)
            if e > s:
                covered += e - s
                pos = e
    return covered / total if total else 0.0


def score_case(pool: Pool, ranking: List[int], case: Dict) -> Dict[str, float]:
    rel = [relevant(pool.chunks[i], case) for i in ranking[:10]]
    # ideal list = relevant chunks that survive the same overlap dedupe as the ranking
    n_rel = len(dedupe(pool, [i for i, c in enumerate(pool.chunks) if relevant(c, case)]))
    first = next((k for k, r in enumerate(rel) if r), None)
    dcg = sum(1.0 / math.log2(k + 2) for k, r in enumerate(rel) if r)
    idcg = sum(1.0 / math.log2(k + 2) for k in range(min(n_rel, 10)))
    return {"recall@5": float(any(rel[:5])), "recall@10": float(any(rel)),
            "mrr@10": 0.0 if first is None else 1.0 / (first + 1),
            "ndcg@10": dcg / idcg if idcg else 0.0, "cov@5": coverage(pool, ranking[:5], case)}


def mean(rows: List[Dict[str, float]]) -> Dict[str, float]:
    keys = rows[0].keys() if rows else []
    return {k: round(sum(r[k] for r in rows) / len(rows), 3) for k in keys}


def evaluate(config: str, legs: Sequence[str] = ("bm25",), embedder: str = "minilm", rerank: Optional[str] = None,
             expand_words: int = 0, cases: Optional[List[Dict]] = None, per_kind: bool = False) -> Dict[str, Dict]:
    cases = cases if cases is not None else corpus.cases()
    pools = build_pools(config, expand_words)
    emb = Embedder(embedder) if any(l in legs for l in ("dense", "hybrid", "reranked")) else None
    sparse = {t: SparseLeg(p) for t, p in pools.items()}
    dense = {t: DenseLeg(p, emb) for t, p in pools.items()} if emb else {}
    qvecs = dict(zip([c["question"] for c in cases], emb.embed([c["question"] for c in cases]))) if emb else {}
    rr = reranker(rerank) if rerank and "reranked" in legs else None
    rows: Dict[str, List[Tuple[str, Dict[str, float]]]] = {l: [] for l in legs}
    for case in cases:
        pool = pools[case["ticker"]]
        q = case["question"]
        s = sparse[case["ticker"]].rank(q, 50)
        d = dense[case["ticker"]].rank(q, 50, qvecs[q]) if emb else []
        h = hybrid(pool, s[:CANDIDATES], d[:CANDIDATES]) if emb else []
        out = {"bm25": s, "dense": d, "hybrid": h}
        if rr is not None:
            top = dedupe(pool, h)[:CANDIDATES]
            order = rr(q, [pool.chunks[i].text for i in top])
            out["reranked"] = [top[k] for k in order]
        for leg in legs:
            if leg in out:
                rows[leg].append((case["kind"], score_case(pool, dedupe(pool, out[leg]), case)))
    res = {leg: mean([r for _, r in rs]) for leg, rs in rows.items() if rs}
    if per_kind:
        for leg, rs in rows.items():
            for kind in ("text", "table"):
                sub = [r for k, r in rs if k == kind]
                if sub:
                    res[f"{leg}[{kind}]"] = mean(sub)
    if config == "v2":
        n = sum(len(p.chunks) for p in pools.values())
        res["_mapped"] = {"chunks": n, "mapped": round(sum(c.start >= 0 for p in pools.values() for c in p.chunks) / n, 3)}
    return res
