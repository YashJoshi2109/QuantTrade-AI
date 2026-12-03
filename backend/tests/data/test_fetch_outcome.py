"""Fetch outcomes: HTTP 200 with no bars is never proof a security does not exist."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest
import requests

from data.config import FreeDataConfig
from data.ingestion.ohlcv import OHLCVIngestion
from data.providers.base import OHLCVProvider
from data.providers.ohlcv import stooq as stooq_mod
from data.providers.ohlcv import yfinance_provider as yf_mod
from data.providers.ohlcv.stooq import StooqProvider
from data.providers.ohlcv.yfinance_provider import YFinanceProvider
from data.providers.outcome import FetchResult, FetchStatus, combine_results

CSV = (
    "Date,Open,High,Low,Close,Volume\n"
    "2022-01-03,10,11,9,10.5,1000\n"
    "2022-01-04,10.5,12,10,11.5,1200\n"
)


class _Resp:
    def __init__(self, status_code: int = 200, text: str = "") -> None:
        self.status_code = status_code
        self.text = text

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


@pytest.fixture
def stooq_http(monkeypatch):
    """Replace requests.get in the Stooq module with a scripted fake; no sleeping."""
    calls = []

    def install(*responses):
        queue = list(responses)

        def fake_get(url, timeout=None):
            calls.append(url)
            item = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(item, Exception):
                raise item
            return item

        monkeypatch.setattr(stooq_mod.requests, "get", fake_get)
        return calls

    monkeypatch.setattr(stooq_mod.time, "sleep", lambda s: None)
    return install


def _frame(symbol: str = "AAPL") -> pd.DataFrame:
    return pd.DataFrame({
        "symbol": symbol, "date": pd.to_datetime(["2022-01-03", "2022-01-04"]),
        "open": [10.0, 10.5], "high": [11.0, 12.0], "low": [9.0, 10.0], "close": [10.5, 11.5],
        "volume": [1000.0, 1200.0], "source": "test",
    })


# ---------------------------------------------------------------------------
# FetchResult model
# ---------------------------------------------------------------------------

def test_only_empty_rate_limited_and_error_are_retryable():
    by_status = {s: FetchResult(s, "p", "X") for s in FetchStatus if s is not FetchStatus.DATA}
    assert by_status[FetchStatus.EMPTY_200].retryable and by_status[FetchStatus.EMPTY_200].unresolved
    assert by_status[FetchStatus.RATE_LIMITED].retryable
    assert by_status[FetchStatus.ERROR].retryable
    assert not by_status[FetchStatus.NOT_FOUND].retryable


def test_empty_200_is_not_a_confirmed_absence():
    empty = FetchResult(FetchStatus.EMPTY_200, "p", "X")
    not_found = FetchResult(FetchStatus.NOT_FOUND, "p", "X", http_status=404)
    assert not empty.confirmed_absent_at_vendor
    assert not_found.confirmed_absent_at_vendor
    assert empty.status != not_found.status


def test_data_requires_bars_and_other_statuses_carry_none():
    with pytest.raises(ValueError):
        FetchResult(FetchStatus.DATA, "p", "X")
    with pytest.raises(ValueError):
        FetchResult(FetchStatus.EMPTY_200, "p", "X", bars=_frame())


def test_combine_not_found_only_when_every_provider_says_so():
    nf = FetchResult(FetchStatus.NOT_FOUND, "a", "X")
    empty = FetchResult(FetchStatus.EMPTY_200, "b", "X")
    limited = FetchResult(FetchStatus.RATE_LIMITED, "c", "X")
    err = FetchResult(FetchStatus.ERROR, "d", "X")
    assert combine_results("X", [nf, nf]).status is FetchStatus.NOT_FOUND
    assert combine_results("X", [nf, empty]).status is FetchStatus.EMPTY_200
    assert combine_results("X", [nf, err]).status is FetchStatus.ERROR
    assert combine_results("X", [empty, err, limited]).status is FetchStatus.RATE_LIMITED
    assert combine_results("X", []).status is FetchStatus.ERROR
    data = FetchResult(FetchStatus.DATA, "e", "X", bars=_frame("X"))
    assert combine_results("X", [nf, data]) is data


# ---------------------------------------------------------------------------
# Stooq
# ---------------------------------------------------------------------------

def test_stooq_csv_is_data(stooq_http):
    stooq_http(_Resp(200, CSV))
    res = StooqProvider().fetch_daily_bars_result("AAPL", "2022-01-01", "2022-12-31")
    assert res.status is FetchStatus.DATA
    assert len(res.bars) == 2 and res.http_status == 200
    assert list(res.bars["close"]) == [10.5, 11.5]


def test_stooq_no_data_body_is_empty_200_not_not_found(stooq_http):
    calls = stooq_http(_Resp(200, "No data"))
    res = StooqProvider().fetch_daily_bars_result("ZZZZ", "2022-01-01", "2022-12-31")
    assert res.status is FetchStatus.EMPTY_200
    assert res.retryable and not res.confirmed_absent_at_vendor
    assert res.http_status == 200 and res.bars.empty
    assert len(calls) == 1


def test_stooq_blank_and_header_only_bodies_are_empty_200(stooq_http):
    stooq_http(_Resp(200, ""))
    assert StooqProvider().fetch_daily_bars_result("A", "2022-01-01", "2022-12-31").status is FetchStatus.EMPTY_200
    stooq_http(_Resp(200, "Date,Open,High,Low,Close,Volume\n"))
    assert StooqProvider().fetch_daily_bars_result("A", "2022-01-01", "2022-12-31").status is FetchStatus.EMPTY_200


def test_stooq_daily_hits_limit_is_rate_limited_not_empty(stooq_http):
    stooq_http(_Resp(200, "Exceeded the daily hits limit"))
    res = StooqProvider().fetch_daily_bars_result("AAPL", "2022-01-01", "2022-12-31")
    assert res.status is FetchStatus.RATE_LIMITED
    assert res.retryable and not res.confirmed_absent_at_vendor


def test_stooq_404_is_not_found_without_retry(stooq_http):
    calls = stooq_http(_Resp(404, "not found"))
    res = StooqProvider().fetch_daily_bars_result("ZZZZ", "2022-01-01", "2022-12-31")
    assert res.status is FetchStatus.NOT_FOUND
    assert res.confirmed_absent_at_vendor and not res.retryable
    assert len(calls) == 1


def test_stooq_429_is_rate_limited_after_retries(stooq_http):
    calls = stooq_http(_Resp(429, "slow down"))
    res = StooqProvider().fetch_daily_bars_result("AAPL", "2022-01-01", "2022-12-31")
    assert res.status is FetchStatus.RATE_LIMITED and res.http_status == 429
    assert len(calls) == 3


def test_stooq_recovers_after_a_throttled_attempt(stooq_http):
    stooq_http(_Resp(429, ""), _Resp(200, CSV))
    assert StooqProvider().fetch_daily_bars_result("AAPL", "2022-01-01", "2022-12-31").status is FetchStatus.DATA


def test_stooq_transport_failure_and_500_are_errors(stooq_http):
    stooq_http(requests.ConnectionError("dns"))
    res = StooqProvider().fetch_daily_bars_result("AAPL", "2022-01-01", "2022-12-31")
    assert res.status is FetchStatus.ERROR and "ConnectionError" in res.detail
    stooq_http(_Resp(500, "boom"))
    assert StooqProvider().fetch_daily_bars_result("AAPL", "2022-01-01", "2022-12-31").status is FetchStatus.ERROR


def test_stooq_series_with_no_bars_in_range_is_unresolved(stooq_http):
    stooq_http(_Resp(200, CSV))
    res = StooqProvider().fetch_daily_bars_result("AAPL", "2023-01-01", "2023-12-31")
    assert res.status is FetchStatus.EMPTY_200
    assert "2 bars" in res.detail and "2022-01-03" in res.detail


def test_stooq_legacy_frame_api_still_returns_frames(stooq_http):
    stooq_http(_Resp(200, CSV))
    assert len(StooqProvider().fetch_daily_bars("AAPL", "2022-01-01", "2022-12-31")) == 2
    stooq_http(_Resp(200, "No data"))
    assert StooqProvider().fetch_daily_bars("AAPL", "2022-01-01", "2022-12-31").empty


# ---------------------------------------------------------------------------
# yfinance
# ---------------------------------------------------------------------------

@pytest.fixture
def fake_yf(monkeypatch):
    def install(download):
        mod = types.ModuleType("yfinance")
        mod.download = download
        monkeypatch.setitem(sys.modules, "yfinance", mod)

    monkeypatch.setattr(yf_mod.time, "sleep", lambda s: None)
    return install


def test_yfinance_empty_frame_is_empty_200_never_not_found(fake_yf):
    fake_yf(lambda *a, **k: pd.DataFrame())
    res = YFinanceProvider().fetch_daily_bars_result("ZZZZ", "2022-01-01", "2022-12-31")
    assert res.status is FetchStatus.EMPTY_200
    assert res.retryable and not res.confirmed_absent_at_vendor


def test_yfinance_rate_limit_exception_is_rate_limited(fake_yf):
    class YFRateLimitError(Exception):
        pass

    def download(*a, **k):
        raise YFRateLimitError("Too Many Requests. Rate limited. Try after a while.")

    fake_yf(download)
    assert YFinanceProvider().fetch_daily_bars_result("AAPL", "2022-01-01", "2022-12-31").status \
        is FetchStatus.RATE_LIMITED


def test_yfinance_other_exception_is_error(fake_yf):
    def download(*a, **k):
        raise RuntimeError("connection reset")

    fake_yf(download)
    res = YFinanceProvider().fetch_daily_bars_result("AAPL", "2022-01-01", "2022-12-31")
    assert res.status is FetchStatus.ERROR and "connection reset" in res.detail


def test_yfinance_data_is_marked_adjusted(fake_yf):
    idx = pd.DatetimeIndex(pd.to_datetime(["2022-01-03", "2022-01-04"]), name="Date")
    frame = pd.DataFrame({"Open": [1.0, 2.0], "High": [1.0, 2.0], "Low": [1.0, 2.0],
                          "Close": [1.0, 2.0], "Volume": [10, 20]}, index=idx)
    fake_yf(lambda *a, **k: frame)
    res = YFinanceProvider().fetch_daily_bars_result("AAPL", "2022-01-01", "2022-12-31")
    assert res.status is FetchStatus.DATA and len(res.bars) == 2
    assert res.price_basis == "adjusted"


def test_no_existing_provider_claims_raw_prices():
    assert YFinanceProvider.price_basis == "adjusted"
    assert StooqProvider.price_basis != "raw"
    assert OHLCVProvider.price_basis == "unknown"


# ---------------------------------------------------------------------------
# Provider base default
# ---------------------------------------------------------------------------

class _FrameOnlyProvider(OHLCVProvider):
    name = "frame_only"

    def __init__(self, frames: dict) -> None:
        self.frames = frames

    def fetch_daily_bars(self, symbol, start_date, end_date):
        out = self.frames[symbol]
        if isinstance(out, Exception):
            raise out
        return out


def test_base_default_maps_empty_to_unresolved_and_keeps_every_symbol():
    p = _FrameOnlyProvider({"AAPL": _frame("AAPL"), "GONE": pd.DataFrame(), "BOOM": RuntimeError("x")})
    results = p.fetch_batch_results(["AAPL", "GONE", "BOOM"], "2022-01-01", "2022-12-31")
    assert {s: r.status for s, r in results.items()} == {
        "AAPL": FetchStatus.DATA, "GONE": FetchStatus.EMPTY_200, "BOOM": FetchStatus.ERROR,
    }
    assert set(p.fetch_batch(["AAPL", "GONE", "BOOM"], "2022-01-01", "2022-12-31")["symbol"]) == {"AAPL"}


# ---------------------------------------------------------------------------
# Ingestion
# ---------------------------------------------------------------------------

def test_ingestion_report_accounts_for_every_symbol(free_data_config: FreeDataConfig):
    ingestion = OHLCVIngestion(free_data_config)
    ingestion.providers = [_FrameOnlyProvider({
        "AAPL": _frame("AAPL"), "GONE": pd.DataFrame(), "BOOM": RuntimeError("x"),
    })]
    report = ingestion.run(["AAPL", "GONE", "BOOM"], "2022-01-01", "2022-12-31")

    assert report["fetched_symbols"] == 1
    assert report["fetch_outcomes"]["GONE"]["status"] == "empty_200"
    assert report["fetch_outcomes"]["GONE"]["retryable"] is True
    assert report["fetch_outcomes"]["GONE"]["confirmed_absent_at_vendor"] is False
    assert report["fetch_outcomes"]["BOOM"]["status"] == "error"
    assert report["unresolved_symbols"] == ["BOOM", "GONE"]
    assert report["not_found_symbols"] == []
    assert report["fetch_outcome_counts"] == {
        "data": 1, "empty_200": 1, "not_found": 0, "rate_limited": 0, "error": 1,
    }
    saved = json.loads((Path(free_data_config.processed_parquet) / "ohlcv_data_quality_report.json").read_text())
    assert saved["unresolved_symbols"] == ["BOOM", "GONE"]


def test_ingestion_not_found_needs_every_provider(free_data_config: FreeDataConfig, stooq_http, fake_yf):
    stooq_http(_Resp(404, ""))
    fake_yf(lambda *a, **k: pd.DataFrame())
    ingestion = OHLCVIngestion(free_data_config)  # real Stooq + yfinance providers
    res = ingestion.fetch_symbol_result("ZZZZ", "2022-01-01", "2022-12-31")
    assert res.status is FetchStatus.EMPTY_200      # Stooq said 404, yfinance said nothing
    assert not res.confirmed_absent_at_vendor
    assert "stooq=not_found" in res.detail and "yfinance=empty_200" in res.detail

    ingestion.providers = ingestion.providers[:1]   # Stooq only
    assert ingestion.fetch_symbol_result("ZZZZ", "2022-01-01", "2022-12-31").status is FetchStatus.NOT_FOUND


def test_ingestion_duck_typed_provider_empty_is_unresolved(free_data_config: FreeDataConfig):
    mock = MagicMock()
    mock.name = "mock"
    mock.fetch_daily_bars.return_value = pd.DataFrame()
    ingestion = OHLCVIngestion(free_data_config)
    ingestion.providers = [mock]
    res = ingestion.fetch_symbol_result("AAPL", "2022-01-01", "2022-12-31")
    assert res.status is FetchStatus.EMPTY_200 and res.price_basis == "unknown"
    assert ingestion.fetch_symbol("AAPL", "2022-01-01", "2022-12-31").empty
