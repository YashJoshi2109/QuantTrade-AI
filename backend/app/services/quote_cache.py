"""
Quote Cache Service - PostgreSQL-backed caching for real-time quotes

Implementation Notes:
- Fetches quotes from multiple providers with fallback chain:
  1. Yahoo Finance Direct API (primary - free, unlimited, real-time)
  2. yfinance library (fallback - uses Yahoo's data)
  3. Finnhub API (tertiary - requires API key)
  4. TradingView API (final fallback - ensures data availability, handles null values)
- Caches results in PostgreSQL (quote_snapshots table)
- TTL-based expiration: 60s market hours, 300s after hours, 600s weekends
- PARALLEL fetching for bulk operations (critical for performance)
- TradingView fallback automatically handles null/zero values from other sources

TTL Strategy:
- Market hours (9:30 AM - 4:00 PM ET weekdays): 60 seconds
- Pre/after hours (4:00 AM - 9:30 AM, 4:00 PM - 8:00 PM ET): 300 seconds
- Closed (8:00 PM - 4:00 AM ET, weekends): 600 seconds

Usage:
    from app.services.quote_cache import QuoteCacheService
    
    service = QuoteCacheService(db)
    quote = await service.get_quote("AAPL")  # Returns cached or fresh
    quotes = await service.get_quotes(["AAPL", "MSFT", "GOOGL"])  # Parallel batch
"""
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any
from sqlalchemy.orm import Session
from sqlalchemy import text
import asyncio
import threading
import pytz
import httpx
import concurrent.futures

from app.models.quote_snapshot import QuoteSnapshot
from app.config import settings
from app.services.yf_guard import run_yf
from app.services.canonical_quote import QUOTE_VERSION, canonicalize
from app.services import quote_freshness as qf


# Outcome of recent live fetches (all symbols, this process) for the status page.
_PIPELINE_RECENT: "collections.deque" = None  # type: ignore[assignment]
_PIPELINE_LOCK = threading.Lock()


def _pipeline_record(ok: bool, source: Optional[str], latency_ms: float) -> None:
    global _PIPELINE_RECENT
    import collections
    import time as _t
    with _PIPELINE_LOCK:
        if _PIPELINE_RECENT is None:
            _PIPELINE_RECENT = collections.deque(maxlen=200)
        _PIPELINE_RECENT.append((_t.time(), ok, source, latency_ms))


def pipeline_stats(window: int = 50) -> Dict[str, Any]:
    """Recent live-fetch outcomes: success count, providers that answered, p50."""
    with _PIPELINE_LOCK:
        rows = list(_PIPELINE_RECENT or [])
    recent = rows[-window:]
    sources: Dict[str, int] = {}
    for _, ok, src, _ms in rows:
        if ok and src:
            sources[src] = sources.get(src, 0) + 1
    lat = sorted(r[3] for r in recent if r[1])
    oks = [r[0] for r in rows if r[1]]
    return {
        "recent_n": len(recent),
        "recent_ok": sum(1 for r in recent if r[1]),
        "sources": dict(sorted(sources.items(), key=lambda kv: -kv[1])),
        "p50_ms": round(lat[len(lat) // 2], 1) if lat else None,
        "last_ok_at": oks[-1] if oks else None,
    }


def _canonical_or_none(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Cached payload in the canonical contract, or None when it cannot be."""
    if data.get('quote_version') == QUOTE_VERSION:
        return data
    if data.get('quote_version') is not None:
        # A row from an older contract version is a miss. Re-canonicalising
        # it looked like a regular quote (it already was one), kept the old
        # fields and re-stamped it current: after the v3 bump NVDA kept its
        # overnight volume (1.9M vs 366.6M) from v2 rows.
        return None
    c = canonicalize(data)
    if not c or c.get('unavailable') or c.get('needs_regular') or not c.get('price'):
        return None
    return c


def _newer_regular(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """Is quote ``a`` newer than ``b``: by regular session first, then by print time?"""
    from datetime import datetime as _dt
    floor = _dt.min.replace(tzinfo=timezone.utc)
    ka = (qf.print_session_date(a) or floor.date(), qf.print_time(a) or floor)
    kb = (qf.print_session_date(b) or floor.date(), qf.print_time(b) or floor)
    return ka > kb


class QuoteCacheService:
    """
    Service for fetching and caching real-time quotes.
    Uses PostgreSQL as the cache store with PARALLEL fetching.
    
    Data Provider Priority:
    1. Yahoo Finance Direct API (primary - free, unlimited, real-time)
    2. yfinance library (fallback - uses Yahoo's data)
    3. Finnhub API (tertiary - requires API key)
    """
    
    # TTL settings (in seconds)
    TTL_MARKET_OPEN = 60      # 1 minute during market hours
    TTL_EXTENDED_HOURS = 300  # 5 minutes pre/after market
    TTL_MARKET_CLOSED = 600   # 10 minutes when market closed
    
    # Parallel fetch settings
    MAX_CONCURRENT_FETCHES = 20  # Max parallel API calls
    BATCH_SIZE = 50  # Process in batches
    
    def __init__(self, db: Session):
        self.db = db
        self.et_tz = pytz.timezone('America/New_York')
        # Serialises this instance's session use across worker threads.
        self._db_lock = threading.Lock()

    async def _db(self, fn, *args):
        """Run a blocking session operation in a worker thread.

        get_quote/get_quotes are awaited from async handlers; running the query
        inline froze the event loop for every request whenever the DB pool was
        exhausted (pool_timeout) or RDS was slow.
        """
        def call():
            with self._db_lock:
                return fn(*args)
        return await asyncio.to_thread(call)

    def _release_connection(self) -> None:
        """End the read-only transaction so the pooled connection is returned
        while we wait on quote providers (seconds to tens of seconds)."""
        try:
            if not (self.db.new or self.db.dirty or self.db.deleted):
                self.db.commit()
        except Exception:
            self.db.rollback()
    
    def _get_current_ttl(self, at: Optional[datetime] = None) -> int:
        """TTL for the current session (exchange holidays count as closed)."""
        from app.services import market_calendar as mc
        session = mc.session_at(at)
        if session == mc.REGULAR:
            return self.TTL_MARKET_OPEN
        if session in (mc.PRE_MARKET, mc.AFTER_HOURS):
            return self.TTL_EXTENDED_HOURS
        return self.TTL_MARKET_CLOSED

    def _effective_ttl(self, stored_ttl: Optional[int]) -> int:
        """A snapshot written while the market was closed carries a 600s TTL;
        once the session opens it must not be served for longer than the
        session's own TTL (that is how an overnight quote outlived the open)."""
        return min(int(stored_ttl or 0), self._get_current_ttl())

    def _is_cache_fresh(self, snapshot: QuoteSnapshot) -> bool:
        """Check if cached snapshot is still fresh"""
        if not snapshot or not snapshot.fetched_at:
            return False

        now = datetime.now(timezone.utc)
        fetched_at = snapshot.fetched_at
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=timezone.utc)

        age_seconds = (now - fetched_at).total_seconds()
        return age_seconds < self._effective_ttl(snapshot.ttl_seconds)
    
    async def _fetch_from_yfinance(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Fetch quote from yfinance - runs in thread pool to avoid blocking"""
        try:
            # Run yfinance in thread pool since it's sync
            loop = asyncio.get_event_loop()
            return await run_yf(self._fetch_yfinance_sync, symbol)
        except Exception as e:
            print(f"yfinance error for {symbol}: {e}")
            return None
    
    def _fetch_yfinance_sync(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Synchronous yfinance fetch using history() method - more reliable"""
        try:
            import yfinance as yf
            ticker = yf.Ticker(symbol)
            
            # Method 1: Try getting 2 days of history (more reliable than fast_info)
            hist = ticker.history(period="2d")
            if hist.empty or len(hist) == 0:
                return None
            
            # Get latest row
            latest = hist.iloc[-1]
            price = float(latest['Close'])
            
            # Get previous close (either from yesterday's data or first row)
            if len(hist) > 1:
                previous_close = float(hist.iloc[-2]['Close'])
            else:
                previous_close = float(latest.get('Open', price))
            
            change = price - previous_close
            change_percent = (change / previous_close * 100) if previous_close else 0
            
            return {
                "symbol": symbol.upper(),
                "price": round(price, 2),
                "change": round(change, 2),
                "change_percent": round(change_percent, 4),
                "volume": int(latest.get('Volume', 0) or 0),
                "high": round(float(latest.get('High', 0) or 0), 2),
                "low": round(float(latest.get('Low', 0) or 0), 2),
                "open": round(float(latest.get('Open', 0) or 0), 2),
                "previous_close": round(previous_close, 2) if previous_close else 0,
                "market_cap": None,  # Not available in history
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "market_time": hist.index[-1].to_pydatetime().isoformat(),
                "data_source": "yfinance"
            }
        except Exception as e:
            print(f"yfinance sync error for {symbol}: {e}")
            return None
    
    @staticmethod
    def _yahoo_prev_close_by_calendar(chart: Dict[str, Any], meta: Dict[str, Any]) -> Optional[float]:
        """Close of previous_trading_day(session of regularMarketTime) from the
        chart's daily bars, or None when that bar is not in the response."""
        try:
            from app.services import market_calendar as mc
            rmt = meta.get("regularMarketTime")
            stamps = chart.get("timestamp") or []
            closes = (chart.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
            if not rmt or not stamps:
                return None
            session_date = datetime.fromtimestamp(rmt, tz=timezone.utc).astimezone(mc.ET).date()
            if not mc.is_trading_day(session_date):
                session_date = mc.previous_trading_day(session_date)
            want = mc.previous_trading_day(session_date)
            for ts, c in zip(stamps, closes):
                if c is not None and datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(mc.ET).date() == want:
                    return float(c)
        except Exception:
            return None
        return None

    async def _fetch_from_yahoo_direct(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Fetch quote directly from Yahoo Finance API (no library dependency)"""
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
            params = {
                "interval": "1d",
                "range": "5d"
            }
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "application/json",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://finance.yahoo.com/",
            }
            
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(url, params=params, headers=headers)
                data = response.json()
            
            result = data.get("chart", {}).get("result", [])
            if not result:
                return None
            
            chart = result[0]
            meta = chart.get("meta", {})
            
            price = meta.get("regularMarketPrice") or meta.get("previousClose")
            previous_close = meta.get("chartPreviousClose") or meta.get("previousClose") or 0

            if not price:
                return None

            # Get open/high/low from indicators (more reliable than meta fields)
            indicators = chart.get("indicators", {}).get("quote", [{}])
            if indicators and len(indicators) > 0:
                quote_data = indicators[0]
                open_prices = quote_data.get("open", [])
                high_prices = quote_data.get("high", [])
                low_prices = quote_data.get("low", [])
                close_prices = quote_data.get("close", [])

                # Use last non-None value for OHLV (weekend/after-hours arrays may have trailing None)
                open_price = next((v for v in reversed(open_prices) if v is not None), 0) if open_prices else 0
                high_price = next((v for v in reversed(high_prices) if v is not None), meta.get("regularMarketDayHigh", 0)) if high_prices else meta.get("regularMarketDayHigh", 0) or 0
                low_price = next((v for v in reversed(low_prices) if v is not None), meta.get("regularMarketDayLow", 0)) if low_prices else meta.get("regularMarketDayLow", 0) or 0

                # Use actual prior bar close for change computation — meta.previousClose equals
                # regularMarketPrice on weekends (Yahoo returns same-day close as "previous"),
                # so the chart history gives the real prior session close.
                valid_closes = [c for c in close_prices if c is not None]
                if len(valid_closes) >= 2:
                    previous_close = valid_closes[-2]
                # Better: the close of the trading day before the session the
                # price is from (NYSE calendar), matched by bar date, so a
                # partial/missing bar for today cannot shift the baseline.
                keyed = self._yahoo_prev_close_by_calendar(chart, meta)
                if keyed:
                    previous_close = keyed
            else:
                open_price = 0
                high_price = meta.get("regularMarketDayHigh", 0) or 0
                low_price = meta.get("regularMarketDayLow", 0) or 0

            change = price - previous_close if previous_close else 0
            change_percent = (change / previous_close * 100) if previous_close else 0
            
            return {
                "symbol": symbol.upper(),
                "price": round(price, 2),
                "change": round(change, 2),
                "change_percent": round(change_percent, 4),
                "volume": meta.get("regularMarketVolume", 0) or 0,
                "high": round(float(high_price or 0), 2),
                "low": round(float(low_price or 0), 2),
                "open": round(float(open_price or 0), 2),
                "previous_close": round(previous_close, 2) if previous_close else 0,
                "market_cap": meta.get("marketCap"),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                # Last trade time — lets callers drop delisted tickers whose
                # frozen price would otherwise read as a 0% day.
                "market_time": (
                    datetime.fromtimestamp(meta["regularMarketTime"], tz=timezone.utc).isoformat()
                    if meta.get("regularMarketTime") else None
                ),
                "data_source": "yahoo_direct"
            }
        except Exception as e:
            print(f"Yahoo direct error for {symbol}: {e}")
            return None
    
    async def _fetch_from_finnhub(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Fetch quote from Finnhub API"""
        if not settings.FINNHUB_API_KEY:
            return None
        
        try:
            url = "https://finnhub.io/api/v1/quote"
            params = {
                "symbol": symbol.upper(),
                "token": settings.FINNHUB_API_KEY
            }
            
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(url, params=params)
                data = response.json()
            
            # Finnhub returns: c=current, d=change, dp=change%, h=high, l=low, o=open, pc=previous close
            if data.get('c'):
                return {
                    "symbol": symbol.upper(),
                    "price": round(data['c'], 2),
                    "change": round(data.get('d', 0), 2),
                    "change_percent": round(data.get('dp', 0), 4),
                    "volume": 0,  # Finnhub quote doesn't include volume
                    "high": round(data.get('h', 0), 2),
                    "low": round(data.get('l', 0), 2),
                    "open": round(data.get('o', 0), 2),
                    "previous_close": round(data.get('pc', 0), 2),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "market_time": (
                        datetime.fromtimestamp(data['t'], tz=timezone.utc).isoformat()
                        if data.get('t') else None
                    ),
                    "data_source": "finnhub"
                }
        except Exception as e:
            print(f"Finnhub error for {symbol}: {e}")
        
        return None
    
    async def _fetch_from_fmp(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Fetch quote from Financial Modeling Prep (250 calls/day free).

        Last resort: goes through app.services.fmp_guard (cache, daily budget,
        quota breaker), so a quota-exhausted FMP costs nothing."""
        if not settings.FMP_API_KEY:
            return None
        try:
            from app.services import fmp_guard
            data = await fmp_guard.get_json_async("quote", {"symbol": symbol.upper()}, ttl=fmp_guard.TTL_QUOTE)
            if not isinstance(data, list) or not data:
                return None
            q = data[0]
            price = float(q.get('price') or 0)
            if price <= 0:
                return None
            return {
                "symbol": symbol.upper(),
                "price": round(price, 2),
                "change": round(float(q.get('change') or 0), 2),
                "change_percent": round(float(q.get('changePercentage', q.get('changesPercentage')) or 0), 4),
                "volume": int(q.get('volume') or 0),
                "high": round(float(q.get('dayHigh') or 0), 2),
                "low": round(float(q.get('dayLow') or 0), 2),
                "open": round(float(q.get('open') or 0), 2),
                "previous_close": round(float(q.get('previousClose') or 0), 2),
                "market_cap": q.get('marketCap'),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "data_source": "fmp",
            }
        except Exception as e:
            print(f"FMP error for {symbol}: {e}")
            return None

    async def _fetch_from_twelve_data(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Fetch quote from Twelve Data API (800 credits/day free)"""
        twelve_key = settings.TWELVEDATA_API_KEY
        if not twelve_key:
            return None
        try:
            url = f"https://api.twelvedata.com/quote?symbol={symbol}&apikey={twelve_key}"
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(url)
                q = response.json()
            if q.get('status') == 'error' or not q.get('close'):
                return None
            price = float(q.get('close') or 0)
            prev = float(q.get('previous_close') or price)
            if price <= 0:
                return None
            change = price - prev
            change_pct = (change / prev * 100) if prev else 0
            return {
                "symbol": symbol.upper(),
                "price": round(price, 2),
                "change": round(change, 2),
                "change_percent": round(change_pct, 4),
                "volume": int(q.get('volume') or 0),
                "high": round(float(q.get('high') or 0), 2),
                "low": round(float(q.get('low') or 0), 2),
                "open": round(float(q.get('open') or 0), 2),
                "previous_close": round(prev, 2),
                "market_cap": None,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "data_source": "twelve_data",
            }
        except Exception as e:
            print(f"Twelve Data error for {symbol}: {e}")
            return None

    async def _fetch_from_public(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Fetch quote from Public.com (real-time, US stocks/ETFs/crypto)."""
        try:
            from app.services.public_client import public_client
            return await public_client.get_quote(symbol)
        except Exception as e:
            print(f"Public.com error for {symbol}: {e}")
            return None

    async def _fetch_from_alpaca(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Fetch quote from Alpaca Markets (free, US stocks)."""
        try:
            loop = asyncio.get_event_loop()
            def _fetch():
                from app.services.alpaca_client import alpaca_client
                return alpaca_client.get_quote(symbol)
            return await loop.run_in_executor(None, _fetch)
        except Exception as e:
            print(f"Alpaca error for {symbol}: {e}")
            return None

    async def _fetch_from_robinhood(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Fetch quote from Robinhood (US stocks only, requires credentials)."""
        try:
            loop = asyncio.get_event_loop()
            def _fetch():
                from app.services.robinhood_client import robinhood_client
                return robinhood_client.get_quote(symbol)
            return await loop.run_in_executor(None, _fetch)
        except Exception as e:
            print(f"Robinhood error for {symbol}: {e}")
            return None

    async def _fetch_quote(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Live fetch through the provider chain, recording the outcome for
        /api/v1/system/status (which provider answered, success rate, latency)."""
        import time as _t
        t0 = _t.perf_counter()
        quote = None
        try:
            quote = await self._fetch_quote_chain(symbol)
            return quote
        finally:
            ok = bool(quote and quote.get('price'))
            _pipeline_record(ok, (quote or {}).get('data_source') if ok else None, (_t.perf_counter() - t0) * 1000)

    async def _fetch_quote_chain(self, symbol: str) -> Optional[Dict[str, Any]]:
        """
        Fetch quote from providers with multiple fallbacks

        Priority Order:
        1. Public.com (primary - real-time, 10 req/s, US stocks/ETFs/crypto)
        2. Yahoo Finance direct API (free, unlimited)
        3. yfinance library (fallback)
        4. Twelve Data (800 credits/day)
        5. Finnhub API (if configured)
        6. Alpaca Markets (free, US stocks)
        7. Robinhood (US stocks, requires credentials)
        8. TradingView API
        9. Financial Modeling Prep (250 calls/day; last, guarded by fmp_guard)
        """
        # Every provider payload leaves here in the canonical contract
        # (app.services.canonical_quote): headline = regular session, any
        # pre/after-hours/overnight print in `extended`.
        from app.services.canonical_quote import attach_extended, canonicalize

        # 1. Public.com (real-time quotes)
        public = await self._fetch_from_public(symbol)
        stale_public = None
        if public and public.get('price') and public.get('price') > 0:
            quote = canonicalize(public)
            if quote and not quote.get('needs_regular'):
                if not quote.get('stale'):
                    return quote
                # Public's `last` is an old (overnight-venue) trade, so the regular price derived from
                # it is an old session's close: ask the regular-session providers for the current
                # one, and keep this only if none of them has a newer print.
                stale_public = quote
                quote = None
            # Public's print is extended-hours (or has no usable baseline) and
            # it did not say what the regular close was: take the regular
            # session from Yahoo and keep Public's print as `extended`. (The
            # old code spliced Yahoo's change onto Public's overnight price.)
            for regular_src in (self._fetch_from_yahoo_direct, self._fetch_from_alpaca):
                reg = await regular_src(symbol)
                if reg and reg.get('price'):
                    merged = attach_extended(reg, public)
                    if merged and not merged.get('needs_regular'):
                        if stale_public is not None and not _newer_regular(merged, stale_public):
                            return stale_public
                        return merged
            if quote and quote.get('regular'):
                return quote  # regular price known, baseline unknown: change 0

        provider = await self._fetch_from_regular_providers(symbol)
        found = canonicalize(provider) if provider else None
        if stale_public is not None:
            return found if (found and not found.get('unavailable') and _newer_regular(found, stale_public)) else stale_public
        return found

    async def _fetch_from_regular_providers(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Fallback chain after Public.com (raw provider payloads)."""

        # 2. Yahoo Finance direct API
        quote = await self._fetch_from_yahoo_direct(symbol)
        if quote and quote.get('price') and quote.get('price') > 0:
            return quote

        # 2b. Alpaca (official keyed API: IEX live trade + SIP daily bars)
        quote = await self._fetch_from_alpaca(symbol)
        if quote and quote.get('price') and quote.get('price') > 0:
            return quote

        # 3. yfinance library
        quote = await self._fetch_from_yfinance(symbol)
        if quote and quote.get('price') and quote.get('price') > 0:
            return quote

        # 4. Twelve Data
        quote = await self._fetch_from_twelve_data(symbol)
        if quote and quote.get('price') and quote.get('price') > 0:
            return quote

        # 5. Finnhub
        quote = await self._fetch_from_finnhub(symbol)
        if quote and quote.get('price') and quote.get('price') > 0:
            return quote

        # 6. Alpaca Markets
        quote = await self._fetch_from_alpaca(symbol)
        if quote and quote.get('price') and quote.get('price') > 0:
            return quote

        # 7. Robinhood (US only)
        quote = await self._fetch_from_robinhood(symbol)
        if quote and quote.get('price') and quote.get('price') > 0:
            return quote

        # 8. TradingView final fallback
        try:
            from app.services.tradingview_fetcher import TradingViewFetcher
            quote = await TradingViewFetcher.get_quote(symbol)
            if quote and quote.get('price') and quote.get('price') > 0:
                return quote
        except Exception as e:
            print(f"TradingView fallback failed for {symbol}: {e}")

        # 9. Financial Modeling Prep, last: 250 calls/day on the free key and
        # every source above is free. Guarded by app.services.fmp_guard.
        quote = await self._fetch_from_fmp(symbol)
        if quote and quote.get('price') and quote.get('price') > 0:
            return quote

        return None
    
    def _update_cache(self, symbol: str, data: Dict[str, Any], ttl: int) -> Optional[QuoteSnapshot]:
        """Update or create cache entry. Returns None on DB error (non-fatal)."""
        try:
            snapshot = self.db.query(QuoteSnapshot).filter(
                QuoteSnapshot.symbol == symbol.upper()
            ).first()

            if snapshot:
                # fetched_at moves only for a current print or one newer than the stored print;
                # an old print answered again is recorded as an attempt, not as a fresh fetch.
                qf.apply_to_row(snapshot, data, ttl)
            else:
                snapshot = QuoteSnapshot(
                    symbol=symbol.upper(),
                    payload=qf.clean_for_store(data),
                    ttl_seconds=ttl,
                    data_source=data.get('data_source')
                )
                self.db.add(snapshot)

            self.db.commit()
            self.db.refresh(snapshot)
            return snapshot
        except Exception as e:
            self.db.rollback()
            print(f"Cache update failed for {symbol}: {e}")
            return None
    
    def _update_cache_bulk(self, quotes: Dict[str, Dict[str, Any]], ttl: int) -> int:
        """Upsert many quotes with one query + one commit (was one commit per symbol)."""
        if not quotes:
            return 0
        try:
            upper = {s.upper(): q for s, q in quotes.items()}
            existing = {
                snap.symbol: snap
                for snap in self.db.query(QuoteSnapshot).filter(QuoteSnapshot.symbol.in_(list(upper))).all()
            }
            now = qf._now()
            for symbol, data in upper.items():
                snap = existing.get(symbol)
                if snap:
                    qf.apply_to_row(snap, data, ttl, now)
                else:
                    self.db.add(QuoteSnapshot(symbol=symbol, payload=qf.clean_for_store(data, now), fetched_at=now,
                                              ttl_seconds=ttl, data_source=data.get('data_source')))
            self.db.commit()
            return len(upper)
        except Exception as e:
            self.db.rollback()
            print(f"Bulk cache update failed for {len(quotes)} symbols: {e}")
            return 0

    async def get_quote(self, symbol: str, force_refresh: bool = False) -> Dict[str, Any]:
        """
        Get quote for a symbol, using cache if fresh.
        
        Returns:
            Quote data dict with price, change, etc.
            If unavailable, returns {"unavailable": True}
        """
        symbol = symbol.upper().strip()
        
        # Check cache first (unless force refresh). db=None = no cache (no DB configured).
        if not force_refresh and self.db is not None:
            data = (await self._db(self._get_cached_quotes_bulk, [symbol])).get(symbol)
            if data:
                return data

        # Fetch fresh data
        quote = await self._fetch_quote(symbol)
        
        if quote:
            ttl = self._get_current_ttl()
            if self.db is not None:
                await self._db(self._update_cache, symbol, quote, ttl)
            quote['cached'] = False
            return quote
        
        # Return unavailable indicator (never fake data)
        return {
            "symbol": symbol,
            "unavailable": True,
            "message": "Quote temporarily unavailable",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
    
    async def get_quotes(self, symbols: List[str], force_refresh: bool = False) -> Dict[str, Dict[str, Any]]:
        """
        Get quotes for multiple symbols with PARALLEL fetching.
        Much faster than sequential fetching!
        
        Returns:
            Dict mapping symbol to quote data
        """
        if not symbols:
            return {}
        
        results = {}
        symbols_to_fetch = []
        
        # First, check cache for all symbols (fast database query)
        if not force_refresh:
            cached = await self._db(self._get_cached_quotes_bulk, symbols)
            for symbol, data in cached.items():
                if data:
                    results[symbol] = data
                else:
                    symbols_to_fetch.append(symbol)
        else:
            symbols_to_fetch = [s.upper() for s in symbols]
        
        # Fetch missing quotes in parallel
        if symbols_to_fetch:
            fresh_quotes = await self._fetch_quotes_parallel(symbols_to_fetch)
            
            # Update cache with fresh data (one worker-thread pass, one commit)
            ttl = self._get_current_ttl()
            to_store = {}
            for symbol, quote in fresh_quotes.items():
                if quote and not quote.get("unavailable"):
                    price = quote.get("price", 0)
                    # Only cache if price is valid (not null, not zero)
                    if price and price > 0:
                        to_store[symbol] = dict(quote)
                        quote['cached'] = False
                    else:
                        # Invalid price, mark as unavailable
                        quote = {
                            "symbol": symbol.upper(),
                            "unavailable": True,
                            "message": "Quote temporarily unavailable",
                            "timestamp": datetime.now(timezone.utc).isoformat()
                        }
                results[symbol] = quote
            if to_store:
                await self._db(self._update_cache_bulk, to_store, ttl)
        
        # Return unavailable for any remaining symbols
        for symbol in symbols:
            symbol_upper = symbol.upper()
            if symbol_upper not in results:
                results[symbol_upper] = {
                    "symbol": symbol_upper,
                    "unavailable": True,
                    "message": "Quote temporarily unavailable",
                    "timestamp": datetime.now(timezone.utc).isoformat()
                }
        
        return results
    
    @staticmethod
    def _print_ok(data: Dict[str, Any], fetched_at: Optional[datetime], now: datetime) -> bool:
        """A cached row is served only while its PRINT is from the current session. A row whose print
        is older is a miss (so it gets refetched whatever its fetched_at / TTL say), unless a refetch
        already found nothing newer within the last session TTL: then it is served as it is, marked
        stale, instead of sending every request through the whole provider chain again."""
        if not qf.is_stale_print(data, fetched_at, now):
            return True
        last = qf.last_attempt_at(data)
        if last is not None and (now - last).total_seconds() < QuoteCacheService.TTL_MARKET_CLOSED:
            data['stale'] = True
            return True
        return False

    def _get_cached_quotes_bulk(self, symbols: List[str]) -> Dict[str, Optional[Dict[str, Any]]]:
        """
        Get multiple cached quotes in a single database query.
        Returns dict with symbol -> quote_data (or None if not cached/expired)
        """
        results = {}
        upper_symbols = [s.upper() for s in symbols]
        
        snapshots = self.db.query(QuoteSnapshot).filter(
            QuoteSnapshot.symbol.in_(upper_symbols)
        ).all()
        
        payloads = {s.symbol: (dict(s.payload or {}), s.fetched_at, s.ttl_seconds) for s in snapshots}
        self._release_connection()
        
        now = qf._now()
        session_ttl = self._get_current_ttl()
        for symbol in upper_symbols:
            entry = payloads.get(symbol)
            if entry and entry[1] is not None:
                data, fetched_at, ttl = entry
                if fetched_at.tzinfo is None:
                    fetched_at = fetched_at.replace(tzinfo=timezone.utc)
                age = (now - fetched_at).total_seconds()
                # One cache row per symbol, one meaning: pre-contract rows are
                # canonicalised on read, and one whose regular price cannot be
                # derived (an overnight print stored as `price`) is a miss.
                data = _canonical_or_none(data)
                if data is not None and age < min(ttl or 0, session_ttl) and self._print_ok(data, fetched_at, now):
                    data['cached'] = True
                    data['cache_age_seconds'] = age
                    results[symbol] = data
                    continue
            results[symbol] = None
        
        return results
    
    async def _fetch_quotes_parallel(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """
        Fetch quotes for multiple symbols in PARALLEL using asyncio.
        This is the key performance optimization!
        """
        results = {}
        
        # Use semaphore to limit concurrent requests
        semaphore = asyncio.Semaphore(self.MAX_CONCURRENT_FETCHES)
        
        async def fetch_with_semaphore(symbol: str) -> tuple:
            async with semaphore:
                quote = await self._fetch_quote(symbol)
                return (symbol, quote)
        
        # Process in batches to avoid overwhelming the API
        for i in range(0, len(symbols), self.BATCH_SIZE):
            batch = symbols[i:i + self.BATCH_SIZE]
            tasks = [fetch_with_semaphore(s) for s in batch]
            
            # Gather all results in parallel
            batch_results = await asyncio.gather(*tasks, return_exceptions=True)
            
            # Track symbols that failed or returned null/zero values
            failed_symbols = []
            
            for result in batch_results:
                if isinstance(result, Exception):
                    continue
                symbol, quote = result
                if quote:
                    price = quote.get("price", 0)
                    # Check if price is valid (not null, not zero)
                    if price and price > 0:
                        results[symbol.upper()] = quote
                    else:
                        # Price is null or zero, mark for TradingView fallback
                        failed_symbols.append(symbol.upper())
                else:
                    # Quote unavailable, mark for TradingView fallback
                    failed_symbols.append(symbol.upper())
            
            # Try TradingView for failed symbols in this batch
            if failed_symbols:
                try:
                    from app.services.tradingview_fetcher import TradingViewFetcher
                    tv_quotes = await TradingViewFetcher.get_quotes_bulk(failed_symbols)
                    
                    from app.services.canonical_quote import canonicalize
                    for symbol, quote in tv_quotes.items():
                        if quote and quote.get("price") and quote.get("price") > 0:
                            results[symbol.upper()] = canonicalize(quote)
                        else:
                            # Still failed, mark as unavailable
                            results[symbol.upper()] = {
                                "symbol": symbol.upper(),
                                "unavailable": True,
                                "message": "Quote temporarily unavailable",
                                "timestamp": datetime.now(timezone.utc).isoformat()
                            }
                except Exception as e:
                    print(f"TradingView batch fallback error: {e}")
                    # Mark failed symbols as unavailable
                    for symbol in failed_symbols:
                        if symbol.upper() not in results:
                            results[symbol.upper()] = {
                                "symbol": symbol.upper(),
                                "unavailable": True,
                                "message": "Quote temporarily unavailable",
                                "timestamp": datetime.now(timezone.utc).isoformat()
                            }
        
        return results
    
    def get_cached_quote(self, symbol: str) -> Optional[Dict[str, Any]]:
        """
        Get cached quote without fetching (sync version).
        Returns None if not cached or expired.
        """
        snapshot = self.db.query(QuoteSnapshot).filter(
            QuoteSnapshot.symbol == symbol.upper()
        ).first()
        
        data = _canonical_or_none(dict(snapshot.payload or {})) if snapshot else None
        if snapshot and data is not None and self._is_cache_fresh(snapshot) \
                and self._print_ok(data, snapshot.fetched_at, qf._now()):
            data['cached'] = True
            return data
        
        return None
    
    def clear_cache(self, symbol: Optional[str] = None):
        """Clear cache for a symbol or all symbols"""
        if symbol:
            self.db.query(QuoteSnapshot).filter(
                QuoteSnapshot.symbol == symbol.upper()
            ).delete()
        else:
            self.db.query(QuoteSnapshot).delete()
        self.db.commit()
