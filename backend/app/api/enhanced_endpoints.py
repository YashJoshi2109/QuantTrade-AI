"""
Enhanced API endpoints for real-time quotes, fundamentals, and portfolio management
"""
import logging
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import datetime
from pydantic import BaseModel
import asyncio
import math
import time
from functools import partial

from app.db.database import get_db
from app.models.symbol import Symbol
from app.models.fundamentals import Fundamentals
from app.models.realtime_quote import RealtimeQuote, MarketIndex
from app.models.portfolio import Portfolio, Position, Transaction, TransactionType
from app.services.enhanced_data_fetcher import EnhancedDataFetcher
from app.services.portfolio_service import PortfolioService
from app.services.realtime_news_fetcher import RealtimeNewsFetcher, _is_likely_ticker_symbol
from app.services.finnhub_fetcher import FinnhubFetcher
from app.services.finviz_fetcher import meaningful_peg, normalize_earnings_date
from app.services.ticker_validation import normalize_ticker, UnknownTickerError, classify_asset_type
from app.services.rate_limiter import get_api_stats
from app.api.auth import get_current_user, require_admin
from app.models.user import User
from app.models.watchlist import Watchlist
from app.services.model_status import ml_model_promoted
from app.services.stock_analysis_client import fetch_stock_prediction_payload
from app.services.quote_cache import QuoteCacheService
from app.config import settings
from app.logging_setup import exc_summary

logger = logging.getLogger(__name__)

router = APIRouter()

# When user has no watchlist (or unauthenticated), still drive the alerts strip from liquid names + live quotes
_DEFAULT_ALERT_SYMBOLS = [
    "SPY", "QQQ", "NVDA", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA", "AMD",
    "AVGO", "JPM", "XOM", "UNH",
]


# ============= REAL-TIME QUOTES =============

class QuoteResponse(BaseModel):
    symbol: str
    last_price: float
    change: Optional[float]
    change_percent: Optional[float]
    volume: Optional[int]
    high: Optional[float]
    low: Optional[float]
    open: Optional[float]
    data_source: str
    latency_ms: int
    timestamp: datetime
    previous_close: Optional[float] = None
    # True when the only price available is an older daily bar than the
    # latest completed session (the live providers all failed).
    stale: bool = False
    # Canonical quote contract (app.services.canonical_quote). last_price /
    # change / change_percent / previous_close are the REGULAR session;
    # an extended-hours print is only ever in `extended`.
    regular: Optional[dict] = None
    extended: Optional[dict] = None
    as_of: Optional[str] = None           # trade time of the regular price
    session: Optional[str] = None         # session of last_price: "regular"
    source: Optional[str] = None
    quote_version: Optional[int] = None
    # Ticker lifecycle (app.services.ticker_lifecycle): "active" | "reused".
    # Retired tickers never get here: the endpoint answers 410 status=inactive.
    lifecycle_status: Optional[str] = None
    data_quality: Optional[str] = None

    class Config:
        from_attributes = True


def canonical_quote_response(symbol: str, q: dict, start_time: Optional[datetime] = None) -> "QuoteResponse":
    """QuoteResponse from a QuoteCacheService payload (canonicalised if it is
    not already)."""
    from app.services.canonical_quote import canonicalize

    from app.services.ticker_lifecycle import lifecycle_payload

    c = canonicalize(q) or {}
    start_time = start_time or datetime.utcnow()
    life = lifecycle_payload(symbol)
    return QuoteResponse(
        lifecycle_status=life["lifecycle_status"],
        data_quality=life["data_quality"],
        symbol=symbol,
        last_price=float(c["price"]),
        change=c.get("change"),
        change_percent=c.get("change_percent"),
        volume=int(c.get("volume") or 0),
        high=c.get("high") or None,
        low=c.get("low") or None,
        open=c.get("open") or None,
        previous_close=c.get("previous_close") or None,
        data_source=c.get("data_source") or "live",
        latency_ms=int((datetime.utcnow() - start_time).total_seconds() * 1000),
        timestamp=_parse_dt(c.get("as_of") or c.get("market_time") or c.get("timestamp")),
        stale=bool(c.get("stale")),
        regular=c.get("regular"),
        extended=c.get("extended"),
        as_of=c.get("as_of"),
        session=c.get("session"),
        source=c.get("source"),
        quote_version=c.get("quote_version"),
    )


def _bar_session_date(ts: datetime):
    """ET trading date of a daily bar timestamp (bars are stamped at
    midnight ET, i.e. 04:00/05:00 UTC)."""
    from datetime import timezone as _tz
    from app.services import market_calendar as mc

    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=_tz.utc)
    return ts.astimezone(mc.ET).date()


def db_bar_is_current(bar_ts: datetime, now: Optional[datetime] = None) -> bool:
    """Can the latest stored daily bar stand in for a quote right now?

    Only when it is the bar of the latest completed session AND the regular
    session is not running (during the session a daily bar is never live).
    The old endpoint served the newest DB bar unconditionally: on
    Thanksgiving 2026 it showed AAPL 354.07 (+1.43%), the Nov 24 bar, while
    the Nov 25 close was 355.58 (+0.43%).
    """
    from app.services import market_calendar as mc

    if mc.session_at(now) == mc.REGULAR:
        return False
    return _bar_session_date(bar_ts) >= mc.last_completed_session(now)


def _run_async(fn, *args):
    """Run a coroutine function from this sync (threadpool) endpoint."""
    from app.services.async_bridge import run_async

    return run_async(fn, *args)


def _live_quote(symbol: str, db: Session) -> Optional[dict]:
    try:
        q = _run_async(QuoteCacheService(db).get_quote, symbol)
    except Exception as e:  # provider/network failure: caller falls back
        logger.info("live quote failed for %s: %s", symbol, exc_summary(e))
        return None
    if not q or q.get("unavailable") or not q.get("price") or float(q["price"]) <= 0:
        return None
    return q


def _parse_dt(value) -> datetime:
    from datetime import timezone as _tz

    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return datetime.now(_tz.utc)


@router.get("/quote/{symbol}", response_model=QuoteResponse)
def get_realtime_quote(symbol: str, db: Session = Depends(get_db)):
    """Get real-time quote with millisecond-level latency tracking"""
    from datetime import datetime
    from app.models.price import PriceBar
    
    start_time = datetime.utcnow()

    def _to_float(value: Optional[object], default: float = 0.0) -> float:
        try:
            if value is None:
                return default
            if isinstance(value, str):
                return float(value.replace('%', '').replace(',', '').strip())
            return float(value)
        except Exception:
            return default
    
    from app.services.ticker_lifecycle import inactive_quote_error

    gone = inactive_quote_error(symbol)
    if gone is not None:
        raise gone

    try:
        # The canonical quote (QuoteCacheService, the same quote_snapshots row
        # the copilot / watchlist / portfolio / alerts read) comes first. A DB
        # daily bar is only a fallback when every live provider failed, and is
        # flagged stale when it predates the latest completed session.
        live = _live_quote(symbol.upper(), db)
        if live:
            return canonical_quote_response(symbol.upper(), live, start_time)

        # Get symbol from database
        db_symbol = db.query(Symbol).filter(Symbol.symbol == symbol.upper()).first()
        if not db_symbol:
            fallback_data = EnhancedDataFetcher.fetch_realtime_quote(symbol.upper(), db)
            if fallback_data.get("error") or _to_float(fallback_data.get("last_price")) <= 0:
                raise HTTPException(status_code=404, detail=f"Symbol {symbol} not found")

            return QuoteResponse(
                symbol=symbol.upper(),
                last_price=_to_float(fallback_data.get("last_price")),
                change=_to_float(fallback_data.get("change"), None),
                change_percent=_to_float(fallback_data.get("change_percent"), None),
                volume=int(_to_float(fallback_data.get("volume"), 0)),
                high=_to_float(fallback_data.get("high"), None),
                low=_to_float(fallback_data.get("low"), None),
                open=_to_float(fallback_data.get("open"), None),
                data_source=fallback_data.get("data_source", "external"),
                latency_ms=int(fallback_data.get("latency_ms") or (datetime.utcnow() - start_time).total_seconds() * 1000),
                timestamp=fallback_data.get("timestamp") or datetime.utcnow()
            )
        
        # Get latest price from database
        # Bars with a NULL close (partial ingests, delisted tickers) must not be
        # served as a quote: PARA returned last_price=null with a volume.
        # Postgres stores provider NaN as NaN (not NULL), so filter in Python too.
        from app.services.bar_hygiene import is_valid_bar
        recent_bars = [b for b in db.query(PriceBar).filter(
            PriceBar.symbol_id == db_symbol.id,
            PriceBar.close.isnot(None),
        ).order_by(PriceBar.timestamp.desc()).limit(10).all() if is_valid_bar(b)]
        latest_price = recent_bars[0] if recent_bars else None
        
        if not latest_price:
            fallback_data = EnhancedDataFetcher.fetch_realtime_quote(symbol.upper(), db)
            if fallback_data.get("error") or _to_float(fallback_data.get("last_price")) <= 0:
                raise HTTPException(status_code=404, detail=f"No current price for {symbol} (ticker may be delisted)")

            return QuoteResponse(
                symbol=symbol.upper(),
                last_price=_to_float(fallback_data.get("last_price")),
                change=_to_float(fallback_data.get("change"), None),
                change_percent=_to_float(fallback_data.get("change_percent"), None),
                volume=int(_to_float(fallback_data.get("volume"), 0)),
                high=_to_float(fallback_data.get("high"), None),
                low=_to_float(fallback_data.get("low"), None),
                open=_to_float(fallback_data.get("open"), None),
                data_source=fallback_data.get("data_source", "external"),
                latency_ms=int(fallback_data.get("latency_ms") or (datetime.utcnow() - start_time).total_seconds() * 1000),
                timestamp=fallback_data.get("timestamp") or datetime.utcnow()
            )
        
        stale = not db_bar_is_current(latest_price.timestamp)

        # Get previous price for change calculation
        prev_price = recent_bars[1] if len(recent_bars) > 1 else None
        
        base = prev_price.close if prev_price else latest_price.open
        change = (latest_price.close - base) if base else None
        change_percent = (change / base) * 100 if base and change is not None else None
        
        latency_ms = int((datetime.utcnow() - start_time).total_seconds() * 1000)
        
        quote_data = {
            "symbol": symbol.upper(),
            "last_price": float(latest_price.close),
            "change": float(change) if change is not None else None,
            "change_percent": float(change_percent) if change_percent is not None else None,
            "volume": int(latest_price.volume) if latest_price.volume else 0,
            "high": float(latest_price.high) if latest_price.high is not None else None,
            "low": float(latest_price.low) if latest_price.low is not None else None,
            "open": float(latest_price.open) if latest_price.open is not None else None,
            "data_source": "database",
            "latency_ms": latency_ms,
            "timestamp": latest_price.timestamp,
            "previous_close": float(base) if base else None,
            "stale": stale,
        }
        
        return QuoteResponse(**quote_data)
        
    except HTTPException:
        raise
    except Exception as e:
        print(f"Quote error for {symbol}: {e}")
        logger.exception("Failed to fetch quote")
        raise HTTPException(status_code=500, detail="Failed to fetch quote")


@router.get("/market-indices", response_model=List[dict])
async def get_market_indices(db: Session = Depends(get_db)):
    """Get major market indices using yfinance with PARALLEL fetching and database cache"""
    import yfinance as yf
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from app.models.realtime_quote import MarketIndex
    
    indices_config = [
        {"symbol": "^GSPC", "name": "S&P 500"},
        {"symbol": "^IXIC", "name": "NASDAQ Composite"},
        {"symbol": "^DJI", "name": "Dow Jones"},
        {"symbol": "^RUT", "name": "Russell 2000"},
        {"symbol": "^VIX", "name": "VIX (Volatility)"},
        {"symbol": "GLD", "name": "GLD (Gold ETF)"},
        {"symbol": "USO", "name": "USO (Oil ETF)"},
        {"symbol": "TLT", "name": "20+ Yr Treasuries"},
        {"symbol": "XLF", "name": "Financials (XLF)"},
        {"symbol": "XLE", "name": "Energy (XLE)"},
    ]
    
    def fetch_index_sync(config: dict) -> dict:
        """Synchronous index fetch for thread pool"""
        try:
            ticker = yf.Ticker(config["symbol"])
            hist = ticker.history(period="2d", timeout=10)
            
            if not hist.empty and len(hist) >= 2:
                current_price = float(hist['Close'].iloc[-1])
                prev_close = float(hist['Close'].iloc[-2])
                change = current_price - prev_close
                change_percent = (change / prev_close * 100) if prev_close else 0
                
                return {
                    "symbol": config["symbol"],
                    "name": config["name"],
                    "price": round(current_price, 2),
                    "change": round(change, 2),
                    "change_percent": round(change_percent, 2),
                    "timestamp": datetime.utcnow(),
                    "success": True
                }
        except Exception as e:
            print(f"yfinance error for {config['symbol']}: {e}")
        
        return {
            "symbol": config["symbol"],
            "name": config["name"],
            "success": False
        }
    
    results = []
    loop = asyncio.get_event_loop()
    
    # Fetch all indices in PARALLEL using thread pool
    with ThreadPoolExecutor(max_workers=min(12, len(indices_config))) as executor:
        futures = [loop.run_in_executor(executor, fetch_index_sync, config) for config in indices_config]
        fetched = await asyncio.gather(*futures)
    
    # DB cache write / fallback read is blocking: run it in a worker thread,
    # not on the event loop (it froze every request when the pool was busy).
    return await asyncio.to_thread(_merge_indices_with_db_cache, db, fetched)


def _merge_indices_with_db_cache(db: Session, fetched: list) -> list:
    from app.models.realtime_quote import MarketIndex

    results = []
    for result in fetched:
        if result.get("success"):
            # Cache to database (async-safe)
            try:
                db_index = db.query(MarketIndex).filter(
                    MarketIndex.index_symbol == result["symbol"]
                ).first()
                
                if db_index:
                    db_index.last_price = result["price"]
                    db_index.change = result["change"]
                    db_index.change_percent = result["change_percent"]
                    db_index.quote_timestamp = result["timestamp"]
                else:
                    db_index = MarketIndex(
                        index_symbol=result["symbol"],
                        index_name=result["name"],
                        last_price=result["price"],
                        change=result["change"],
                        change_percent=result["change_percent"],
                        quote_timestamp=result["timestamp"]
                    )
                    db.add(db_index)
                db.commit()
            except Exception as db_error:
                print(f"DB cache error for {result['symbol']}: {db_error}")
                db.rollback()
            
            results.append({
                "symbol": result["symbol"],
                "name": result["name"],
                "price": result["price"],
                "change": result["change"],
                "change_percent": result["change_percent"],
                "timestamp": result["timestamp"]
            })
        else:
            # Use database cache as fallback
            try:
                db_index = db.query(MarketIndex).filter(
                    MarketIndex.index_symbol == result["symbol"]
                ).first()
                
                if db_index and db_index.last_price:
                    results.append({
                        "symbol": result["symbol"],
                        "name": result["name"],
                        "price": round(db_index.last_price, 2),
                        "change": round(db_index.change or 0, 2),
                        "change_percent": round(db_index.change_percent or 0, 2),
                        "timestamp": db_index.quote_timestamp or datetime.utcnow()
                    })
                else:
                    results.append({
                        "symbol": result["symbol"],
                        "name": result["name"],
                        "price": 0,
                        "change": 0,
                        "change_percent": 0,
                        "timestamp": datetime.utcnow()
                    })
            except Exception:
                results.append({
                    "symbol": result["symbol"],
                    "name": result["name"],
                    "price": 0,
                    "change": 0,
                    "change_percent": 0,
                    "timestamp": datetime.utcnow()
                })
    
    return results


# ============= FUNDAMENTALS =============

class FundamentalsResponse(BaseModel):
    symbol: str
    company_name: Optional[str]
    sector: Optional[str]
    industry: Optional[str]
    market_cap: Optional[float]
    pe_ratio: Optional[float]
    price_to_book: Optional[float]
    dividend_yield: Optional[float]
    profit_margin: Optional[float]
    roe: Optional[float]
    debt_to_equity: Optional[float]
    beta: Optional[float]
    target_price: Optional[float]
    recommendation: Optional[str]
    fetched_at: Optional[datetime]
    
    class Config:
        from_attributes = True


# ============= REAL-TIME NEWS =============

class NewsArticleResponse(BaseModel):
    title: str
    content: Optional[str]
    source: str
    url: str
    published_at: datetime
    sentiment: Optional[str] = "Neutral"
    thumbnail: Optional[str] = None
    related_tickers: Optional[List[str]] = []


class PredictionAlertResponse(BaseModel):
    symbol: str
    timeframe: str
    direction: str
    # "model": a forecast from a promoted ML model (expected_return/confidence set).
    # "session_move": a move that already happened today (only change_percent set).
    # Older clients that ignore `kind` still read the factual `message`.
    kind: str = "model"
    expected_return: Optional[float] = None
    confidence: Optional[float] = None
    change_percent: Optional[float] = None
    # US-market trading day (YYYY-MM-DD) a session_move belongs to.
    session_date: Optional[str] = None
    # True only while that session is in progress (quotes are live); False after the close.
    session_live: Optional[bool] = None
    severity: str
    message: str
    name: Optional[str] = None


def _apply_shared_sentiment(articles: list) -> None:
    """Set 'sentiment' (Bullish/Bearish/Neutral) without loading a model in the API:
    FinBERT label from news_items (scored by the news-worker) when the article is
    known by URL/title hash, else the deterministic keyword rule."""
    if not articles:
        return
    from app.services.news_intel.legacy import apply_legacy_sentiment

    try:
        apply_legacy_sentiment(articles, score_key=None)
    except Exception as e:  # never fail the page over sentiment
        logger.warning("legacy sentiment failed: %s", e)


@router.get("/news/{symbol}/realtime", response_model=List[NewsArticleResponse])
def get_realtime_news(
    symbol: str,
    limit: int = Query(20, ge=1, le=100),
    sources: Optional[str] = Query(
        None,
        description="Comma-separated sources: yfinance,google,newsapi,marketwatch. Default: all"
    )
):
    """
    Get real-time news from multiple sources
    - yfinance: Fastest, most reliable (200-500ms)
    - Google News: Free RSS feed
    - NewsAPI: Requires API key
    - MarketWatch: Web scraping
    """
    try:
        # Get company name for better search results
        company_name = None  # Could fetch from DB if available
        
        if sources:
            # Fetch from specific sources
            source_list = [s.strip().lower() for s in sources.split(',')]
            articles = []
            
            if 'yfinance' in source_list:
                articles.extend(RealtimeNewsFetcher.fetch_yfinance_news(symbol, limit))
            if 'google' in source_list:
                articles.extend(
                    RealtimeNewsFetcher.fetch_google_news_rss(
                        symbol,
                        limit,
                        append_stock_suffix=_is_likely_ticker_symbol(symbol),
                    )
                )
            if 'newsapi' in source_list:
                articles.extend(RealtimeNewsFetcher.fetch_newsapi_news(symbol, company_name, limit))
            if 'marketwatch' in source_list:
                articles.extend(RealtimeNewsFetcher.fetch_marketwatch_news(symbol, max(limit // 2, 5)))
        else:
            # Fetch from all sources - ensure minimum per source
            limit_per_source = max(limit // 4, 5)  # At least 5 per source
            articles = RealtimeNewsFetcher.fetch_combined_realtime_news(
                symbol,
                company_name,
                limit_per_source=limit_per_source
            )
        
        # Limit total results
        articles = articles[:limit]
        _apply_shared_sentiment(articles)
        
        return [NewsArticleResponse(**article) for article in articles]
        
    except Exception as e:
        print(f"Error fetching real-time news: {e}")
        logger.exception("Failed to fetch news")
        raise HTTPException(status_code=500, detail="Failed to fetch news")


@router.get("/news/{symbol}/yfinance", response_model=List[NewsArticleResponse])
def get_yfinance_news(symbol: str, limit: int = Query(20, ge=1, le=50)):
    """Get news exclusively from yfinance (fastest)"""
    try:
        articles = RealtimeNewsFetcher.fetch_yfinance_news(symbol, limit)
        return [NewsArticleResponse(**article) for article in articles]
    except Exception as e:
        print(f"Error fetching yfinance news: {e}")
        logger.exception("Internal server error")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/news/market/breaking")
def get_breaking_market_news(limit: int = Query(10, ge=1, le=50)):
    """
    Get breaking market news from multiple sources.
    Combines Google News RSS (multiple queries), yfinance (market ETFs),
    and NewsAPI when available for comprehensive daily coverage.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import re

    def extract_tickers(title: str) -> list:
        """Extract stock tickers from title (uppercase 1-5 letter words preceded by $ or in parentheses)."""
        tickers = re.findall(r'\$([A-Z]{1,5})\b', title)
        tickers += re.findall(r'\(([A-Z]{1,5})\)', title)
        # Filter common false positives
        noise = {'CEO', 'IPO', 'GDP', 'ETF', 'SEC', 'FDA', 'NYSE', 'AI', 'US', 'UK', 'EU', 'FED', 'CPI', 'AND', 'THE', 'FOR', 'ARE', 'BUT'}
        return [t for t in set(tickers) if t not in noise][:5]

    try:
        all_articles = []

        # ── 1. Google News RSS – multiple market queries in parallel ──
        # Phrase searches: do not append "+stock" (see fetch_google_news_rss).
        rss_queries = [
            "stock market today",
            "Wall Street finance",
            "S&P 500 Nasdaq Dow Jones",
            "economy finance breaking news",
            "earnings report stocks",
            "Federal Reserve interest rates economy",
            "yahoo finance stock market",
        ]

        per_query_limit = max(limit // 3, 5)

        def _fetch_rss(q: str):
            return RealtimeNewsFetcher.fetch_google_news_rss(
                q, per_query_limit, append_stock_suffix=False
            )

        def _finnhub_market_batch() -> list:
            if not getattr(settings, "FINNHUB_API_KEY", None):
                return []
            try:
                raw = FinnhubFetcher.get_market_news(
                    "general", per_query_limit, priority="high"
                )
                out = []
                for item in raw if isinstance(raw, list) else []:
                    dt = item.get("datetime")
                    pub = (
                        datetime.fromtimestamp(int(dt))
                        if dt
                        else datetime.utcnow()
                    )
                    rel = (item.get("related") or "") or ""
                    tickers = [
                        x.strip()
                        for x in str(rel).split(",")
                        if x.strip()
                    ][:5]
                    out.append({
                        "title": item.get("headline", "") or "",
                        "content": item.get("summary", "") or "",
                        "source": item.get("source", "Finnhub") or "Finnhub",
                        "url": item.get("url", "") or "",
                        "published_at": pub,
                        "sentiment": "Neutral",
                        "thumbnail": item.get("image"),
                        "related_tickers": tickers,
                    })
                return out
            except Exception as e:
                print(f"Finnhub market news error: {e}")
                return []

        with ThreadPoolExecutor(max_workers=8) as pool:
            rss_futures = {pool.submit(_fetch_rss, q): q for q in rss_queries}

            # ── 2. yfinance – broad market ETFs (Yahoo-sourced headlines) ──
            yf_symbols = ["SPY", "QQQ", "DIA", "IWM", "XLF"]
            yf_futures = {}
            for sym in yf_symbols:
                yf_futures[
                    pool.submit(
                        RealtimeNewsFetcher.fetch_yfinance_news,
                        sym,
                        per_query_limit,
                    )
                ] = sym

            # ── 3. NewsAPI (if key configured) ──
            newsapi_future = None
            if getattr(settings, 'NEWSAPI_KEY', None):
                newsapi_future = pool.submit(
                    RealtimeNewsFetcher.fetch_newsapi_news,
                    "stock market",
                    "stock market Wall Street finance",
                    per_query_limit
                )

            finnhub_future = pool.submit(_finnhub_market_batch)

            # Collect RSS results
            for future in as_completed(rss_futures):
                try:
                    all_articles.extend(future.result())
                except Exception as e:
                    print(f"RSS query error: {e}")

            # Collect yfinance results
            for future in as_completed(yf_futures):
                try:
                    all_articles.extend(future.result())
                except Exception as e:
                    print(f"yfinance error: {e}")

            # Collect NewsAPI results
            if newsapi_future:
                try:
                    all_articles.extend(newsapi_future.result())
                except Exception as e:
                    print(f"NewsAPI error: {e}")

            try:
                all_articles.extend(finnhub_future.result())
            except Exception as e:
                print(f"Finnhub batch error: {e}")

        # ── Deduplicate by title, preferring articles with thumbnails ──
        # First pass: index by normalized title, keep the richest version
        title_map: dict = {}  # title_key -> article
        for article in all_articles:
            title = (article.get('title') or '').strip()
            if not title:
                continue
            article['url'] = (article.get('url') or '').strip()
            article['title'] = title
            title_key = title.lower()[:80]

            existing = title_map.get(title_key)
            if existing is None:
                title_map[title_key] = article
            else:
                # Prefer article with thumbnail, then with longer content
                if article.get('thumbnail') and not existing.get('thumbnail'):
                    title_map[title_key] = article
                elif article.get('content') and len(article.get('content', '')) > len(existing.get('content', '')):
                    # Keep richer content but merge thumbnail if available
                    if not article.get('thumbnail') and existing.get('thumbnail'):
                        article['thumbnail'] = existing['thumbnail']
                    title_map[title_key] = article

        # Second pass: deduplicate by URL
        seen_urls: set = set()
        unique = []
        for article in title_map.values():
            url = article.get('url', '')
            if url and url in seen_urls:
                continue
            if url:
                seen_urls.add(url)

            # Extract tickers from title if not provided
            if not article.get('related_tickers'):
                tickers = extract_tickers(article.get('title', ''))
                if tickers:
                    article['related_tickers'] = tickers

            unique.append(article)

        # ── Sort: prioritize articles with thumbnails, then by recency ──
        unique.sort(
            key=lambda x: (
                1 if x.get('thumbnail') else 0,
                x.get('published_at', datetime.utcnow()),
            ),
            reverse=True,
        )

        final = unique[:limit]
        # Shared FinBERT classifier (one batch for the page) replaces the old
        # per-endpoint keyword lists; provider labels are not trusted (most
        # sources hard-code "Neutral").
        _apply_shared_sentiment(final)
        print(f"✓ Breaking news: {len(final)} articles (from {len(all_articles)} raw, {len(unique)} unique)")
        return [NewsArticleResponse(**a) for a in final]

    except Exception as e:
        print(f"Error fetching breaking news: {e}")
        logger.exception("Internal server error")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/fundamentals/{symbol}")
def get_fundamentals(symbol: str, db: Session = Depends(get_db)):
    """Get fundamental data for a symbol (sync handler: runs in threadpool)."""
    symbol = normalize_ticker(symbol)
    db_symbol = db.query(Symbol).filter(Symbol.symbol == symbol).first()
    
    if not db_symbol:
        # Validates upstream first; unknown tickers raise 404, no row created
        from app.services.data_fetcher import DataFetcher
        db_symbol = DataFetcher.sync_symbol_to_db(db, symbol)
    
    # Get cached fundamentals
    fundamentals = db.query(Fundamentals).filter(
        Fundamentals.symbol_id == db_symbol.id
    ).first()
    
    # Refresh if older than 1 hour or doesn't exist
    needs_refresh = False
    if fundamentals is None or fundamentals.fetched_at is None or fundamentals.market_cap is None:
        # Empty rows were cached while Finviz returned 403 — don't serve them for an hour.
        needs_refresh = True
    else:
        # Handle timezone-aware vs naive datetimes safely
        from datetime import timezone
        fetched = fundamentals.fetched_at
        if fetched.tzinfo is None:  # naive timestamps are stored as UTC
            fetched = fetched.replace(tzinfo=timezone.utc)
        age_seconds = (datetime.now(timezone.utc) - fetched).total_seconds()
        needs_refresh = age_seconds > 3600

    if needs_refresh:
        fundamentals = EnhancedDataFetcher.sync_fundamentals(symbol.upper(), db)

    # Rows come from finviz (percents) or yfinance (ratios); serve one unit.
    from app.services.fundamental_units import normalize_fundamental_units
    units = normalize_fundamental_units({
        k: getattr(fundamentals, k, None) for k in (
            "profit_margin", "operating_margin", "gross_margin", "roe", "roa", "roi",
            "dividend_yield", "debt_to_equity")})

    payload = {
        "symbol": db_symbol.symbol,
        "asset_type": classify_asset_type(db_symbol.symbol, db_symbol.asset_type),
        "company_name": fundamentals.company_name or db_symbol.name,
        "sector": fundamentals.sector,
        "industry": fundamentals.industry,
        "country": fundamentals.country,
        
        # Valuation
        "market_cap": fundamentals.market_cap,
        "pe_ratio": fundamentals.pe_ratio,
        "forward_pe": fundamentals.forward_pe,
        "peg_ratio": meaningful_peg(fundamentals.peg_ratio),
        "price_to_sales": fundamentals.price_to_sales,
        "price_to_book": fundamentals.price_to_book,
        
        # Profitability (percentage points: 27.6 == 27.6 %)
        "profit_margin": units["profit_margin"],
        "operating_margin": units["operating_margin"],
        "gross_margin": units["gross_margin"],
        "roe": units["roe"],
        "roa": units["roa"],
        "roi": units["roi"],
        
        # Dividends (percent number, 0.45 = 0.45%)
        "dividend_yield": units["dividend_yield"],

        # Financial health — debt_to_equity is a plain ratio (0.84), never percent
        "debt_to_equity": units["debt_to_equity"],
        "current_ratio": fundamentals.current_ratio,
        "quick_ratio": fundamentals.quick_ratio,
        
        # Performance
        "beta": fundamentals.beta,
        "rsi": fundamentals.rsi,
        # Use week_52_* naming to match frontend expectations
        "week_52_high": fundamentals.week_52_high,
        "week_52_low": fundamentals.week_52_low,
        
        # Earnings
        "eps": fundamentals.eps,
        "eps_next_quarter": fundamentals.eps_next_quarter,
        # ISO date (YYYY-MM-DD); rows cached before normalisation held "Nov 02"
        "earnings_date": normalize_earnings_date(fundamentals.earnings_date),
        
        # Analyst
        "target_price": fundamentals.target_price,
        "recommendation": fundamentals.recommendation,
        
        "fetched_at": fundamentals.fetched_at
    }
    return _complete_and_sanitize(db, db_symbol, payload)


def _reference_price(db: Session, db_symbol) -> Optional[float]:
    """Canonical cached quote (no provider call), else the last valid daily close."""
    from app.models.price import PriceBar
    from app.services.bar_hygiene import finite_pos

    try:
        q = QuoteCacheService(db).get_cached_quote(db_symbol.symbol)
        p = finite_pos((q or {}).get("price"))
        if p:
            return p
    except Exception:
        pass
    bar = (db.query(PriceBar.close).filter(PriceBar.symbol_id == db_symbol.id, PriceBar.close > 0)
           .order_by(PriceBar.timestamp.desc()).first())
    return finite_pos(bar[0]) if bar else None


def _yf_shares_outstanding(symbol: str) -> Optional[float]:
    try:
        import yfinance as yf
        from app.services.bar_hygiene import finite_pos
        from app.services.ticker_validation import yahoo_symbol

        return finite_pos(yf.Ticker(yahoo_symbol(symbol)).fast_info.get("shares"))
    except Exception:
        return None


def _bar_range_52w(db: Session, symbol_id: int):
    """(low, high, sessions) over the last 252 clean daily bars after any split break."""
    from app.models.price import PriceBar
    from app.services.bar_hygiene import clean_bar_dicts, clean_tail_start

    rows = (db.query(PriceBar).filter(PriceBar.symbol_id == symbol_id)
            .order_by(PriceBar.timestamp.desc()).limit(260).all())
    bars = clean_bar_dicts(reversed(rows))
    if not bars:
        return None
    bars = bars[clean_tail_start([b["close"] for b in bars]):][-252:]
    return min(b["low"] for b in bars), max(b["high"] for b in bars), len(bars)


def _complete_and_sanitize(db: Session, db_symbol, payload: dict) -> dict:
    """Fill omitted market cap / P/E / 52w range from data we hold, then drop
    implausible values (app.services.fundamental_sanity). Notes per field."""
    from app.models.edgar import FinancialStatement
    from app.services.fundamental_sanity import fill_missing, sanitize, sec_ttm_eps_and_shares
    from app.services.ticker_lifecycle import lifecycle_payload

    try:
        price = _reference_price(db, db_symbol)
        is_fund = payload.get("asset_type") in ("etf", "fund", "index")
        ttm_eps = shares = None
        eps_source = ""
        if not is_fund and (payload.get("market_cap") is None or payload.get("pe_ratio") is None):
            stmts = (db.query(FinancialStatement).filter(FinancialStatement.symbol_id == db_symbol.id)
                     .order_by(FinancialStatement.period_end_date.desc()).limit(12).all())
            ttm_eps, shares, eps_source = sec_ttm_eps_and_shares(stmts)
        shares_source = "SEC XBRL diluted shares"
        if shares is None and payload.get("market_cap") is None and not is_fund:
            shares = _yf_shares_outstanding(db_symbol.symbol)
            shares_source = "yfinance shares outstanding"
        payload = sanitize(payload, price)
        payload = fill_missing(payload, price, ttm_eps=ttm_eps, shares=shares, eps_source=eps_source,
                               shares_source=shares_source, is_fund=is_fund)
        notes = payload["field_notes"]
        if payload.get("week_52_high") is None or payload.get("week_52_low") is None:
            rng = _bar_range_52w(db, db_symbol.id)
            if rng and price:
                lo, hi, n = rng
                ok = lo <= price * 1.03 and hi >= price * 0.97
                if ok:
                    payload["week_52_low"], payload["week_52_high"] = lo, hi
                    src = f"high/low of the last {n} daily bars"
                    if n < 250:
                        src += f" (only {n} sessions of clean history)"
                    for k in ("week_52_low", "week_52_high"):
                        notes[k] = {"status": "derived", "source": src}
        life = lifecycle_payload(db_symbol.symbol, db_symbol)
        if life["data_quality"] != "ok":
            payload["data_quality"] = life["data_quality"]
        elif any(v.get("status") == "implausible" for v in notes.values()):
            payload["data_quality"] = "limited"
        else:
            payload["data_quality"] = "ok"
        payload["reference_price"] = price
    except Exception as e:  # completeness is best effort; never fail the endpoint
        logger.warning("fundamentals completeness failed for %s: %s", db_symbol.symbol, e)
        payload.setdefault("field_notes", {})
    return payload


@router.post("/fundamentals/{symbol}/sync", dependencies=[Depends(require_admin)])
def sync_fundamentals(symbol: str, db: Session = Depends(get_db)):
    """Force refresh fundamentals from Finviz (admin only; not called by the UI)"""
    try:
        fundamentals = EnhancedDataFetcher.sync_fundamentals(symbol.upper(), db)
        return {
            "symbol": symbol.upper(),
            "message": "Fundamentals synced successfully",
            "fetched_at": fundamentals.fetched_at
        }
    except Exception as e:
        logger.exception("Internal server error")
        raise HTTPException(status_code=500, detail="Internal server error")


# ============= BULK SYNC =============

@router.post("/sync/sp500", dependencies=[Depends(require_admin)])
def sync_sp500_stocks(
    limit: Optional[int] = Query(None, description="Limit number of stocks to sync"),
    db: Session = Depends(get_db)
):
    """Sync all S&P 500 stocks (use with caution, may take time)"""
    try:
        EnhancedDataFetcher.bulk_sync_sp500(db, limit)
        return {"message": f"S&P 500 sync initiated (limit: {limit or 'all'})"}
    except Exception as e:
        logger.exception("Internal server error")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/sync/nasdaq", dependencies=[Depends(require_admin)])
def sync_nasdaq_stocks(
    limit: Optional[int] = Query(None, description="Limit number of stocks to sync"),
    db: Session = Depends(get_db)
):
    """Sync all NASDAQ 100 stocks"""
    try:
        EnhancedDataFetcher.bulk_sync_nasdaq(db, limit)
        return {"message": f"NASDAQ sync initiated (limit: {limit or 'all'})"}
    except Exception as e:
        logger.exception("Internal server error")
        raise HTTPException(status_code=500, detail="Internal server error")


# ============= PORTFOLIO MANAGEMENT =============

class CreatePortfolioRequest(BaseModel):
    name: str
    initial_cash: float = 100000.0


class TradeRequest(BaseModel):
    symbol: str
    transaction_type: str  # "BUY" or "SELL"
    quantity: float
    price: Optional[float] = None
    fees: float = 0.0
    notes: Optional[str] = None


@router.post("/portfolio/create")
def create_portfolio(
    request: CreatePortfolioRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Create new portfolio for authenticated user"""
    portfolio = PortfolioService.create_portfolio(
        db, current_user.id, request.name, request.initial_cash
    )
    return {
        "id": portfolio.id,
        "name": portfolio.name,
        "initial_cash": portfolio.initial_cash,
        "cash_balance": portfolio.cash_balance
    }


@router.get("/portfolio/{portfolio_id}/summary")
def get_portfolio_summary(
    portfolio_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get comprehensive portfolio summary"""
    # Verify ownership
    portfolio = db.query(Portfolio).filter(Portfolio.id == portfolio_id).first()
    if not portfolio or portfolio.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Portfolio not found")
    
    summary = PortfolioService.get_portfolio_summary(db, portfolio_id)
    return summary


@router.post("/portfolio/{portfolio_id}/trade")
def execute_trade(
    portfolio_id: int,
    request: TradeRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Execute a trade (BUY or SELL)"""
    # Verify ownership
    portfolio = db.query(Portfolio).filter(Portfolio.id == portfolio_id).first()
    if not portfolio or portfolio.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Portfolio not found")
    
    try:
        transaction_type = TransactionType[request.transaction_type.upper()]
    except KeyError:
        raise HTTPException(status_code=400, detail="Invalid transaction type. Use BUY or SELL")
    
    try:
        transaction = PortfolioService.execute_trade(
            db=db,
            portfolio_id=portfolio_id,
            symbol=request.symbol,
            transaction_type=transaction_type,
            quantity=request.quantity,
            price=request.price,
            fees=request.fees,
            notes=request.notes
        )
        
        return {
            "transaction_id": transaction.id,
            "symbol": request.symbol,
            "type": request.transaction_type,
            "quantity": request.quantity,
            "price": transaction.price,
            "total_amount": transaction.total_amount,
            "timestamp": transaction.transaction_date
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("Internal server error")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/portfolio/{portfolio_id}/positions")
def get_positions(
    portfolio_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all positions in portfolio"""
    # Verify ownership
    portfolio = db.query(Portfolio).filter(Portfolio.id == portfolio_id).first()
    if not portfolio or portfolio.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Portfolio not found")
    
    positions = db.query(Position).filter(Position.portfolio_id == portfolio_id).all()
    
    result = []
    for pos in positions:
        symbol = db.query(Symbol).filter(Symbol.id == pos.symbol_id).first()
        result.append({
            "symbol": symbol.symbol if symbol else "",
            "quantity": pos.quantity,
            "avg_cost_basis": pos.avg_cost_basis,
            "current_price": pos.current_price,
            "market_value": pos.market_value,
            "unrealized_pnl": pos.unrealized_pnl,
            "unrealized_pnl_percent": pos.unrealized_pnl_percent
        })
    
    return result


@router.get("/portfolio/{portfolio_id}/transactions")
def get_transaction_history(
    portfolio_id: int,
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get transaction history"""
    # Verify ownership
    portfolio = db.query(Portfolio).filter(Portfolio.id == portfolio_id).first()
    if not portfolio or portfolio.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Portfolio not found")
    
    transactions = db.query(Transaction).filter(
        Transaction.portfolio_id == portfolio_id
    ).order_by(Transaction.transaction_date.desc()).limit(limit).all()
    
    result = []
    for txn in transactions:
        symbol = db.query(Symbol).filter(Symbol.id == txn.symbol_id).first()
        result.append({
            "id": txn.id,
            "symbol": symbol.symbol if symbol else "",
            "type": txn.transaction_type.value,
            "quantity": txn.quantity,
            "price": txn.price,
            "total_amount": txn.total_amount,
            "fees": txn.fees,
            "realized_pnl": txn.realized_pnl,
            "notes": txn.notes,
            "date": txn.transaction_date
        })
    
    return result


# ============= FINNHUB INTEGRATION =============

@router.get("/quote/{symbol}/finnhub", response_model=QuoteResponse)
async def get_finnhub_quote(symbol: str, priority: str = Query('high', pattern='^(high|normal)$'), db: Session = Depends(get_db)):
    """
    Kept for old clients: answers with the SAME canonical quote as
    /quote/{symbol} (QuoteCacheService, one cache row per symbol). It used to
    read Finnhub directly, a separate provider chain that disagreed with the
    rest of the app. `priority` is accepted and ignored.
    """
    start_time = datetime.utcnow()
    try:
        q = await QuoteCacheService(db).get_quote(symbol.upper())
    except Exception:
        logger.exception("canonical quote failed")
        raise HTTPException(status_code=500, detail="Quote error")
    if not q or q.get('unavailable') or not q.get('price'):
        raise HTTPException(status_code=404, detail=f"Quote not found for {symbol}")
    return canonical_quote_response(symbol.upper(), q, start_time)


@router.get("/news/{symbol}/finnhub")
def get_finnhub_company_news(symbol: str, limit: int = Query(20, le=50), priority: str = Query('high', pattern='^(high|normal)$')):
    """Get company news from Finnhub with rate limiting"""
    try:
        news_data = FinnhubFetcher.get_company_news(symbol.upper(), priority=priority)
        
        articles = []
        for item in news_data[:limit]:
            articles.append({
                "title": item.get('headline', ''),
                "summary": item.get('summary', ''),
                "url": item.get('url', ''),
                "source": item.get('source', 'Finnhub'),
                "published_at": datetime.fromtimestamp(item.get('datetime', 0)).isoformat() if item.get('datetime') else datetime.utcnow().isoformat(),
                "thumbnail": item.get('image'),
                "related_tickers": item.get('related', '').split(',') if item.get('related') else [symbol.upper()],
                "sentiment": None
            })
        
        return articles
    except Exception as e:
        logger.exception("Finnhub news error")
        raise HTTPException(status_code=500, detail="Finnhub news error")


@router.get("/news/market/finnhub")
def get_finnhub_market_news(category: str = "general", limit: int = Query(20, le=50), priority: str = Query('high', pattern='^(high|normal)$')):
    """Get market news from Finnhub with rate limiting"""
    try:
        news_data = FinnhubFetcher.get_market_news(category, limit, priority=priority)
        
        articles = []
        for item in news_data:
            articles.append({
                "title": item.get('headline', ''),
                "summary": item.get('summary', ''),
                "url": item.get('url', ''),
                "source": item.get('source', 'Finnhub'),
                "published_at": datetime.fromtimestamp(item.get('datetime', 0)).isoformat() if item.get('datetime') else datetime.utcnow().isoformat(),
                "thumbnail": item.get('image'),
                "related_tickers": item.get('related', '').split(',') if item.get('related') else [],
                "sentiment": None
            })
        
        return articles
    except Exception as e:
        logger.exception("Finnhub market news error")
        raise HTTPException(status_code=500, detail="Finnhub market news error")


def _millions_to_units(value):
    """Finnhub profile2 values are in millions; convert to absolute units."""
    if value is None:
        return None
    try:
        return float(value) * 1_000_000
    except (TypeError, ValueError):
        return None


@router.get("/company/{symbol}/profile")
def get_company_profile(symbol: str, priority: str = Query('normal', pattern='^(high|normal)$')):
    """Get company profile from Finnhub with rate limiting"""
    sym = normalize_ticker(symbol)
    try:
        profile = FinnhubFetcher.get_company_profile(sym, priority=priority) or {}
        if not (profile.get('name') or profile.get('ticker')):
            # Finnhub returns {} for unknown tickers (also when rate-limited at
            # normal priority); confirm before answering 404.
            from app.services.ticker_validation import ticker_exists_upstream
            if not ticker_exists_upstream(sym):
                raise UnknownTickerError(sym)
        financials = FinnhubFetcher.get_basic_financials(sym) or {}

        return {
            "symbol": sym,
            "name": profile.get('name'),
            "logo": profile.get('logo'),
            "country": profile.get('country'),
            "currency": profile.get('currency'),
            "exchange": profile.get('exchange'),
            "industry": profile.get('finnhubIndustry'),
            "ipo_date": profile.get('ipo'),
            # Finnhub reports both in millions; return absolute USD / shares.
            "market_cap": _millions_to_units(profile.get('marketCapitalization')),
            "shares_outstanding": _millions_to_units(profile.get('shareOutstanding')),
            "website": profile.get('weburl'),
            "metrics": financials.get('metric', {})
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Company profile error")
        raise HTTPException(status_code=500, detail="Company profile error")


@router.get("/sentiment/{symbol}")
def get_market_sentiment(symbol: str):
    """Get social sentiment for a symbol from Finnhub"""
    try:
        sentiment_data = FinnhubFetcher.get_sentiment(symbol.upper())
        return sentiment_data
    except Exception as e:
        logger.exception("Sentiment error")
        raise HTTPException(status_code=500, detail="Sentiment error")


@router.get("/recommendations/{symbol}")
def get_recommendations(symbol: str, priority: str = Query('normal', pattern='^(high|normal)$')):
    """Get analyst recommendations from Finnhub with rate limiting"""
    try:
        recs = FinnhubFetcher.get_recommendation_trends(symbol.upper(), priority=priority)
        target = FinnhubFetcher.get_price_target(symbol.upper(), priority=priority)
        
        return {
            "recommendations": recs,
            "price_target": target
        }
    except Exception as e:
        logger.exception("Recommendations error")
        raise HTTPException(status_code=500, detail="Recommendations error")


@router.get("/api-stats")
def get_finnhub_api_stats():
    """Get Finnhub API usage statistics and rate limit info"""
    stats = get_api_stats()
    hit_pct = stats.get("hit_ratio_pct")
    return {
        "finnhub": {
            "rate_limit": {
                "max_calls_per_minute": stats['max_calls'],
                "remaining_calls": stats['remaining_calls'],
                "wait_time_seconds": round(stats['wait_time'], 2),
                "status": "available" if stats['remaining_calls'] > 0 else "rate_limited"
            },
            "cache": {
                "entries": stats['cache_size'],
                "hits": stats.get("cache_hits", 0),
                "misses": stats.get("cache_misses", 0),
                "hit_ratio_pct": hit_pct,
            },
            "recommendations": {
                "use_priority_high": "research and markets pages",
                "use_priority_normal": "dashboard and other pages",
                "cache_enabled": True
            }
        }
    }


def _alert_symbols_and_names(db: Session, user_id: Optional[int], max_symbols: int):
    """Blocking part of get_prediction_alerts: watchlist symbols (or defaults) + display names."""
    symbols: List[str] = []
    if user_id is not None:
        try:
            watch_items = (
                db.query(Watchlist, Symbol)
                .join(Symbol, Symbol.id == Watchlist.symbol_id)
                .filter(Watchlist.user_id == user_id)
                .order_by(Watchlist.created_at.desc())
                .limit(max_symbols)
                .all()
            )
            symbols = [s.symbol.upper() for _, s in watch_items if s and s.symbol]
        except Exception:
            symbols = []

    if not symbols:
        symbols = list(_DEFAULT_ALERT_SYMBOLS[:max_symbols])

    sym_upper = [s.upper().strip() for s in symbols if s]
    name_map: dict[str, Optional[str]] = {}
    if sym_upper:
        try:
            for row in db.query(Symbol).filter(Symbol.symbol.in_(sym_upper)).all():
                nm = (row.name or "").strip()
                name_map[row.symbol.upper()] = nm or None
        except Exception:
            pass
    return symbols, name_map


def _session_move_checked(q: dict, now: Optional[datetime] = None):
    """((change_percent, session_date, session_live) | None, reason, source).

    reason is None when a move is returned, else "unavailable", "undated" (no trade time, so its
    date would only be the wall clock), "older_session" or "non_finite". source is the quote's
    provider, for the skip log.

    Uses the app's own contract (canonical_quote.canonicalize: parses market_time, derives the
    quote's own regular session) and calendar (expected_session). A quote is only a move "today"
    when its session is the one in progress or the last completed one.
    """
    from datetime import date
    from app.services import canonical_quote as cq

    now = now or cq._now()
    c = cq.canonicalize(q, now)
    if not c or c.get("unavailable"):
        return None, "unavailable", None
    source = str(c.get("data_source") or q.get("data_source") or "unknown")
    regular = c.get("regular")
    if not isinstance(regular, dict) or c.get("session_source") == "fetch_time":
        return None, "undated", source
    try:
        session_date = date.fromisoformat(str(regular.get("session_date")))
        pct = float(c.get("change_percent"))
    except (TypeError, ValueError):
        return None, "non_finite", source
    if not math.isfinite(pct):
        return None, "non_finite", source
    expected, live = cq.expected_session(now)
    if session_date != expected:
        return None, "older_session", source
    return (pct, session_date.isoformat(), bool(live)), None, source


def _session_move(q: dict, now: Optional[datetime] = None):
    """(change_percent, session_date, session_live) or None; see _session_move_checked."""
    return _session_move_checked(q, now)[0]


_ALERT_SKIP_LOG_INTERVAL = 300.0
_alert_skip_last_log: Optional[float] = None


def _alert_skip_clock() -> float:  # patched in tests
    return time.monotonic()


def _log_undated_skips(undated: dict, older: int) -> None:
    """One INFO line (at most one per 5 minutes per process) when quotes were dropped because
    they cannot be dated to the current session. Counts only: no symbols, no values."""
    global _alert_skip_last_log
    total = sum(undated.values()) + older
    if total == 0:
        return
    now = _alert_skip_clock()
    if _alert_skip_last_log is not None and now - _alert_skip_last_log < _ALERT_SKIP_LOG_INTERVAL:
        return
    _alert_skip_last_log = now
    by_src = ", ".join(f"{k} {v}" for k, v in sorted(undated.items(), key=lambda kv: (-kv[1], kv[0]))) or "none"
    logger.info(
        "alerts: skipped %d quote(s) that cannot be dated to the current session (undated: %s; older_session: %d)",
        total, by_src, older,
    )


def _session_move_message(sym: str, pct: float, session_date: str, live: bool, now: Optional[datetime] = None) -> str:
    """"NVDA up 3.10% today (live quote)", or "... on Fri, Dec 4 (at the close)" when the
    session is over. True on its own: older clients show only this text."""
    from datetime import date
    from app.services import canonical_quote as cq, market_calendar as mc

    d = date.fromisoformat(session_date)
    today = mc._to_et(now or cq._now()).date()
    when = "today" if d == today else f"on {d.strftime('%a, %b')} {d.day}"
    tail = "(live quote)" if live else "(at the close)"
    return f"{sym} {'up' if pct > 0 else 'down'} {abs(pct):.2f}% {when} {tail}"


@router.get("/alerts/predictions", response_model=List[PredictionAlertResponse])
async def get_prediction_alerts(
    min_confidence: float = Query(0.65, ge=0.0, le=1.0),
    min_abs_return: float = Query(2.0, ge=0.0, le=100.0),
    max_symbols: int = Query(12, ge=1, le=30),
    current_user: Optional[User] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Alerts: ML predictions (kind="model") only when the model is promoted; otherwise the
    realised session move from QuoteCacheService (kind="session_move"). A session move is a
    fact, not a forecast: it carries change_percent and never a confidence or expected_return.

    Works without authentication by scanning a default liquid universe; signed-in users with
    a watchlist get those symbols first.
    """
    # Watchlist + symbol-name lookups are blocking: run them in a worker thread.
    symbols, name_map = await asyncio.to_thread(
        _alert_symbols_and_names, db, current_user.id if current_user else None, max_symbols
    )

    cache = QuoteCacheService(db)
    alerts: List[PredictionAlertResponse] = []
    min_pulse_pct = 0.55
    undated_by_source: dict = {}
    older_session = 0

    for sym in symbols:
        sym_u = sym.upper().strip()
        had_ml = False

        # ML alerts only from a model that passed its promotion gates; an
        # unvalidated model must not be presented as a "high severity" signal.
        payload = None
        if ml_model_promoted():
            # Run blocking HTTP call in thread pool to avoid blocking the event loop
            payload = await asyncio.get_running_loop().run_in_executor(
                None, partial(fetch_stock_prediction_payload, sym_u, horizons=[1, 7, 30])
            )
        if payload:
            for p in payload.get("predictions", []) or []:
                try:
                    direction = str(p.get("direction", "")).upper()
                    expected_return = float(p.get("expected_return", 0.0))
                    confidence = float(p.get("confidence", 0.0))
                except Exception:
                    continue

                if confidence < min_confidence or abs(expected_return) < min_abs_return:
                    continue

                if confidence >= 0.8 and abs(expected_return) >= 4:
                    severity = "high"
                elif confidence >= 0.7 and abs(expected_return) >= 3:
                    severity = "medium"
                else:
                    severity = "low"

                tf = str(p.get("timeframe", "N/A"))
                movement = (
                    "rise" if direction == "UP" else "fall" if direction == "DOWN" else "move"
                )
                alerts.append(
                    PredictionAlertResponse(
                        symbol=sym_u,
                        timeframe=tf,
                        direction=direction,
                        kind="model",
                        expected_return=expected_return,
                        confidence=confidence,
                        severity=severity,
                        message=f"{sym_u} may {movement} ({expected_return:+.2f}%) on {tf} horizon (model)",
                        name=name_map.get(sym_u),
                    )
                )
                had_ml = True

        if had_ml:
            continue

        try:
            q = await cache.get_quote(sym_u, force_refresh=False)
            if q.get("unavailable"):
                continue
            move, reason, source = _session_move_checked(q)
            if move is None:
                if reason == "undated":
                    undated_by_source[source] = undated_by_source.get(source, 0) + 1
                elif reason == "older_session":
                    older_session += 1
                continue
            pct, session_date, session_live = move
            if abs(pct) < min_pulse_pct:
                continue
            direction = "UP" if pct > 0 else "DOWN"
            if abs(pct) >= 3.0:
                severity = "high"
            elif abs(pct) >= 1.8:
                severity = "medium"
            else:
                severity = "low"
            alerts.append(
                PredictionAlertResponse(
                    symbol=sym_u,
                    timeframe="1d",
                    direction=direction,
                    kind="session_move",
                    change_percent=round(pct, 2),
                    session_date=session_date,
                    session_live=session_live,
                    severity=severity,
                    message=_session_move_message(sym_u, pct, session_date, session_live),
                    name=name_map.get(sym_u),
                )
            )
        except Exception:
            continue

    _log_undated_skips(undated_by_source, older_session)
    alerts.sort(
        key=lambda a: (
            a.severity == "high",
            a.confidence or 0.0,
            abs(a.expected_return if a.expected_return is not None else (a.change_percent or 0.0)),
        ),
        reverse=True,
    )
    return alerts[:20]
