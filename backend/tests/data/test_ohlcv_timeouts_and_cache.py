"""Regression tests: OHLCV per-symbol timeout, provider timeouts, yfinance cache coverage.

Offline only: providers and yfinance are mocked.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from data.config import FreeDataConfig
from data.ingestion.ohlcv import OHLCVIngestion
from data.providers.ohlcv.yfinance_provider import YFinanceProvider
from data.providers.outcome import FetchResult, FetchStatus


def _bars(start: str, end: str, symbol: str = "AAPL") -> pd.DataFrame:
    dates = pd.bdate_range(start, end)
    n = len(dates)
    close = np.linspace(100, 110, n)
    return pd.DataFrame({
        "symbol": symbol, "date": dates, "open": close, "high": close * 1.01,
        "low": close * 0.99, "close": close, "volume": np.full(n, 1e6), "source": "yfinance",
    })


# ---------------------------------------------------------------------------
# Bug 3: per-symbol timeout must actually abandon a hung provider
# ---------------------------------------------------------------------------

def test_symbol_timeout_abandons_hung_provider(free_data_config: FreeDataConfig):
    free_data_config.ohlcv_symbol_timeout = 0.3
    ingestion = OHLCVIngestion(free_data_config)

    release = threading.Event()
    hung = MagicMock()
    hung.name = "hung"
    hung.fetch_daily_bars.side_effect = lambda *a, **k: (release.wait(10), pd.DataFrame())[1]
    ingestion.providers = [hung]

    t0 = time.monotonic()
    try:
        result = ingestion.fetch_symbol("AAPL", "2022-01-01", "2022-12-31")
        elapsed = time.monotonic() - t0
    finally:
        release.set()
    assert result.empty
    # Before the fix the executor context manager waited the full 10 s.
    assert elapsed < 2.0, f"fetch_symbol blocked for {elapsed:.1f}s on a hung provider"


def test_symbol_timeout_does_not_block_batch(free_data_config: FreeDataConfig):
    free_data_config.ohlcv_symbol_timeout = 0.3
    ingestion = OHLCVIngestion(free_data_config)
    release = threading.Event()

    def fetch(symbol, start, end):
        if symbol == "HUNG":
            release.wait(10)
            return pd.DataFrame()
        return _bars("2022-01-03", "2022-01-31", symbol)

    prov = MagicMock()
    prov.name = "p"
    prov.fetch_daily_bars.side_effect = fetch
    ingestion.providers = [prov]
    t0 = time.monotonic()
    try:
        df = ingestion.fetch_batch(["HUNG", "MSFT"], "2022-01-01", "2022-01-31")
    finally:
        release.set()
    assert time.monotonic() - t0 < 3.0
    assert set(df["symbol"]) == {"MSFT"}


def test_provider_errors_still_propagate_to_fallback(free_data_config: FreeDataConfig):
    ingestion = OHLCVIngestion(free_data_config)
    bad = MagicMock(); bad.name = "bad"
    bad.fetch_daily_bars.side_effect = RuntimeError("boom")
    good = MagicMock(); good.name = "good"
    good.fetch_daily_bars.return_value = _bars("2022-01-03", "2022-01-31")
    ingestion.providers = [bad, good]
    assert not ingestion.fetch_symbol("AAPL", "2022-01-01", "2022-01-31").empty


def test_config_timeouts_are_wired(free_data_config: FreeDataConfig):
    from data.ingestion.news import NewsIngestion
    from data.ingestion.sec import SECIngestion

    free_data_config.ohlcv_yfinance_timeout = 12.5
    free_data_config.ohlcv_stooq_timeout = 3.5
    free_data_config.sec_request_timeout = 7.0
    free_data_config.gdelt_request_timeout = 9.0

    providers = {p.name: p for p in OHLCVIngestion(free_data_config).providers}
    assert providers["yfinance"].timeout == 12.5
    assert providers["stooq"].timeout == 3.5
    assert SECIngestion(free_data_config).provider.request_timeout == 7.0
    gdelt = [p for p in NewsIngestion(free_data_config).providers if p.name == "gdelt"][0]
    assert gdelt.request_timeout == 9.0


def test_yfinance_download_gets_timeout(tmp_path: Path):
    prov = YFinanceProvider(raw_dir=None, timeout=11.0)
    fake = MagicMock()
    fake.download.return_value = pd.DataFrame({"Close": [1.0]}, index=pd.DatetimeIndex(["2022-01-03"], name="Date"))
    with patch.dict("sys.modules", {"yfinance": fake}):
        prov._download_with_retry("AAPL", "2022-01-01", "2022-01-31")
    assert fake.download.call_args.kwargs["timeout"] == 11.0


def test_sec_request_uses_configured_timeout():
    from data.providers.sec.edgar import SECEdgarProvider

    prov = SECEdgarProvider(rate_limit_delay=0.0, max_retries=1, request_timeout=4.0)
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"ok": True}
    with patch("data.providers.sec.edgar.requests.get", return_value=resp) as get:
        assert prov._get_json("https://example.invalid/x") == {"ok": True}
    assert get.call_args.kwargs["timeout"] == 4.0


# ---------------------------------------------------------------------------
# Backoff nit: no sleep after the last attempt
# ---------------------------------------------------------------------------

def test_yfinance_no_sleep_after_last_attempt():
    prov = YFinanceProvider(raw_dir=None)
    fake = MagicMock()
    fake.download.return_value = pd.DataFrame()
    with patch.dict("sys.modules", {"yfinance": fake}), \
         patch("data.providers.ohlcv.yfinance_provider.time.sleep") as sleep:
        assert prov._download_with_retry("AAPL", "2022-01-01", "2022-01-31") is None
    assert fake.download.call_count == YFinanceProvider.MAX_ATTEMPTS
    assert sleep.call_count == YFinanceProvider.MAX_ATTEMPTS - 1
    delays = [c.args[0] for c in sleep.call_args_list]
    assert 2 <= delays[0] < 3 and 4 <= delays[1] < 5


# ---------------------------------------------------------------------------
# Bug 4: cache must reach both ends of the requested range
# ---------------------------------------------------------------------------

def _write_cache(tmp_path: Path, df: pd.DataFrame) -> YFinanceProvider:
    prov = YFinanceProvider(raw_dir=str(tmp_path))
    prov._cache(df, "AAPL")
    return prov


def test_cache_accepted_when_it_covers_range(tmp_path: Path):
    prov = _write_cache(tmp_path, _bars("2022-01-03", "2022-12-30"))
    got = prov._load_cache("AAPL", "2022-01-01", "2022-12-31")
    assert got is not None and got["date"].max() == pd.Timestamp("2022-12-30")


def test_cache_rejected_when_it_stops_short_of_end(tmp_path: Path):
    # Dense through mid-December: >90% of business days, but stale at the end.
    prov = _write_cache(tmp_path, _bars("2022-01-03", "2022-12-09"))
    assert len(pd.bdate_range("2022-01-03", "2022-12-09")) >= 0.9 * len(pd.bdate_range("2022-01-01", "2022-12-31"))
    assert prov._load_cache("AAPL", "2022-01-01", "2022-12-31") is None


def test_cache_rejected_when_it_starts_late(tmp_path: Path):
    prov = _write_cache(tmp_path, _bars("2022-01-24", "2022-12-30"))
    assert prov._load_cache("AAPL", "2022-01-01", "2022-12-31") is None


def test_cache_with_empty_end_date_uses_today(tmp_path: Path):
    today = pd.Timestamp.now().normalize()
    start = (today - pd.offsets.BDay(60)).strftime("%Y-%m-%d")
    # Stale: ends 15 business days ago
    stale_end = (today - pd.offsets.BDay(15)).strftime("%Y-%m-%d")
    prov = _write_cache(tmp_path, _bars(start, stale_end))
    assert prov._load_cache("AAPL", start, "") is None
    # Fresh: ends today
    prov = _write_cache(tmp_path, _bars(start, today.strftime("%Y-%m-%d")))
    assert prov._load_cache("AAPL", start, "") is not None


def test_stale_cache_triggers_download(tmp_path: Path):
    prov = _write_cache(tmp_path, _bars("2022-01-03", "2022-12-09"))
    fresh = _bars("2022-01-03", "2022-12-30")
    downloaded = FetchResult(FetchStatus.DATA, "yfinance", "AAPL", bars=fresh.set_index("date"),
                             price_basis="adjusted")
    with patch.object(prov, "_download", return_value=downloaded) as dl, \
         patch.object(YFinanceProvider, "_normalise", return_value=fresh):
        out = prov.fetch_daily_bars("AAPL", "2022-01-01", "2022-12-31")
    dl.assert_called_once()
    assert out["date"].max() == pd.Timestamp("2022-12-30")
