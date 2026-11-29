"""SEC filing index in Qdrant (v3): unified chunking, ids, upsert.

v3 (collection ``sec_chunks_v3``) indexes exactly the chunks the live
filings_rag path ranks, so both paths agree on what a passage is:

  * filing HTML -> ``filings_rag.parse`` (normalized text, sections, tables)
    -> ``filings_rag.index.document_chunks``: section-bounded text chunks of
    every item (sub-headings start chunks) + row-wise markdown table chunks of
    the financial sections (10-K Items 5/7/7A/8/15, 10-Q Part I Items 1-3).
  * every payload carries ``char_start`` / ``char_end`` into the parsed
    document (``document``), the sub-heading, page and HTML anchor, so a hit is
    citable to the exact span and maps 1:1 onto a filings_rag chunk.
  * a contextual header "{company} {form} FY{fy} · {section} · {subheading}"
    is prepended to the text that is embedded and BM25-encoded (``header``
    payload field); ``text`` is what users and the model see.
  * ``prev_id`` / ``next_id`` link neighbouring text chunks inside the same
    sub-heading block, for neighbour expansion at query time (retrieval.py).
    v2's separate parents collection is gone.

Kept from v2: ids are content hashes (re-ingest is a no-op), a point is never
written without a real dense vector of the pinned dimension, every point stores
``embed_model`` + ``embed_dim`` (retrieval fails closed on drift), sparse BM25
vectors (collection modifier=IDF) for hybrid search, no torch.

A changed payload / chunking needs a NEW collection name (re-index with
scripts/reindex_copilot_filings.py --reset-seen).  Runs in the news-worker
(sec_refresh) and the reindex script, never in the API process.
"""
from __future__ import annotations

import hashlib
import logging
import os
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Dict, List, Optional, Sequence

from app.services.copilot import bm25

logger = logging.getLogger(__name__)

CHUNKER_VERSION = 3
CHUNKS_COLLECTION = os.getenv("COPILOT_CHUNKS_COLLECTION", "sec_chunks_v3")
DENSE = "dense"
SPARSE = "bm25"
EMBED_BATCH = 64
_NS = uuid.UUID("6f1c9c1e-4a52-4f0e-9a39-2f0d1d6c0b7e")

# filings_rag section keys -> the section names the copilot's search_filings tool filters on
SECTION_NAMES = {"business": "Business", "risk_factors": "Risk Factors", "mdna": "MD&A",
                 "market_risk": "Quantitative Market Risk", "financial_statements": "Financial Statements",
                 "cybersecurity": "Cybersecurity", "legal_proceedings": "Legal Proceedings",
                 "controls": "Controls & Procedures", "properties": "Properties",
                 "results_of_operations": "Results of Operations", "exhibit": "Exhibit"}


@dataclass
class IndexChunk:
    id: str
    text: str                     # shown to users / the model (verbatim, or table markdown)
    header: str                   # retrieval-only context
    payload: Dict = field(default_factory=dict)

    @property
    def embed_text(self) -> str:
        return f"{self.header}\n{self.text}" if self.header else self.text


def content_id(*parts: str) -> str:
    """Deterministic point id from content (re-ingest = same id)."""
    return str(uuid.uuid5(_NS, hashlib.sha256("\x1f".join(parts).encode()).hexdigest()))


def section_name(ld, sec) -> str:
    """Filterable section name (search_filings tool enum) for a filings_rag section."""
    from app.services.copilot.filings_rag.parse import form_family
    key = sec.section_key(ld.form)
    if key is None and form_family(ld.form) == "10-K" and (sec.part, sec.item) == ("IV", "15"):
        key = "financial_statements"           # statements printed under Item 15 (Item 8 cross-references)
    return SECTION_NAMES.get(key or "", sec.title or sec.label)


def build_chunks(ld) -> List[IndexChunk]:
    """Index chunks of one loaded filing document (filings_rag ``LoadedDoc``)."""
    from app.services.copilot.filings_rag.index import chunk_body, neighbours
    from app.services.copilot.filings_rag.parse import PARSER_VERSION
    r = ld.ref
    chunks = ld.chunks
    ids: List[str] = []
    for c in chunks:
        ids.append(content_id(r.ticker, r.accession, ld.document, c.kind, str(c.start), str(c.end),
                              f"p{PARSER_VERSION}c{CHUNKER_VERSION}", ld.doc.text[c.start:c.end]))
    out: List[IndexChunk] = []
    seen = set()
    for i, c in enumerate(chunks):
        if ids[i] in seen:
            continue
        seen.add(ids[i])
        body = chunk_body(ld.doc, c)
        if not body.strip():
            continue
        prev, nxt = neighbours(chunks, i)
        sec = c.section
        payload = {
            "chunk_id": ids[i], "text": body, "header": ld.header(c), "kind": c.kind,
            "section": section_name(ld, sec), "section_label": sec.label, "section_key": sec.key,
            "item_number": sec.item, "subheading": c.subheading,
            "document": ld.document, "exhibit": ld.exhibit, "char_start": c.start, "char_end": c.end,
            "page": c.page, "page_label": c.page_label, "anchor": c.anchor, "url": ld.url(c.anchor),
            "prev_id": ids[prev] if prev is not None else None, "next_id": ids[nxt] if nxt is not None else None,
            "ticker": r.ticker, "cik": r.cik, "accession": r.accession, "filing_type": ld.form,
            "filed_date": r.filing_date, "fiscal_year": ld.fiscal_year, "company_name": r.company,
            "parser_version": PARSER_VERSION, "chunker_version": CHUNKER_VERSION,
            "content_hash": hashlib.sha256(body.encode()).hexdigest(),
        }
        out.append(IndexChunk(ids[i], body, payload["header"], payload))
    return out


@lru_cache(maxsize=1)
def qdrant():
    from qdrant_client import QdrantClient
    from app.config import settings
    kw = {"url": settings.QDRANT_URL, "timeout": 5}
    if settings.QDRANT_API_KEY:
        kw["api_key"] = settings.QDRANT_API_KEY
    return QdrantClient(**kw)


def quantize_enabled() -> bool:
    """int8 scalar quantization in RAM + original vectors and payloads on disk
    (~4x less RAM per vector; search rescores with the originals)."""
    return os.getenv("COPILOT_QDRANT_QUANTIZE", "1").lower() in ("1", "true", "yes")


def _quantization():
    from qdrant_client.models import ScalarQuantization, ScalarQuantizationConfig, ScalarType
    return ScalarQuantization(scalar=ScalarQuantizationConfig(type=ScalarType.INT8, quantile=0.99, always_ram=True))


def ensure_storage_layout(c, info) -> bool:
    """Bring an existing collection to the quantized, on-disk layout in place
    (no re-index; Qdrant rebuilds the quantized copy in the background).
    Returns True if an update was sent."""
    from qdrant_client.models import VectorParamsDiff
    if not quantize_enabled() or info.config.quantization_config is not None:
        return False
    c.update_collection(CHUNKS_COLLECTION, quantization_config=_quantization(),
                        vectors_config={DENSE: VectorParamsDiff(on_disk=True)})
    logger.info("%s: enabled int8 quantization + on-disk vectors", CHUNKS_COLLECTION)
    return True


def chunk_count() -> int:
    info = qdrant().get_collection(CHUNKS_COLLECTION)
    return int(info.points_count or 0)


def ensure_collections(dim: int) -> None:
    from qdrant_client.models import (Distance, HnswConfigDiff, Modifier, PayloadSchemaType,
                                      SparseVectorParams, VectorParams)
    c = qdrant()
    if c.collection_exists(CHUNKS_COLLECTION):
        info = c.get_collection(CHUNKS_COLLECTION)
        vecs = info.config.params.vectors
        size = vecs[DENSE].size if isinstance(vecs, dict) else getattr(vecs, "size", None)
        if size != dim:
            raise RuntimeError(f"{CHUNKS_COLLECTION} has dim={size} but pinned embedder dim={dim}; "
                               "set COPILOT_CHUNKS_COLLECTION to a new name and re-index")
        try:
            ensure_storage_layout(c, info)
        except Exception as e:  # noqa: BLE001  (layout is an optimisation; never block indexing)
            logger.warning("%s: storage layout update failed: %s", CHUNKS_COLLECTION, e)
        return
    q = quantize_enabled()
    c.create_collection(
        CHUNKS_COLLECTION,
        vectors_config={DENSE: VectorParams(size=dim, distance=Distance.COSINE, on_disk=q)},
        sparse_vectors_config={SPARSE: SparseVectorParams(modifier=Modifier.IDF)},
        hnsw_config=HnswConfigDiff(m=16, ef_construct=100),
        quantization_config=_quantization() if q else None,
        on_disk_payload=q,
    )
    for f, t in [("ticker", PayloadSchemaType.KEYWORD), ("filing_type", PayloadSchemaType.KEYWORD),
                 ("section", PayloadSchemaType.KEYWORD), ("accession", PayloadSchemaType.KEYWORD),
                 ("kind", PayloadSchemaType.KEYWORD), ("fiscal_year", PayloadSchemaType.INTEGER),
                 ("embed_model", PayloadSchemaType.KEYWORD)]:
        c.create_payload_index(CHUNKS_COLLECTION, field_name=f, field_schema=t)


def existing_ids(collection: str, ids: Sequence[str]) -> set:
    found: set = set()
    for i in range(0, len(ids), 256):
        recs = qdrant().retrieve(collection, ids=list(ids[i:i + 256]), with_payload=False, with_vectors=False)
        found.update(str(r.id) for r in recs)
    return found


def accession_indexed(ticker: str, accession: str) -> bool:
    from qdrant_client.models import FieldCondition, Filter, MatchValue
    r = qdrant().count(CHUNKS_COLLECTION, count_filter=Filter(must=[
        FieldCondition(key="ticker", match=MatchValue(value=ticker)),
        FieldCondition(key="accession", match=MatchValue(value=accession))]), exact=False)
    return r.count > 0


def index_document(ld, embed_fn, spec) -> int:
    """Chunk + embed + upsert one loaded filing document.  Returns the number
    of NEW chunks.

    ``embed_fn(texts) -> vectors`` must be the guarded embedder; any vector that
    is not exactly ``spec.dim`` long and non-zero aborts the batch."""
    from qdrant_client.models import PointStruct, SparseVector

    chunks = build_chunks(ld)
    if not chunks:
        return 0
    have = existing_ids(CHUNKS_COLLECTION, [c.id for c in chunks])
    todo = [c for c in chunks if c.id not in have]
    new = 0
    for i in range(0, len(todo), EMBED_BATCH):
        batch = todo[i:i + EMBED_BATCH]
        vecs = embed_fn([c.embed_text for c in batch])
        if len(vecs) != len(batch):
            raise RuntimeError("embedder returned wrong number of vectors")
        points = []
        for c, v in zip(batch, vecs):
            if len(v) != spec.dim or not any(v):
                raise RuntimeError(f"refusing to index {c.id}: vector dim={len(v)} zero={not any(v)}")
            idx, val = bm25.encode_document(c.embed_text)
            vector = {DENSE: v}
            if idx:
                vector[SPARSE] = SparseVector(indices=idx, values=val)
            points.append(PointStruct(id=c.id, vector=vector,
                                      payload={**c.payload, "embed_model": spec.key, "embed_dim": spec.dim}))
        qdrant().upsert(CHUNKS_COLLECTION, points=points)
        new += len(points)
    logger.info("indexed %s %s %s %s: %d new chunks", ld.ref.ticker, ld.form, ld.ref.accession, ld.document, new)
    return new
