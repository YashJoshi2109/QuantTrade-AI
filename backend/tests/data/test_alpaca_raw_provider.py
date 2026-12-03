"""Alpaca raw-bar provider: raw only, honest outcomes, paging, retries, cache. No network."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pandas as pd
import pytest

from alpaca_fake import KEY, SECRET, Company, FakeAlpaca, FakeResponse, make_http, now_fn, stamp
from data.providers.alpaca_http import (BARS_PATH, AlpacaCredentialsMissing, AlpacaMarketDataHttp,
                                        EndpointNotAllowed)
from data.providers.base import OHLCVProvider
from data.providers.ohlcv.alpaca import AlpacaRawProvider, NonRawRequestError, et_date
from data.providers.outcome import FetchStatus

START, END = "2024-01-02", "2024-03-28"


def world(**kw) -> FakeAlpaca:
    return FakeAlpaca([Company([("ACME", None, None)], date(2023, 6, 1), date(2026, 12, 2))], **kw)


def provider(fake: FakeAlpaca, feed: str = "sip", raw_dir=None, **http_kw) -> AlpacaRawProvider:
    return AlpacaRawProvider(make_http(fake, **http_kw), feed=feed, raw_dir=raw_dir, now=now_fn)


def rate_limited(reset: str = "1796300000", **headers) -> FakeResponse:
    return FakeResponse(429, {"message": "too many requests."},
                        headers={"X-RateLimit-Limit": "200", "X-RateLimit-Remaining": "0",
                                 "X-RateLimit-Reset": reset, **headers})


# ---------------------------------------------------------------------------
# Raw only
# ---------------------------------------------------------------------------

def test_every_request_says_adjustment_raw_explicitly():
    fake = world(page_size=20)                       # forces several pages
    p = provider(fake)
    res = p.fetch_daily_bars_result("ACME", START, END)
    assert res.has_data and len(fake.calls) > 2
    for call in fake.calls:
        assert call["path"] == BARS_PATH
        assert call["params"]["adjustment"] == "raw"
        assert call["params"]["feed"] == "sip"
        assert call["params"]["timeframe"] == "1Day"
    assert fake.bad_auth == 0
    assert res.price_basis == "raw" and p.price_basis == "raw"


def test_the_raw_path_cannot_be_asked_for_another_adjustment():
    fake = world()
    p = provider(fake)
    with pytest.raises(TypeError):
        p.fetch_raw("ACME", START, END, adjustment="all")            # no such argument
    with pytest.raises(TypeError):
        p.fetch_daily_bars_result("ACME", START, END, adjustment="all")
    with pytest.raises(TypeError):
        AlpacaRawProvider(make_http(fake), adjustment="all")
    for attr, value in (("adjustment", "all"), ("price_basis", "adjusted"), ("feed", "iex")):
        with pytest.raises(NonRawRequestError):
            setattr(p, attr, value)
    with pytest.raises(NonRawRequestError):
        p._request_pages({"symbols": "ACME", "adjustment": "all", "feed": "sip"})
    with pytest.raises(NonRawRequestError):
        p._request_pages({"symbols": "ACME", "feed": "sip"})          # missing is not raw either
    assert fake.calls == []


def test_a_subclass_that_builds_adjusted_params_is_refused_before_any_request():
    class Sneaky(AlpacaRawProvider):
        def _bar_params(self, sym, start, end, asof):
            return dict(super()._bar_params(sym, start, end, asof), adjustment="all")

    fake = world()
    with pytest.raises(NonRawRequestError):
        Sneaky(make_http(fake), now=now_fn).fetch_raw("ACME", START, END)
    assert fake.calls == []


def test_it_is_an_ohlcv_provider_and_bars_carry_feed_and_adjustment():
    p = provider(world())
    assert isinstance(p, OHLCVProvider) and p.name == "alpaca" and p.source_id == "alpaca:sip:raw"
    df = p.fetch_daily_bars("ACME", START, END)
    assert list(df.columns) == ["symbol", "date", "open", "high", "low", "close", "volume", "source",
                                "feed", "adjustment"]
    assert set(df["source"]) == {"alpaca:sip:raw"} and set(df["feed"]) == {"sip"}
    assert set(df["adjustment"]) == {"raw"}
    assert df["date"].min() == pd.Timestamp("2024-01-02") and df["date"].max() == pd.Timestamp("2024-03-28")
    assert provider(world(), feed="iex").source_id == "alpaca:iex:raw"
    with pytest.raises(ValueError):
        provider(world(), feed="delayed_sip")


def test_asof_is_sent_only_when_given_and_is_recorded():
    fake = world()
    p = provider(fake)
    assert p.fetch_raw("ACME", START, END).asof == "vendor-default"
    assert "asof" not in fake.calls[-1]["params"]
    assert p.fetch_raw("ACME", START, END, asof="-").asof == "-"
    assert fake.calls[-1]["params"]["asof"] == "-"
    assert p.fetch_raw("ACME", START, END, asof="2024-02-01").request["asof"] == "2024-02-01"
    bad = p.fetch_raw("ACME", START, END, asof="yesterday")
    assert bad.result.status is FetchStatus.ERROR and len(fake.calls) == 3


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("body", [
    {"bars": {}, "next_page_token": None},
    {"bars": None, "next_page_token": None},
    {"bars": {"NOSUCH": []}, "next_page_token": None},
    {"next_page_token": None},
])
def test_http_200_without_bars_is_empty_200_never_not_found(body):
    fake = world()
    fake.queue.append(FakeResponse(200, body))
    res = provider(fake).fetch_daily_bars_result("NOSUCH", START, END)
    assert res.status is FetchStatus.EMPTY_200 and res.http_status == 200
    assert res.retryable and res.unresolved and not res.confirmed_absent_at_vendor
    assert res.bars.empty


def test_404_is_not_found_and_only_that():
    fake = world()
    fake.queue.append(FakeResponse(404, {"message": "symbol not found"}))
    res = provider(fake).fetch_daily_bars_result("NOSUCH", START, END)
    assert res.status is FetchStatus.NOT_FOUND and res.http_status == 404
    assert res.confirmed_absent_at_vendor and not res.retryable


def test_429_waits_for_the_reset_header_then_succeeds():
    fake = world()
    fake.queue.append(rate_limited(reset="1796300000"))          # clock is 30 s before the reset
    p = provider(fake)
    res = p.fetch_daily_bars_result("ACME", START, END)
    assert res.has_data
    assert p.http.sleeps == [30.5]
    assert len(fake.calls) == 2


def test_retry_after_header_wins_over_the_reset_epoch():
    fake = world()
    fake.queue.append(rate_limited(**{"Retry-After": "7"}))
    p = provider(fake)
    assert p.fetch_daily_bars_result("ACME", START, END).has_data
    assert p.http.sleeps == [7.5]


def test_persistent_429_ends_rate_limited_after_bounded_retries():
    fake = world()
    fake.queue.extend(rate_limited() for _ in range(10))
    p = provider(fake, max_retries=2)
    res = p.fetch_daily_bars_result("ACME", START, END)
    assert res.status is FetchStatus.RATE_LIMITED and res.http_status == 429 and res.retryable
    assert len(fake.calls) == 3 and len(p.http.sleeps) == 2      # 1 try + 2 retries, then give up


def test_a_reset_far_in_the_future_is_not_slept_through():
    fake = world()
    fake.queue.append(rate_limited(reset=str(1796300000 + 3600)))
    p = provider(fake)
    assert p.fetch_daily_bars_result("ACME", START, END).status is FetchStatus.RATE_LIMITED
    assert p.http.sleeps == [] and len(fake.calls) == 1


def test_500_is_retried_with_backoff_then_error():
    fake = world()
    fake.queue.extend(FakeResponse(500, {"message": "internal server error"}) for _ in range(10))
    p = provider(fake, max_retries=3)
    res = p.fetch_daily_bars_result("ACME", START, END)
    assert res.status is FetchStatus.ERROR and res.http_status == 500 and res.retryable
    assert p.http.sleeps == [1.0, 2.0, 4.0] and len(fake.calls) == 4


@pytest.mark.parametrize("code,message", [(400, "invalid symbol"), (401, "unauthorized."),
                                          (403, "subscription does not permit querying recent SIP data")])
def test_client_errors_are_errors_and_are_not_retried(code, message):
    fake = world()
    fake.queue.append(FakeResponse(code, {"message": message}))
    p = provider(fake)
    res = p.fetch_daily_bars_result("ACME", START, END)
    assert res.status is FetchStatus.ERROR and res.http_status == code and message in res.detail
    assert len(fake.calls) == 1 and p.http.sleeps == []
    assert not res.confirmed_absent_at_vendor


def test_transport_failure_is_an_error_after_retries():
    fake = world()
    fake.queue.extend(ConnectionError("network down") for _ in range(10))
    res = provider(fake, max_retries=1).fetch_daily_bars_result("ACME", START, END)
    assert res.status is FetchStatus.ERROR and res.http_status is None and "ConnectionError" in res.detail


def test_malformed_bar_fails_the_fetch_instead_of_dropping_the_row():
    fake = world()
    fake.queue.append(FakeResponse(200, {"bars": {"ACME": [
        {"t": stamp(date(2024, 1, 2)), "o": 1, "h": 2, "l": 1, "c": 1.5, "v": 10},
        {"t": stamp(date(2024, 1, 3)), "o": 1, "h": 2, "l": 1, "c": None, "v": 10},
    ]}, "next_page_token": None}))
    res = provider(fake).fetch_daily_bars_result("ACME", START, END)
    assert res.status is FetchStatus.ERROR and "malformed" in res.detail and res.bars.empty


def test_bars_for_another_symbol_are_not_accepted_as_the_requested_one():
    fake = world()
    fake.queue.append(FakeResponse(200, {"bars": {"OTHER": [
        {"t": stamp(date(2024, 1, 2)), "o": 1, "h": 2, "l": 1, "c": 1.5, "v": 10}]}, "next_page_token": None}))
    res = provider(fake).fetch_daily_bars_result("ACME", START, END)
    assert res.status is FetchStatus.ERROR and "OTHER" in res.detail


def test_invalid_symbol_or_range_sends_nothing():
    fake = world()
    p = provider(fake)
    for sym in ("", "AC ME", "ACME,MSFT", "../x"):
        assert p.fetch_daily_bars_result(sym, START, END).status is FetchStatus.ERROR
    assert p.fetch_daily_bars_result("ACME", "2024-13-01", END).status is FetchStatus.ERROR
    assert fake.calls == []


# ---------------------------------------------------------------------------
# Paging
# ---------------------------------------------------------------------------

def test_pages_are_followed_with_next_page_token_and_joined():
    fake = world(page_size=25)
    f = provider(fake).fetch_raw("ACME", START, END)
    n = len(f.result.bars)
    assert n == 61 and f.pages == 3 and f.pagination_complete
    assert [c["params"].get("page_token") for c in fake.calls] == [None, "25", "50"]
    assert f.result.bars["date"].is_monotonic_increasing and not f.result.bars["date"].duplicated().any()


def test_hitting_the_page_cap_is_an_error_not_a_truncated_series():
    fake = world(page_size=10)
    p = AlpacaRawProvider(make_http(fake), max_pages=2, now=now_fn)
    f = p.fetch_raw("ACME", START, END)
    assert f.result.status is FetchStatus.ERROR and "paging did not finish" in f.result.detail
    assert f.result.bars.empty and not f.pagination_complete


def test_a_failed_later_page_discards_the_earlier_ones():
    fake = world(page_size=25)
    p = provider(fake, max_retries=0)
    real_get = fake.get

    def flaky(url, **kw):
        if (kw.get("params") or {}).get("page_token") == "25":
            fake.queue.append(FakeResponse(500, {"message": "internal server error"}))
        return real_get(url, **kw)

    p.http._http_get = flaky
    f = p.fetch_raw("ACME", START, END)
    assert f.result.status is FetchStatus.ERROR and "partial series discarded" in f.result.detail
    assert f.result.bars.empty


def test_out_of_quota_between_pages_waits_for_the_window():
    fake = world(page_size=40)
    first = fake._bars({"symbols": "ACME", "adjustment": "raw", "feed": "sip", "limit": 10000,
                        "start": f"{START}T00:00:00Z", "end": f"{END}T23:59:59Z"})
    first.headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1796300000"}
    fake.queue.append(first)
    p = provider(fake)
    assert p.fetch_daily_bars_result("ACME", START, END).has_data
    assert p.http.sleeps == [30.5]


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

def test_trading_date_is_the_eastern_date_in_summer_and_winter():
    assert et_date("2024-01-02T05:00:00Z") == date(2024, 1, 2)
    assert et_date("2024-07-01T04:00:00Z") == date(2024, 7, 1)
    assert et_date("2024-03-11T04:00:00Z") == date(2024, 3, 11)     # first session after the clock change


def test_request_window_is_explicit_instants_for_the_trading_dates():
    fake = world()
    provider(fake).fetch_raw("ACME", START, END)
    assert fake.calls[0]["params"]["start"] == "2024-01-02T00:00:00Z"
    assert fake.calls[0]["params"]["end"] == "2024-03-28T23:59:59Z"


def test_only_completed_sessions_are_requested():
    fake = world()
    p = provider(fake)                                # "now" is 2026-12-03 15:00 UTC
    df = p.fetch_daily_bars("ACME", "2026-11-23", "2026-12-31")
    assert fake.calls[0]["params"]["end"] == "2026-12-02T23:59:59Z"
    assert df["date"].max() == pd.Timestamp("2026-12-02")
    nothing = p.fetch_daily_bars_result("ACME", "2026-12-03", "2026-12-31")
    assert nothing.status is FetchStatus.ERROR and "no completed session" in nothing.detail
    assert len(fake.calls) == 1


# ---------------------------------------------------------------------------
# Raw response cache
# ---------------------------------------------------------------------------

def test_raw_response_is_cached_without_credentials_and_reused(tmp_path):
    fake = world(page_size=25)
    p = provider(fake, raw_dir=str(tmp_path / "raw/ohlcv/alpaca"))
    first = p.fetch_raw("ACME", START, END)
    path = tmp_path / "raw/ohlcv/alpaca" / "ACME_sip_2024-01-02_2024-03-28_asof-vendor-default_raw.json"
    assert path.exists() and first.cache_path == str(path) and not first.from_cache
    text = path.read_text()
    assert KEY not in text and SECRET not in text and "APCA" not in text
    payload = json.loads(text)
    assert payload["adjustment"] == "raw" and payload["feed"] == "sip" and payload["asof"] == "vendor-default"
    assert payload["request"]["adjustment"] == "raw" and len(payload["pages"]) == 3
    assert payload["pages"][0]["bars"]["ACME"][0]["t"] == stamp(date(2024, 1, 2))   # vendor body, untouched

    calls = len(fake.calls)
    again = p.fetch_raw("ACME", START, END)
    assert len(fake.calls) == calls and again.from_cache
    assert again.result.fetched_at == first.result.fetched_at       # when it was really fetched
    pd.testing.assert_frame_equal(again.result.bars, first.result.bars)

    p.fetch_raw("ACME", START, END, asof="-")                       # another request: its own file, fetched
    assert len(fake.calls) > calls
    assert (tmp_path / "raw/ohlcv/alpaca" / "ACME_sip_2024-01-02_2024-03-28_asof-nomap_raw.json").exists()


def test_empty_and_failed_answers_are_not_cached(tmp_path):
    fake = world()
    p = provider(fake, raw_dir=str(tmp_path))
    assert p.fetch_daily_bars_result("NOSUCH", START, END).status is FetchStatus.EMPTY_200
    fake.queue.append(FakeResponse(403, {"message": "forbidden."}))
    assert p.fetch_daily_bars_result("ACME", START, END).status is FetchStatus.ERROR
    assert list(tmp_path.iterdir()) == []


def test_a_cache_file_from_another_feed_or_adjustment_is_ignored(tmp_path):
    fake = world()
    p = provider(fake, raw_dir=str(tmp_path))
    f = p.fetch_raw("ACME", START, END)
    payload = json.loads(open(f.cache_path).read())
    payload["adjustment"] = "all"
    open(f.cache_path, "w").write(json.dumps(payload))
    calls = len(fake.calls)
    again = p.fetch_raw("ACME", START, END)
    assert not again.from_cache and len(fake.calls) == calls + 1


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

def test_only_market_data_get_endpoints_are_reachable():
    http = make_http(world())
    for path in ("/v2/orders", "/v2/account", "/v2/positions", "/v2/stocks/AAPL/trades/latest"):
        with pytest.raises(EndpointNotAllowed):
            http.get(path, {})
    with pytest.raises(EndpointNotAllowed):
        http.get_asset("AAPL", base_url="https://example.com")
    with pytest.raises(EndpointNotAllowed):
        http.get_asset("../orders")
    assert not hasattr(http, "post") and not hasattr(http, "delete")


def test_credentials_are_required_and_never_shown():
    with pytest.raises(AlpacaCredentialsMissing):
        AlpacaMarketDataHttp("", "")
    http = make_http(world())
    p = AlpacaRawProvider(http, now=now_fn)
    for text in (repr(http), str(http), repr(p), str(vars(p))):
        assert KEY not in text and SECRET not in text
    f = p.fetch_raw("ACME", START, END)
    assert KEY not in json.dumps(f.summary(), default=str) and SECRET not in json.dumps(f.summary(), default=str)


def test_from_app_settings_uses_the_app_config_and_fails_without_keys(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "ALPACA_API_KEY", None)
    monkeypatch.setattr(settings, "ALPACA_SECRET_KEY", None)
    with pytest.raises(AlpacaCredentialsMissing):
        AlpacaRawProvider.from_app_settings()
    monkeypatch.setattr(settings, "ALPACA_API_KEY", KEY)
    monkeypatch.setattr(settings, "ALPACA_SECRET_KEY", SECRET)
    assert AlpacaRawProvider.from_app_settings(feed="iex").source_id == "alpaca:iex:raw"


def test_fetched_at_is_utc_and_iex_volume_differs_from_sip():
    fake = world()
    sip = provider(fake).fetch_raw("ACME", START, END).result
    iex = provider(fake, feed="iex").fetch_raw("ACME", START, END).result
    assert sip.fetched_at == datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
    assert iex.bars["volume"].iloc[0] < sip.bars["volume"].iloc[0]
    assert iex.bars["high"].iloc[0] != sip.bars["high"].iloc[0]
