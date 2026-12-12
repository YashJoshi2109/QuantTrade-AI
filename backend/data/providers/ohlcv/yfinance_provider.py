"""Yahoo Finance OHLCV provider (fallback when Stooq is unavailable)."""
from __future__ import annotations

import logging
import random
import time
from pathlib import Path
from typing import Optional

import pandas as pd

from data.providers.base import OHLCVProvider
from data.providers.outcome import FetchResult, FetchStatus

log = logging.getLogger(__name__)

_KEEP_COLS = ["symbol", "date", "open", "high", "low", "close", "volume", "source"]


class YFinanceProvider(OHLCVProvider):
    """Download adjusted daily bars via yfinance.

    Checks raw_dir cache before hitting the network.  If a cached parquet
    for the symbol already covers the requested date range (reaches within
    a few business days of both ends, and has no large gaps), returns it
    immediately (no network call).  Otherwise downloads with up to 3
    attempts, each with a ``timeout``-second request timeout, and
    exponential backoff between attempts (2s, 4s, each + up to 1s jitter;
    no sleep after the last attempt).

    Caches normalised data to ``raw_dir/<SYMBOL>_yf.parquet``.
    """

    name = "yfinance"
    # yf.download(auto_adjust=True): split- and dividend-adjusted, not raw.
    price_basis = "adjusted"

    # Business-day slack allowed between the cache edges and the requested
    # range (holidays, today's bar not yet published).
    CACHE_EDGE_TOLERANCE_BDAYS = 3
    MAX_ATTEMPTS = 3

    def __init__(self, raw_dir: Optional[str] = None, timeout: float = 60.0) -> None:
        self.raw_dir = Path(raw_dir) if raw_dir else None
        self.timeout = timeout

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def fetch_daily_bars(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame:
        """Return normalised OHLCV DataFrame; serves from cache when available.

        An empty frame does not mean the symbol does not exist; call
        ``fetch_daily_bars_result`` for the reason.
        """
        return self.fetch_daily_bars_result(symbol, start_date, end_date).bars

    def fetch_daily_bars_result(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
    ) -> FetchResult:
        """Fetch with an explicit outcome.

        yfinance reports an unknown symbol, a delisted symbol, a throttled
        client and several network faults the same way: an empty frame. So an
        empty frame is EMPTY_200 (unresolved, retryable) and this provider
        never returns NOT_FOUND.
        """
        # Cache-read: skip network if cached parquet covers the requested range
        if self.raw_dir is not None:
            cached = self._load_cache(symbol, start_date, end_date)
            if cached is not None:
                log.debug("yfinance %s: served from cache (%d rows)", symbol, len(cached))
                return self._result(FetchStatus.DATA, symbol, bars=cached, detail="served from cache")

        res = self._download(symbol, start_date, end_date)
        if not res.has_data:
            log.warning("yfinance %s: %s (%s)", symbol, res.status.value, res.detail)
            return res

        df = self._normalise(res.bars, symbol)
        if df.empty:
            return self._result(FetchStatus.ERROR, symbol, detail="response had no date column")

        if self.raw_dir is not None:
            self._cache(df, symbol)

        return self._result(FetchStatus.DATA, symbol, bars=df.reset_index(drop=True))

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _load_cache(self, symbol: str, start_date: str, end_date: str) -> Optional[pd.DataFrame]:
        """Return cached DataFrame if it covers [start_date, end_date], else None."""
        cache_path = self.raw_dir / f"{symbol.upper()}_yf.parquet"
        if not cache_path.exists():
            return None
        try:
            df = pd.read_parquet(cache_path)
            if df.empty:
                return None
            df["date"] = pd.to_datetime(df["date"])
            start = pd.Timestamp(start_date).normalize()
            end = pd.Timestamp(end_date).normalize() if end_date else pd.Timestamp.now().normalize()
            filtered = df[(df["date"] >= start) & (df["date"] <= end)].reset_index(drop=True)
            if len(filtered) == 0:
                return None
            if not self._cache_covers(filtered["date"], start, end):
                return None
            return filtered
        except Exception as e:
            log.warning("yfinance %s: cache read failed (%s), re-fetching", symbol, e)
        return None

    @classmethod
    def _cache_covers(cls, dates: pd.Series, start: pd.Timestamp, end: pd.Timestamp) -> bool:
        """True if *dates* reach both ends of [start, end] and cover >=90% of it.

        A cache that is dense but stops weeks before *end* (or starts late)
        is rejected, so a stale cache cannot silently truncate the series.
        """
        bdays = pd.bdate_range(start, end)
        if len(bdays) == 0:
            return False
        tol = cls.CACHE_EDGE_TOLERANCE_BDAYS
        first_needed = bdays[min(tol, len(bdays) - 1)]
        last_needed = bdays[max(len(bdays) - 1 - tol, 0)]
        if dates.min() > first_needed or dates.max() < last_needed:
            return False
        return len(dates) >= len(bdays) * 0.9

    def _download_with_retry(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
    ) -> Optional[pd.DataFrame]:
        """Legacy shape: the frame, or None. It cannot say why; use ``_download``."""
        res = self._download(symbol, start_date, end_date)
        return res.bars if res.has_data else None

    def _result(self, status: FetchStatus, symbol: str, **kw) -> FetchResult:
        return FetchResult(status, self.name, symbol, price_basis=self.price_basis, **kw)

    @staticmethod
    def _is_rate_limit(exc: Exception) -> bool:
        text = f"{type(exc).__name__} {exc}".lower()
        return "ratelimit" in text or "too many requests" in text or "429" in text

    def _download(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
    ) -> FetchResult:
        """Call yfinance.download with up to 3 attempts and exponential backoff."""
        try:
            import yfinance as yf  # type: ignore
        except ImportError:
            log.error("yfinance not installed; pip install yfinance")
            return self._result(FetchStatus.ERROR, symbol, detail="yfinance not installed")

        last = self._result(FetchStatus.ERROR, symbol, detail="no attempt made")
        for attempt in range(self.MAX_ATTEMPTS):
            try:
                df = yf.download(
                    symbol,
                    start=start_date,
                    end=end_date or None,
                    auto_adjust=True,
                    progress=False,
                    timeout=self.timeout,
                )
                if df is not None and not df.empty:
                    log.debug("yfinance %s: downloaded on attempt %d", symbol, attempt + 1)
                    return self._result(FetchStatus.DATA, symbol, bars=df)
                log.warning("yfinance %s: empty response on attempt %d", symbol, attempt + 1)
                last = self._result(FetchStatus.EMPTY_200, symbol,
                                    detail="empty frame; yfinance does not say why")
            except Exception as e:
                log.warning("yfinance %s attempt %d: %s", symbol, attempt + 1, e)
                status = FetchStatus.RATE_LIMITED if self._is_rate_limit(e) else FetchStatus.ERROR
                last = self._result(status, symbol, detail=f"{type(e).__name__}: {e}")
            if attempt < self.MAX_ATTEMPTS - 1:
                # Exponential backoff with jitter: 2s, 4s (+ up to 1s each)
                time.sleep(2 ** (attempt + 1) + random.uniform(0, 1))
        return last

    @staticmethod
    def _normalise(df: pd.DataFrame, symbol: str) -> pd.DataFrame:
        """Flatten multi-level columns from yfinance and rename to canonical schema."""
        df = df.copy()

        # yfinance ≥ 0.2 returns MultiIndex columns: (Price, Ticker)
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [col[0].lower().strip() for col in df.columns]
        else:
            df.columns = [c.lower().strip() for c in df.columns]

        # Reset DatetimeIndex → date column
        if df.index.name in ("Date", "Datetime", "date"):
            df = df.reset_index()
            df = df.rename(columns={df.columns[0]: "date"})

        col_map = {
            "open": "open",
            "high": "high",
            "low": "low",
            "close": "close",
            "adj close": "close",
            "volume": "volume",
        }
        df = df.rename(columns={c: col_map[c] for c in list(df.columns) if c in col_map})

        if "date" not in df.columns:
            log.warning("yfinance %s: 'date' column missing; columns=%s", symbol, list(df.columns))
            return pd.DataFrame()

        df["date"] = pd.to_datetime(df["date"])
        df["symbol"] = symbol.upper()
        df["source"] = "yfinance"

        # Fill missing required columns
        for col in _KEEP_COLS:
            if col not in df.columns:
                df[col] = float("nan")

        return df[_KEEP_COLS]

    def _cache(self, df: pd.DataFrame, symbol: str) -> None:
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        cache_path = self.raw_dir / f"{symbol.upper()}_yf.parquet"
        df.to_parquet(cache_path, index=False)
        log.debug("yfinance %s: cached to %s", symbol, cache_path)
