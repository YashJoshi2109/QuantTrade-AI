"""Incremental SEC filing refresh for the copilot index — runs in the news-worker.

Replaces the 6-hourly ``ingest_rag_data`` APScheduler job in the API process
(which always failed: the pgvector store raised NotImplementedError, and it
loaded torch into the 768M API container).

Every COPILOT_SEC_REFRESH_HOURS (default 6):
  * tickers = admin-queued (Redis set ``copilot:sec:queue``) + viewed in the
    last 14 days (Research page views / copilot questions, Redis zset
    ``copilot:viewed``) + the 35 mega caps (UNIVERSE) + the site universe
    (stock_briefs.universe_symbols(), ~730 US names), in that priority order
  * for each ticker, list EDGAR submissions and index only accessions not seen
    before (Redis set ``copilot:sec:seen:{collection}:{ticker}``, verified
    against Qdrant), through the filings_rag pipeline (declared User-Agent,
    <10 req/s, disk cache) and sec_index v3 chunking (earnings 8-Ks also
    index their EX-99 press releases)
  * depth per form (FORM_DEPTH, same on every run): the newest 3 annual
    reports (10-K, or 20-F / 40-F for foreign filers), 3 10-Qs, 2 current
    reports (8-K / 6-K), 1 10-K/A; only unseen accessions among those are
    indexed, so a ticker's history fills in over consecutive runs
  * capacity guard: a run stops once the collection holds
    COPILOT_SEC_MAX_CHUNKS points (default 400k, sized for a small Qdrant
    cluster with int8 quantization; raise it on a bigger cluster)
  * embeddings use the pinned guarded embedder, billed to the system budget
    (ai_guard.system_context("sec_refresh")); a budget stop ends the run.
A Redis lock keeps it to one worker.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Dict, List, Optional

logger = logging.getLogger("copilot.sec_refresh")

UNIVERSE = [
    "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA", "JPM", "JNJ", "UNH", "XOM", "V", "LLY",
    "AVGO", "PG", "HD", "MA", "CVX", "ABBV", "MRK", "COST", "PEP", "KO", "ADBE", "CRM", "TMO", "ACN",
    "MCD", "CSCO", "BAC", "WMT", "NKE", "ABT", "LIN", "DHR",
]
#: newest N filings per form kept in the index (amendments count separately)
FORM_DEPTH = {"10-K": 3, "20-F": 3, "40-F": 3, "10-Q": 3, "8-K": 2, "6-K": 2, "10-K/A": 1}
#: base forms listed from EDGAR (amendments come with include_amendments)
LISTED_FORMS = [f for f in FORM_DEPTH if not f.endswith("/A")]
#: kept for callers/tests that read the old name
FIRST_RUN_QUOTA = FORM_DEPTH
PER_FORM_LOOKBACK = int(os.getenv("COPILOT_SEC_LOOKBACK_PER_FORM", str(max(FORM_DEPTH.values()) + 1)))
INTERVAL_H = float(os.getenv("COPILOT_SEC_REFRESH_HOURS", "6"))
MAX_TICKERS_PER_RUN = int(os.getenv("COPILOT_SEC_MAX_TICKERS", "800"))
MAX_CHUNKS = int(os.getenv("COPILOT_SEC_MAX_CHUNKS", "400000"))
LOCK_KEY = "copilot:sec:lock"
STATUS_KEY = "copilot:sec:status"


def _seen_key(t: str) -> str:
    # per collection: a new index version (sec_chunks_v3 ...) starts with an empty seen-set
    from app.services.copilot.sec_index import CHUNKS_COLLECTION
    return f"copilot:sec:seen:{CHUNKS_COLLECTION}:{t}"


def _acc(f) -> str:
    return getattr(f, "accession_num", None) or f.accession


def _form(f) -> str:
    return getattr(f, "filing_type", None) or f.form


def _date(f) -> str:
    return getattr(f, "filed_date", None) or f.filing_date


def select_new(filings: list, seen: set, first_run: bool = False) -> list:
    """Unseen accessions among the newest FORM_DEPTH[form] filings of each form,
    newest first. ``first_run`` is accepted for compatibility; the depth is
    the same on every run, so older filings are not pulled in later."""
    out, per_form = [], {}
    for f in sorted(filings, key=_date, reverse=True):
        form = _form(f)
        if form not in FORM_DEPTH:
            continue
        per_form[form] = per_form.get(form, 0) + 1
        if per_form[form] > FORM_DEPTH[form] or _acc(f) in seen:
            continue
        out.append(f)
    return out


def universe() -> List[str]:
    """Mega caps first, then the site universe (deduplicated, upper case)."""
    try:
        from app.services.stock_briefs import universe_symbols
        site = universe_symbols()
    except Exception as e:  # noqa: BLE001
        logger.warning("site universe unavailable (%s); using the mega-cap list", e)
        site = []
    return list(dict.fromkeys([*UNIVERSE, *(s.upper() for s in site)]))


def _documents(svc, ref) -> list:
    """The filings_rag documents to index for one filing: the primary document,
    plus the EX-99 press-release exhibits of an earnings 8-K (Item 2.02)."""
    docs = [svc.load(ref)]
    if ref.form == "8-K" and "2.02" in (ref.items or "").split(","):
        docs += svc.load_with_exhibits(ref)
    return docs


async def refresh_ticker(ticker: str, redis, embed_fn, spec, svc=None) -> int:
    """Index the unseen filings of one ticker through the filings_rag pipeline
    (EDGAR download with the declared User-Agent -> parse -> sections ->
    chunks -> sec_index v3)."""
    from app.services.copilot import sec_index
    from app.services.copilot.filings_rag.store import get_service
    svc = svc or get_service()
    filings = await asyncio.to_thread(svc.filings, ticker, LISTED_FORMS, PER_FORM_LOOKBACK,
                                      include_amendments=True)
    seen = set(await redis.smembers(_seen_key(ticker))) if redis is not None else set()
    todo = select_new(filings, seen, first_run=not seen)
    new_chunks = 0
    for f in todo:
        try:
            if await asyncio.to_thread(sec_index.accession_indexed, ticker, f.accession):
                if redis is not None:
                    await redis.sadd(_seen_key(ticker), f.accession)
                continue
        except Exception:
            pass
        try:
            docs = await asyncio.to_thread(_documents, svc, f)
        except LookupError as e:                       # no extractable text / PDF / EDGAR 404
            logger.info("sec refresh skipped %s %s: %s", ticker, f.accession, e)
            docs = []
        for ld in docs:
            new_chunks += await asyncio.to_thread(sec_index.index_document, ld, embed_fn, spec)
        del docs
        release_memory(svc)                # one parsed 10-K can hold >100 MB
        if redis is not None:
            await redis.sadd(_seen_key(ticker), f.accession)
    return new_chunks


def release_memory(svc=None) -> None:
    """Free parsed filings and hand freed heap back to the OS. The news-worker
    shares a 512 MB container with the ONNX news models, so a parsed filing
    must not outlive its indexing (prod OOM kills at ~510 MB RSS)."""
    import gc
    if svc is not None and hasattr(svc, "drop_cache"):
        svc.drop_cache()
    gc.collect()
    try:
        import ctypes
        import sys
        if sys.platform.startswith("linux"):
            ctypes.CDLL("libc.so.6").malloc_trim(0)   # glibc keeps freed arenas otherwise
    except Exception:  # noqa: BLE001
        pass


async def run_once(redis, tickers: Optional[List[str]] = None) -> Dict[str, object]:
    from app.services import ai_guard
    from app.services.agentic.bedrock_client import EmbeddingUnavailable, embed_texts, embedding_spec
    from app.services.copilot import sec_index
    from app.services.copilot.viewed import QUEUE_KEY, recent_views

    spec = embedding_spec()
    await asyncio.to_thread(sec_index.ensure_collections, spec.dim)
    if tickers is None:
        queued = list(await redis.smembers(QUEUE_KEY)) if redis is not None else []
        viewed = await recent_views(redis)
        tickers = list(dict.fromkeys([*queued, *viewed, *universe()]))[:MAX_TICKERS_PER_RUN]
    status: Dict[str, object] = {"started_at": time.time(), "tickers": len(tickers), "processed": 0,
                                 "new_chunks": 0, "failed": [], "is_running": True}
    with ai_guard.system_context("sec_refresh"):
        for t in tickers:
            try:
                if await asyncio.to_thread(sec_index.chunk_count) >= MAX_CHUNKS:
                    logger.warning("sec refresh stopped: index holds >= %d chunks (COPILOT_SEC_MAX_CHUNKS)", MAX_CHUNKS)
                    status["stopped"] = "capacity"
                    break
            except Exception as e:  # noqa: BLE001  (count failure must not stop indexing)
                logger.debug("chunk count unavailable: %s", e)
            try:
                status["new_chunks"] += await refresh_ticker(t, redis, embed_texts, spec)
                status["processed"] += 1
                if redis is not None:
                    await redis.srem(QUEUE_KEY, t)
            except ai_guard.AIQuotaError as e:
                logger.warning("sec refresh stopped: AI budget (%s)", e.detail)
                status["stopped"] = "budget"
                break
            except EmbeddingUnavailable as e:
                logger.error("sec refresh stopped: %s", e)
                status["stopped"] = "embedder_unavailable"
                break
            except Exception as e:
                logger.warning("sec refresh failed for %s: %s", t, e)
                status["failed"].append(t)
            if redis is not None:
                await redis.set(STATUS_KEY, json.dumps(status), ex=7 * 86400)
    status.update(is_running=False, finished_at=time.time())
    if redis is not None:
        await redis.set(STATUS_KEY, json.dumps(status), ex=7 * 86400)
    logger.info("sec refresh done: %s", {k: v for k, v in status.items() if k != "failed"})
    return status


async def refresh_loop(redis, initial_delay: float = 300.0) -> None:
    """Worker loop; one instance holds the Redis lock per run."""
    await asyncio.sleep(initial_delay)
    while True:
        try:
            got = True
            if redis is not None:
                got = await redis.set(LOCK_KEY, str(os.getpid()), nx=True, ex=int(INTERVAL_H * 3600))
            if got:
                await run_once(redis)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("sec refresh loop error")
        await asyncio.sleep(INTERVAL_H * 3600)
