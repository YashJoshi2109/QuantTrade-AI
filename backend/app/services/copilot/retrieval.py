"""Ticker-scoped hybrid retrieval over the SEC filing index (sec_chunks_v3).

  1. ticker filter is ALWAYS applied — a search without tickers returns nothing
     (v1 ran cross-company searches whenever query analysis found no section)
  2. dense (pinned embedder, guarded) + sparse BM25 in parallel, fused with RRF
  3. recency decay (half-life COPILOT_RECENCY_HALF_LIFE_DAYS, default 540)
  4. overlapping spans collapse to the best-ranked one (a table chunk and the
     text chunk holding the same rows)
  5. optional rerank of the top 30 behind COPILOT_RERANK=cohere|haiku|off
     (default off), only for the plans in COPILOT_RERANK_TIERS (default
     "pro,admin"; free users keep plain hybrid order). Offline eval
     (scripts/eval_retrieval.py, #178): a local cross-encoder proxy gained
     +0.095 MRR@10 on v3; measure the production reranker with
     ``--rerank haiku|cohere`` before switching it on
  6. neighbour expansion: a hit is extended with the previous / next chunk
     of the same sub-heading block (``prev_id`` / ``next_id``) under a token
     budget — never across a sub-heading or section boundary
  7. defence in depth: payload ticker / embed_model re-checked after search

No HyDE / multi-query: the ticker context pack answers most questions and each
extra LLM hop added ~1s before the first token.

When Qdrant is unreachable (vector_health), ``search_filings`` raises
VectorIndexUnavailable at once instead of waiting on both legs; callers
(LiveSources.filings, filings_rag tools) fall back to live BM25 over EDGAR.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Dict, List, Optional, Sequence

from app.services.copilot import bm25
from app.services.copilot.models import FilingChunkFact
from app.services.copilot.sources import looks_injected

logger = logging.getLogger(__name__)

RRF_K = 60
HALF_LIFE_DAYS = float(os.getenv("COPILOT_RECENCY_HALF_LIFE_DAYS", "540"))
CONTEXT_TOKEN_BUDGET = int(os.getenv("COPILOT_FILING_TOKEN_BUDGET", "3500"))
CANDIDATES = 30
RERANK_MODES = ("off", "cohere", "haiku")
HAIKU_RERANK_MODEL = os.getenv("COPILOT_RERANK_HAIKU_MODEL", "claude-haiku-5-5")


class VectorIndexUnavailable(RuntimeError):
    """The Qdrant filing index cannot be used for this request."""


@dataclass
class Hit:
    id: str
    payload: dict
    score: float


def _filter(tickers: Sequence[str], filing_types: Optional[Sequence[str]], section: Optional[str]):
    from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue
    must = [FieldCondition(key="ticker", match=MatchAny(any=[t.upper() for t in tickers]))]
    if filing_types:
        must.append(FieldCondition(key="filing_type", match=MatchAny(any=list(filing_types))))
    if section:
        must.append(FieldCondition(key="section", match=MatchValue(value=section)))
    return Filter(must=must)


def rrf(lists: List[List[Hit]], k: int = RRF_K) -> List[Hit]:
    score: Dict[str, float] = {}
    keep: Dict[str, Hit] = {}
    for lst in lists:
        for rank, h in enumerate(lst):
            score[h.id] = score.get(h.id, 0.0) + 1.0 / (k + rank + 1)
            keep.setdefault(h.id, h)
    return [Hit(i, keep[i].payload, s) for i, s in sorted(score.items(), key=lambda x: -x[1])]


def recency_weight(filed: Optional[str], today: Optional[date] = None) -> float:
    try:
        d = datetime.fromisoformat(str(filed)[:10]).date()
    except Exception:
        return 0.5
    age = max(0, ((today or date.today()) - d).days)
    return 0.5 ** (age / HALF_LIFE_DAYS)


def _span(p: dict):
    a, b = p.get("char_start"), p.get("char_end")
    if a is None or b is None:
        return None
    return (p.get("accession"), p.get("document")), int(a), int(b)


def dedupe_overlaps(hits: List[Hit]) -> List[Hit]:
    kept: List[Hit] = []
    spans: list = []
    for h in hits:
        s = _span(h.payload)
        if s is not None and any(s[0] == d and s[1] < b and a < s[2] for d, a, b in spans):
            continue
        kept.append(h)
        if s is not None:
            spans.append(s)
    return kept


# ── rerank (COPILOT_RERANK) ──────────────────────────────────────────────────

def rerank_mode() -> str:
    m = os.getenv("COPILOT_RERANK", "off").strip().lower()
    return m if m in RERANK_MODES else "off"


def rerank_tiers() -> set:
    raw = os.getenv("COPILOT_RERANK_TIERS", "pro,admin")
    return {t.strip().lower() for t in raw.split(",") if t.strip()}


def effective_rerank_mode() -> str:
    """Rerank mode for THIS request: the configured mode when the caller's plan
    (ai_guard context) is in COPILOT_RERANK_TIERS, or an eval run; else off.
    No user context (background jobs) -> off."""
    mode = rerank_mode()
    if mode == "off":
        return mode
    from app.services.ai_guard import current_context
    ctx = current_context()
    if ctx is None:
        return "off"
    if ctx.is_eval or ("free" if ctx.tier == "unknown" else (ctx.tier or "free")).lower() in rerank_tiers():
        return mode
    return "off"


_HAIKU_PROMPT = ("Rank the numbered SEC filing passages by how well each answers the question. "
                 "Reply with JSON only: {{\"order\": [passage numbers, most relevant first]}} listing the "
                 "{n} most relevant.\n\nQuestion: {q}\n\n{docs}")


def _haiku_order(query: str, docs: List[str], top_n: int) -> List[int]:
    """Listwise rerank with Claude Haiku 5.5 (direct Anthropic API, guarded by ai_guard)."""
    from app.services.agentic.bedrock_client import _anthropic_llm, anthropic_configured
    if not anthropic_configured():
        raise RuntimeError("COPILOT_RERANK=haiku needs ANTHROPIC_API_KEY")
    listing = "\n\n".join(f"[{i + 1}] {d[:1200]}" for i, d in enumerate(docs))
    llm = _anthropic_llm(HAIKU_RERANK_MODEL, 400, None, effort="low")
    out = llm.invoke(_HAIKU_PROMPT.format(n=min(top_n, len(docs)), q=query[:1000], docs=listing))
    text = out.content if isinstance(out.content, str) else "".join(
        b.get("text", "") for b in out.content if isinstance(b, dict))
    m = re.search(r"\{.*\}", text, re.S)
    order = json.loads(m.group(0)).get("order", []) if m else []
    seen: List[int] = []
    for n in order:
        if isinstance(n, int) and 1 <= n <= len(docs) and n - 1 not in seen:
            seen.append(n - 1)
    return seen + [i for i in range(len(docs)) if i not in seen]


def rerank_order(mode: str, query: str, docs: List[str], top_n: int) -> List[int]:
    """Indices of ``docs`` best first, by the configured reranker."""
    if mode == "cohere":
        from app.services.agentic.bedrock_client import rerank
        ranked = rerank(query, docs, top_n)
        order = [r["index"] for r in ranked]
        return order + [i for i in range(len(docs)) if i not in order]
    if mode == "haiku":
        return _haiku_order(query, docs, top_n)
    return list(range(len(docs)))


# ── Qdrant legs ──────────────────────────────────────────────────────────────

def _dense(vec, flt, limit) -> List[Hit]:
    from qdrant_client.models import QuantizationSearchParams, SearchParams
    from app.services.copilot.sec_index import CHUNKS_COLLECTION, DENSE, qdrant
    # quantized collection: search the int8 copy, rescore 2x candidates with the originals
    params = SearchParams(quantization=QuantizationSearchParams(rescore=True, oversampling=2.0))
    r = qdrant().query_points(CHUNKS_COLLECTION, query=vec, using=DENSE, query_filter=flt,
                              limit=limit, with_payload=True, search_params=params)
    return [Hit(str(p.id), p.payload or {}, p.score) for p in r.points]


def _sparse(idx, val, flt, limit) -> List[Hit]:
    from qdrant_client.models import SparseVector
    from app.services.copilot.sec_index import CHUNKS_COLLECTION, SPARSE, qdrant
    r = qdrant().query_points(CHUNKS_COLLECTION, query=SparseVector(indices=idx, values=val),
                              using=SPARSE, query_filter=flt, limit=limit, with_payload=True)
    return [Hit(str(p.id), p.payload or {}, p.score) for p in r.points]


def _fetch(ids: List[str]) -> Dict[str, dict]:
    """Payloads of neighbour chunks, by id."""
    from app.services.copilot.sec_index import CHUNKS_COLLECTION, qdrant
    if not ids:
        return {}
    recs = qdrant().retrieve(CHUNKS_COLLECTION, ids=ids, with_payload=True, with_vectors=False)
    return {str(r.id): (r.payload or {}) for r in recs}


def _words(t: str) -> int:
    return len(t.split())


def expand(p: dict, neighbours: Dict[str, dict], max_words: int):
    """(text, char_start, char_end) of a hit grown by its next / previous chunk
    (same sub-heading block, same ticker) while it stays under ``max_words``."""
    text = p.get("text", "")
    a, b = p.get("char_start"), p.get("char_end")
    if p.get("kind", "text") != "text":
        return text, a, b
    for key, after in (("next_id", True), ("prev_id", False)):
        n = neighbours.get(p.get(key) or "")
        if not n or (n.get("ticker") or "").upper() != (p.get("ticker") or "").upper():
            continue
        t = n.get("text", "")
        if _words(text) + _words(t) > max_words:
            continue
        if after:
            text, b = f"{text}\n{t}", n.get("char_end", b)
        else:
            text, a = f"{t}\n{text}", n.get("char_start", a)
    return text, a, b


def _truncate(text: str, max_words: int) -> str:
    words = text.split()
    return text if len(words) <= max_words else " ".join(words[:max_words])


async def search_filings(query: str, tickers: Sequence[str], *, filing_types: Optional[Sequence[str]] = None,
                         section: Optional[str] = None, limit: int = 4,
                         token_budget: int = CONTEXT_TOKEN_BUDGET) -> List[FilingChunkFact]:
    tickers = [t.upper() for t in tickers if t]
    if not tickers:
        logger.info("search_filings refused: no ticker scope")
        return []
    from app.services.agentic.bedrock_client import EmbeddingUnavailable, embed_query, embedding_spec
    from app.services.copilot import vector_health
    if not await asyncio.to_thread(vector_health.available):
        raise VectorIndexUnavailable(vector_health.state().get("detail") or "vector index unavailable")
    flt = _filter(tickers, filing_types, section)
    spec = embedding_spec()

    async def dense() -> List[Hit]:
        try:
            vec = await asyncio.to_thread(embed_query, query)   # to_thread keeps the guard context
        except EmbeddingUnavailable as e:
            logger.warning("dense retrieval disabled: %s", e)
            return []
        return await asyncio.to_thread(_dense, vec, flt, CANDIDATES)

    async def sparse() -> List[Hit]:
        idx, val = bm25.encode_query(query)
        return await asyncio.to_thread(_sparse, idx, val, flt, CANDIDATES) if idx else []

    lists: List[List[Hit]] = []
    failures: List[BaseException] = []
    for r in await asyncio.gather(dense(), sparse(), return_exceptions=True):
        if isinstance(r, Exception):
            logger.warning("filing search leg failed: %s", r)
            failures.append(r)
        elif r:
            lists.append(r)
    if len(failures) == 2:
        # both Qdrant legs failed: remember it so the next requests skip Qdrant
        vector_health.mark_down(failures[-1])
        raise VectorIndexUnavailable(type(failures[-1]).__name__)
    vector_health.mark_ok()
    if not lists:
        return []

    fused = []
    for h in rrf(lists):
        p = h.payload
        if (p.get("ticker") or "").upper() not in tickers:
            continue                                   # never leak another company
        if p.get("embed_model") not in (None, spec.key):
            logger.error("dropping %s: embed_model %s != pinned %s", h.id, p.get("embed_model"), spec.key)
            continue
        fused.append(Hit(h.id, p, h.score * recency_weight(p.get("filed_date"))))
    fused.sort(key=lambda h: -h.score)
    fused = dedupe_overlaps(fused)[:CANDIDATES]

    mode = effective_rerank_mode()
    if mode != "off" and len(fused) > limit:
        try:
            docs = [f"{h.payload.get('header', '')}\n{h.payload.get('text', '')}" for h in fused]
            order = await asyncio.to_thread(rerank_order, mode, query, docs, limit * 2)
            fused = [fused[i] for i in order]
        except Exception as e:
            logger.warning("rerank (%s) skipped: %s", mode, e)

    top = fused[:limit]
    per_chunk = max(120, int(token_budget / max(1, len(top)) / 1.3))
    try:
        want = list({i for h in top for i in (h.payload.get("prev_id"), h.payload.get("next_id")) if i})
        neigh = await asyncio.to_thread(_fetch, want)
    except Exception as e:
        logger.warning("neighbour fetch failed: %s", e)
        neigh = {}

    out: List[FilingChunkFact] = []
    used = 0
    spans: list = []
    for h in top:
        p = h.payload
        text, a, b = expand(p, neigh, per_chunk)
        acc_doc = (p.get("accession"), p.get("document"))
        if a is not None and any(acc_doc == d and a < y and x < b for d, x, y in spans):
            text, a, b = p.get("text", ""), p.get("char_start"), p.get("char_end")   # expansion overlaps a better hit
        text = _truncate(text, per_chunk)
        cost = math.ceil(_words(text) * 1.3)
        if used + cost > token_budget and out:
            break
        used += cost
        if a is not None:
            spans.append((acc_doc, a, b))
        out.append(FilingChunkFact(
            id=f"filing:{h.id[:12]}", source=f"SEC {p.get('filing_type')} (EDGAR, accession {p.get('accession')})",
            as_of=p.get("filed_date"), ticker=p.get("ticker"), filing_type=p.get("filing_type") or "",
            fiscal_year=p.get("fiscal_year"), section=p.get("section"), filed_date=p.get("filed_date"),
            accession=p.get("accession"), url=p.get("url"), text=text, score=round(h.score, 5),
            suspicious=looks_injected(text), subheading=p.get("subheading"), document=p.get("document"),
            char_start=a, char_end=b))
    return out
