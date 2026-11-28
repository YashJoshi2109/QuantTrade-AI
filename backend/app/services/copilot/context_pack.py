"""Build a TickerContextPack: all sources in parallel, each with its own timeout,
the question-independent part cached in Redis for COPILOT_PACK_TTL_S (60s)."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Awaitable, Callable, Optional

from app.services.copilot.models import Identity, TickerContextPack
from app.services.copilot.resolver import ResolvedTicker

logger = logging.getLogger(__name__)

PACK_TTL_S = int(os.getenv("COPILOT_PACK_TTL_S", "60"))
SOURCE_TIMEOUT_S = float(os.getenv("COPILOT_SOURCE_TIMEOUT_S", "2.5"))
FILING_TIMEOUT_S = float(os.getenv("COPILOT_FILING_TIMEOUT_S", "3.5"))
# Live BM25 fallback (Qdrant down / unconfigured) may download + parse a 10-K on
# a cold cache; the parse keeps running in its thread and is cached for the next
# request even when this wait times out.
FILING_FALLBACK_TIMEOUT_S = float(os.getenv("COPILOT_FILING_FALLBACK_TIMEOUT_S", "6"))
SYNC_BUDGET_S = float(os.getenv("COPILOT_SYNC_BUDGET_S", "8"))
_CACHE_VERSION = "v2"

_mem_cache: dict[str, tuple[float, dict]] = {}


async def _cache_get(key: str) -> Optional[dict]:
    try:
        from app.services.redis_cache_service import cache_service
        hit = await cache_service.get(key)
        if hit:
            return hit
    except Exception:
        pass
    ent = _mem_cache.get(key)
    return ent[1] if ent and ent[0] > time.monotonic() else None


async def _cache_set(key: str, value: dict, ttl: int) -> None:
    _mem_cache[key] = (time.monotonic() + ttl, value)
    if len(_mem_cache) > 256:
        for k in sorted(_mem_cache, key=lambda k: _mem_cache[k][0])[:64]:
            _mem_cache.pop(k, None)
    try:
        from app.services.redis_cache_service import cache_service
        await cache_service.set(key, value, ttl=ttl)
    except Exception:
        pass


async def _timed(name: str, coro: Awaitable[Any], timeout: float, pack: TickerContextPack) -> Any:
    t0 = time.perf_counter()
    try:
        return await asyncio.wait_for(coro, timeout)
    except asyncio.TimeoutError:
        pack.errors[name] = f"timed out after {timeout:.1f}s"
    except Exception as e:  # one broken source must not sink the pack
        logger.warning("pack source %s failed for %s: %s", name, pack.ticker, e)
        pack.errors[name] = f"unavailable ({type(e).__name__})"
    finally:
        pack.timings_ms[name] = int((time.perf_counter() - t0) * 1000)
    return None


def filing_timeout() -> float:
    """Short wait while the vector index is healthy, longer when the request
    will take the live BM25 path (decided from the cached state, no probe)."""
    from app.services.copilot import vector_health
    return FILING_TIMEOUT_S if vector_health.cached_available() else max(FILING_TIMEOUT_S, FILING_FALLBACK_TIMEOUT_S)


def _cache_key(ticker: str) -> str:
    return f"copilot:pack:{_CACHE_VERSION}:{ticker}"


async def build_pack(rt: ResolvedTicker, sources, *, filings_query: Optional[str] = None,
                     use_cache: bool = True) -> TickerContextPack:
    """``filings_query``: when set (question needs filing text), the ticker-scoped
    filing search runs concurrently with the other sources."""
    ticker = rt.symbol
    pack: Optional[TickerContextPack] = None
    holder = TickerContextPack(ticker=ticker)          # collects filing errors/timings
    filings_task = None
    if filings_query and rt.asset_type == "equity":
        filings_task = asyncio.create_task(_timed(
            "filings", sources.filings(ticker, filings_query, limit=4), filing_timeout(), holder))
    if use_cache:
        hit = await _cache_get(_cache_key(ticker))
        if hit:
            try:
                pack = TickerContextPack.model_validate(hit)
                pack.cached = True
                pack.timings_ms = {"cache": 0}
            except Exception:
                pack = None

    if pack is None:
        pack = TickerContextPack(ticker=ticker, name=rt.name, asset_type=rt.asset_type,
                                 identity=rt.identity or Identity())
        is_company = rt.asset_type == "equity"
        jobs: dict[str, Callable[[], Awaitable[Any]]] = {
            "quote": lambda: sources.quote(ticker),
            "fundamentals": lambda: sources.fundamentals(ticker),
            "forecast": lambda: sources.forecast(ticker),
            "technicals": lambda: sources.technicals(ticker),
            "news": lambda: sources.news(ticker),
        }
        if is_company:
            jobs["statements"] = lambda: sources.statements(ticker)
        results = await asyncio.gather(*[_timed(n, f(), SOURCE_TIMEOUT_S, pack) for n, f in jobs.items()])
        r = dict(zip(jobs, results))
        sync_pending = False
        if is_company:
            # Nobody opened this ticker's research page yet: run the same
            # bounded fundamentals / SEC sync it would, then re-read once.
            missing = [k for k in ("fundamentals", "statements") if not r.get(k)]
            sync = getattr(sources, "sync", None)
            if missing and sync is not None:
                budget = SYNC_BUDGET_S
                statuses = await asyncio.gather(*[
                    _timed(f"sync_{k}", sync(k, ticker, budget), budget + 1.0, pack) for k in missing])
                retried = await asyncio.gather(*[_timed(k, jobs[k](), SOURCE_TIMEOUT_S, pack) for k in missing])
                for k, st, val in zip(missing, statuses, retried):
                    r[k] = val
                    if not val:
                        running = st in (None, "pending")
                        sync_pending = sync_pending or running
                        pack.errors[k] = ("not in data yet (data sync still running; ask again shortly)"
                                          if running else "not in data")
                    else:
                        pack.errors.pop(k, None)
                        pack.errors.pop(f"sync_{k}", None)
                    logger.info("copilot sync %s %s -> %s (%s)", k, ticker, st, "found" if val else "still missing")
        pack.quote = r.get("quote")
        pack.fundamentals = r.get("fundamentals")
        pack.forecast = r.get("forecast")
        pack.technicals = r.get("technicals")
        pack.news = r.get("news") or []
        pack.statements = r.get("statements") or []
        for name in ("quote", "fundamentals", "forecast", "technicals"):
            if r.get(name) is None and name not in pack.errors:
                pack.errors[name] = "not in data"
        if not is_company:
            pack.errors["statements"] = f"not applicable ({rt.asset_type}: no SEC company financials)"
        if pack.fundamentals and not pack.name:
            pack.name = pack.fundamentals.company_name
        if use_cache:
            # a pack missing data whose sync is still running is cached briefly
            await _cache_set(_cache_key(ticker), pack.model_dump(exclude={"filings", "cached"}),
                             min(PACK_TTL_S, 10) if sync_pending else PACK_TTL_S)
    else:
        pack.identity = rt.identity or pack.identity

    # A reassigned ticker's live quote belongs to a different company now.
    if pack.identity.status in ("changed", "mismatch") and pack.quote is not None:
        pack.quote = None
        pack.errors["quote"] = "withheld: ticker identity changed (" + (pack.identity.note or "") + ")"

    if filings_task is not None:
        pack.filings = (await filings_task) or []
        pack.errors.update(holder.errors)
        pack.timings_ms.update(holder.timings_ms)
        if not pack.filings and "filings" not in pack.errors:
            pack.errors["filings"] = "no indexed filing passages matched"
    return pack
