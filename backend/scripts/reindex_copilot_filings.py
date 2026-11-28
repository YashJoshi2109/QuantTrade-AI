#!/usr/bin/env python
"""Rebuild the copilot's Qdrant SEC filing index (after a Qdrant cluster was
resumed, recreated or pointed somewhere new, or after a chunking change).

Runs the same code as the news-worker refresh (app.services.copilot.sec_refresh):
creates the collection when missing (default ``sec_chunks_v3``, override with
COPILOT_CHUNKS_COLLECTION or --collection), then indexes, per ticker, the latest
10-K, last 3 10-Qs and last 2 8-Ks (+ EX-99 press releases of earnings 8-Ks)
through filings_rag (EDGAR with the declared User-Agent, parse, sections,
unified chunker + table chunks, contextual headers).  Embeddings go through
the guarded embedder on the system budget (LLM_SYSTEM_DAILY_BUDGET_USD); a
budget stop ends the run and the next run continues where it stopped.

The worker remembers indexed accessions in Redis per collection
(``copilot:sec:seen:{collection}:{TICKER}``), so a NEW collection name starts
empty by itself.  A new (empty) cluster under the SAME collection name needs
``--reset-seen`` or nothing is re-indexed; a resumed cluster that kept its data
does not.

  # inside the news-worker or backend container on the app host
  python scripts/reindex_copilot_filings.py --check            # connectivity + counts only
  python scripts/reindex_copilot_filings.py                    # build sec_chunks_v3, default universe
  python scripts/reindex_copilot_filings.py --reset-seen       # full rebuild of the current collection
  python scripts/reindex_copilot_filings.py --tickers AAPL MSFT --reset-seen

Exit code 0 = done, 2 = Qdrant unreachable, 3 = stopped early (budget / embedder).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _inject_secrets() -> None:
    try:
        from app.config_aws import inject_aws_secrets
        inject_aws_secrets()
    except Exception as e:  # noqa: BLE001 — local runs use the environment as is
        print(f"(AWS secrets not injected: {type(e).__name__})")


async def _redis():
    url = os.environ.get("REDIS_URL")
    if not url:
        return None
    import redis.asyncio as aioredis
    r = aioredis.from_url(url, decode_responses=True, socket_connect_timeout=5)
    await r.ping()
    return r


async def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tickers", nargs="*", help="default: static universe + recently viewed + queued")
    ap.add_argument("--reset-seen", action="store_true", help="forget indexed accessions (needed for a new cluster)")
    ap.add_argument("--check", action="store_true", help="probe Qdrant and print counts, index nothing")
    ap.add_argument("--collection", help="Qdrant collection (default: COPILOT_CHUNKS_COLLECTION or sec_chunks_v3)")
    a = ap.parse_args(argv)
    if a.collection:
        os.environ["COPILOT_CHUNKS_COLLECTION"] = a.collection   # before sec_index is imported

    _inject_secrets()
    from app.services.copilot.sec_index import CHUNKS_COLLECTION
    print(f"collection: {CHUNKS_COLLECTION}")
    from app.services.copilot import vector_health
    st = vector_health.refresh(force=True)
    print(json.dumps({"qdrant": st["status"], "detail": st.get("detail")}))
    if st["status"] != vector_health.OK:
        # a missing collection on a reachable cluster is fine (ensure_collections creates it)
        try:
            from app.services.copilot.sec_index import qdrant
            qdrant().get_collections()
        except Exception as e:  # noqa: BLE001
            print(f"Qdrant unreachable ({type(e).__name__}); check QDRANT_URL / QDRANT_API_KEY and that the "
                  "cluster is running at cloud.qdrant.io")
            return 2
    if a.check:
        return 0

    from app.services.copilot import sec_refresh
    redis = None
    try:
        redis = await _redis()
    except Exception as e:  # noqa: BLE001
        print(f"Redis unavailable ({type(e).__name__}); running without the seen-set (re-checks Qdrant per accession)")
    tickers = [t.upper() for t in a.tickers] if a.tickers else None
    if a.reset_seen and redis is not None:
        keys = [sec_refresh._seen_key(t) for t in (tickers or [])] if tickers else \
            [k async for k in redis.scan_iter(match=sec_refresh._seen_key("*"))]
        if keys:
            await redis.delete(*keys)
        print(f"reset {len(keys)} seen-set key(s)")
    status = await sec_refresh.run_once(redis, tickers=tickers)
    print(json.dumps({k: v for k, v in status.items() if k not in ("started_at", "finished_at")}, default=str))
    if redis is not None:
        await redis.close()
    vector_health.refresh(force=True)
    return 3 if status.get("stopped") else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
