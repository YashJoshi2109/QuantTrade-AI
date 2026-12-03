"""Stooq free OHLCV provider."""
from __future__ import annotations

import logging
import time
from io import StringIO
from pathlib import Path
from typing import Optional

import pandas as pd
import requests

from data.providers.base import OHLCVProvider
from data.providers.outcome import FetchResult, FetchStatus

log = logging.getLogger(__name__)

_REQUIRED_COLUMNS = {"symbol", "date", "open", "high", "low", "close", "volume", "source"}


class StooqProvider(OHLCVProvider):
    """Download daily bars from Stooq free CSV endpoint.

    Uses direct Stooq CSV download with up to 3 retry attempts and
    exponential backoff.  pandas_datareader is intentionally NOT used —
    it has no configurable timeout and can hang for many minutes.
    """

    name = "stooq"
    # Not verified to be unadjusted (Stooq history is believed to be adjusted
    # for splits and dividends). Until that is checked it must not be written
    # to the raw price store or fingerprinted.
    price_basis = "unknown"

    def __init__(self, raw_dir: Optional[str] = None, timeout: float = 5.0) -> None:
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
        """Return normalised OHLCV DataFrame for *symbol* in [start_date, end_date].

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
        """Fetch with an explicit outcome: data, empty-200, not-found, rate-limited or error."""
        res = self._download(symbol)
        if not res.has_data:
            log.warning("stooq %s: %s (%s)", symbol, res.status.value, res.detail)
            return res

        df = self._normalise(res.bars, symbol)
        if df.empty:
            return self._result(FetchStatus.ERROR, symbol, http_status=res.http_status,
                                detail="response had no date column")
        in_range = self._filter_dates(df, start_date, end_date)
        if in_range.empty:
            return self._result(
                FetchStatus.EMPTY_200, symbol, http_status=res.http_status,
                detail=(f"vendor series has {len(df)} bars ({df['date'].min().date()} to "
                        f"{df['date'].max().date()}), none in {start_date}..{end_date}"),
            )

        if self.raw_dir is not None:
            self._cache(in_range, symbol)

        return self._result(FetchStatus.DATA, symbol, bars=in_range.reset_index(drop=True),
                            http_status=res.http_status)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _result(self, status: FetchStatus, symbol: str, **kw) -> FetchResult:
        return FetchResult(status, self.name, symbol, price_basis=self.price_basis, **kw)

    def _fetch_with_retry(self, symbol: str) -> Optional[pd.DataFrame]:
        """Legacy shape: the frame, an empty frame, or None after errors.

        It cannot say why a frame is empty; use ``_download`` or
        ``fetch_daily_bars_result``.
        """
        res = self._download(symbol)
        if res.has_data:
            return res.bars
        return pd.DataFrame() if res.status is FetchStatus.EMPTY_200 else None

    def _download(self, symbol: str) -> FetchResult:
        """Direct Stooq CSV download — 3 attempts, exponential backoff.

        pandas_datareader intentionally omitted: it has no configurable
        timeout and causes multi-minute hangs when stooq.com is unreachable.

        Stooq answers HTTP 200 in three situations that must not be confused:
        a real CSV, the text "No data" (unknown symbol, dropped symbol or a
        gap: it does not say which), and "Exceeded the daily hits limit"
        (throttled). Only an HTTP 404 is treated as not-found.
        """
        url = f"https://stooq.com/q/d/l/?s={symbol.lower()}.us&i=d"
        last = self._result(FetchStatus.ERROR, symbol, detail="no attempt made")
        for attempt in range(3):
            try:
                resp = requests.get(url, timeout=self.timeout)
                code = getattr(resp, "status_code", None)
                if code == 404:
                    return self._result(FetchStatus.NOT_FOUND, symbol, http_status=404,
                                        detail="vendor returned HTTP 404 for the symbol")
                if code == 429:
                    last = self._result(FetchStatus.RATE_LIMITED, symbol, http_status=429, detail="HTTP 429")
                    log.warning("stooq %s attempt %d: rate limited (HTTP 429)", symbol, attempt + 1)
                    time.sleep(2 ** attempt)
                    continue
                resp.raise_for_status()
                text = resp.text or ""
                lowered = text.lower()
                if "exceeded the daily hits limit" in lowered:
                    return self._result(FetchStatus.RATE_LIMITED, symbol, http_status=code,
                                        detail="HTTP 200 with the vendor's daily-hits-limit message")
                if not text.strip() or "no data" in lowered:
                    log.warning("stooq %s: empty response on attempt %d", symbol, attempt + 1)
                    return self._result(FetchStatus.EMPTY_200, symbol, http_status=code,
                                        detail="HTTP 200 with no bars; the vendor does not say why")
                df = pd.read_csv(StringIO(text))
                if df.empty:
                    log.warning("stooq %s: empty response on attempt %d", symbol, attempt + 1)
                    return self._result(FetchStatus.EMPTY_200, symbol, http_status=code,
                                        detail="HTTP 200 with a header and no rows")
                log.debug("stooq %s: loaded via CSV on attempt %d", symbol, attempt + 1)
                return self._result(FetchStatus.DATA, symbol, bars=df, http_status=code)
            except Exception as e:
                log.warning("stooq %s attempt %d: %s", symbol, attempt + 1, e)
                last = self._result(FetchStatus.ERROR, symbol, detail=f"{type(e).__name__}: {e}")
                time.sleep(2 ** attempt)
        return last

    @staticmethod
    def _normalise(df: pd.DataFrame, symbol: str) -> pd.DataFrame:
        """Rename columns to canonical schema and add symbol/source fields."""
        df = df.copy()
        df.columns = [c.lower().strip() for c in df.columns]

        # Handle multi-level index from pandas_datareader
        if hasattr(df.index, "name") and df.index.name in ("Date", "date"):
            df = df.reset_index()

        col_map = {
            "date": "date",
            "open": "open",
            "high": "high",
            "low": "low",
            "close": "close",
            "volume": "volume",
            "vol": "volume",
        }
        df = df.rename(columns={c: col_map[c] for c in df.columns if c in col_map})

        if "date" not in df.columns:
            log.warning("stooq: 'date' column missing after normalisation; columns=%s", list(df.columns))
            return pd.DataFrame()

        df["date"] = pd.to_datetime(df["date"])
        df["symbol"] = symbol.upper()
        df["source"] = "stooq"

        keep = ["symbol", "date", "open", "high", "low", "close", "volume", "source"]
        available = [c for c in keep if c in df.columns]
        df = df[available]

        # Fill any missing required columns with NaN
        for col in keep:
            if col not in df.columns:
                df[col] = float("nan")

        return df[keep]

    @staticmethod
    def _filter_dates(df: pd.DataFrame, start_date: str, end_date: str) -> pd.DataFrame:
        if df.empty:
            return df
        start = pd.Timestamp(start_date)
        end = pd.Timestamp(end_date)
        return df[(df["date"] >= start) & (df["date"] <= end)]

    def _cache(self, df: pd.DataFrame, symbol: str) -> None:
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        cache_path = self.raw_dir / f"{symbol.upper()}_raw.csv"
        df.to_csv(cache_path, index=False)
        log.debug("stooq %s: cached to %s", symbol, cache_path)
