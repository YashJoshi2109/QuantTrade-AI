"""The legacy ticker-keyed loaders: unchanged behaviour, failed downloads now visible as a ``FetchResult``.

``ml.dataset.download_symbol`` and ``ml.data_pipeline._fetch_symbol`` used to
turn every failure into an empty frame. They still return what they returned;
the reason is now recorded. A fake ``yfinance`` module stands in for the
network; nothing is fetched and the values are invented.
"""
from __future__ import annotations

import sys
import types

import pandas as pd
import pytest

from data.providers.outcome import FetchResult, FetchStatus
from ml import data_pipeline, dataset


def fake_yfinance(monkeypatch, history):
    module = types.ModuleType("yfinance")

    class Ticker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, period, auto_adjust):
            return history(self.symbol)

    module.Ticker = Ticker
    monkeypatch.setitem(sys.modules, "yfinance", module)
    monkeypatch.setattr(dataset.time, "sleep", lambda s: None)


def bars(n: int) -> pd.DataFrame:
    idx = pd.bdate_range("2024-01-02", periods=n)
    return pd.DataFrame({"Open": 10.0, "High": 10.5, "Low": 9.5, "Close": 10.0, "Volume": 1000.0}, index=idx)


def test_an_empty_answer_is_still_an_empty_frame_and_now_says_why(monkeypatch, tmp_path):
    fake_yfinance(monkeypatch, lambda s: pd.DataFrame())
    df = dataset.download_symbol("ZZZQ", cache_dir=tmp_path)
    assert isinstance(df, pd.DataFrame) and df.empty                     # unchanged return value
    assert dataset.LAST_DOWNLOAD_OUTCOMES["ZZZQ"]["status"] == "empty_200"

    result = dataset.download_symbol_result("ZZZQ", cache_dir=tmp_path)
    assert isinstance(result, FetchResult) and result.status is FetchStatus.EMPTY_200
    assert result.bars.empty and result.retryable and not result.confirmed_absent_at_vendor
    assert result.price_basis == "adjusted"                              # never enters the raw price store


@pytest.mark.parametrize("message,status", [("429 Too Many Requests", FetchStatus.RATE_LIMITED),
                                            ("connection reset", FetchStatus.ERROR)])
def test_a_failed_download_is_rate_limited_or_error_not_just_empty(monkeypatch, tmp_path, message, status):
    def boom(symbol):
        raise RuntimeError(message)

    fake_yfinance(monkeypatch, boom)
    assert dataset.download_symbol("ZZZQ", cache_dir=tmp_path).empty
    result = dataset.download_symbol_result("ZZZQ", cache_dir=tmp_path)
    assert result.status is status and message in result.detail


def test_data_is_returned_as_before_with_a_data_outcome(monkeypatch, tmp_path):
    fake_yfinance(monkeypatch, lambda s: bars(30))
    df = dataset.download_symbol("ZZZQ", cache_dir=tmp_path, max_age_hours=0)
    assert list(df.columns) == ["Open", "High", "Low", "Close", "Volume"] and len(df) == 30
    result = dataset.download_symbol_result("ZZZQ", cache_dir=tmp_path, max_age_hours=0)
    assert result.status is FetchStatus.DATA and len(result.bars) == 30


def test_the_pipeline_keeps_its_statuses_and_records_the_fetch_outcome(monkeypatch):
    outcomes = {
        "EMPTY": FetchResult(FetchStatus.EMPTY_200, "yfinance", "EMPTY", detail="empty history", price_basis="adjusted"),
        "SHORT": FetchResult(FetchStatus.DATA, "yfinance", "SHORT", bars=bars(50), price_basis="adjusted"),
        "LONG": FetchResult(FetchStatus.DATA, "yfinance", "LONG", bars=bars(250), price_basis="adjusted"),
    }
    monkeypatch.setattr(data_pipeline, "download_symbol_result", lambda s, period: outcomes[s])
    got = {s: data_pipeline._fetch_symbol(s, force=False) for s in outcomes}
    assert {s: r["status"] for s, r in got.items()} == {"EMPTY": "no_data", "SHORT": "insufficient", "LONG": "ok"}
    assert got["EMPTY"]["fetch"]["status"] == "empty_200" and got["EMPTY"]["rows"] == 0
    assert got["LONG"]["fetch"]["status"] == "data" and len(got["LONG"]["df"]) == 250
    buckets = data_pipeline.validate(got)
    assert buckets == {"valid": ["LONG"], "warned": ["SHORT"], "failed": ["EMPTY"]}


def test_without_the_data_package_the_pipeline_downloads_exactly_as_before(monkeypatch):
    def missing(symbol, period):
        raise ImportError("No module named 'data'")

    monkeypatch.setattr(data_pipeline, "download_symbol_result", missing)

    def legacy(symbol, period):
        dataset.LAST_DOWNLOAD_OUTCOMES[symbol] = {"status": "empty_200", "provider": "yfinance", "detail": "x"}
        return pd.DataFrame()

    monkeypatch.setattr(data_pipeline, "download_symbol", legacy)
    row = data_pipeline._fetch_symbol("ZZZQ", force=False)
    assert row["status"] == "no_data" and row["fetch"]["status"] == "empty_200"


def test_the_legacy_modules_say_they_are_not_point_in_time():
    import ml.free_data_experiment as fde
    import ml.gate_pipeline as gp
    import ml.phase9_ic as p9

    for module in (dataset, data_pipeline, fde, gp, p9):
        assert "NOT POINT-IN-TIME" in module.__doc__ or "LEGACY DATA FOUNDATION" in module.__doc__, module.__name__
        assert "ml.pit_dataset" in module.__doc__, module.__name__
    assert "LEGACY" in dataset.make_targets.__doc__ and "LEGACY" in dataset.download_symbol.__doc__
    # ... and in what they write: the gate pipeline's run meta and report, the data pipeline's summary.
    assert gp.LEGACY_DATA_FOUNDATION["point_in_time"] is False
    import inspect
    assert '"point_in_time": False' in inspect.getsource(data_pipeline.run)
