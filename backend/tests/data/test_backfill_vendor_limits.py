"""Multi-symbol raw bar requests and the job-wide rate limits of the backfill. No network.

* ``AlpacaRawProvider.fetch_raw_many``: one request (plus pages) for several
  symbols; ``adjustment=raw`` only; per-symbol outcomes stay distinguishable;
  a request-level failure is the same unresolved status for every symbol; an
  answer carrying a symbol that was not asked for is refused, not guessed.
* ``data.backfill.limits``: one ``SlidingWindowLimiter`` sized from the plan's
  per-minute limit and a safety margin; every HTTP request takes a slot; the
  server's ``Retry-After`` / ``X-RateLimit-*`` headers block the limiter.
"""
from __future__ import annotations

from datetime import date

import pytest

from alpaca_fake import Company, FakeAlpaca, FakeResponse, make_http, now_fn
from data.backfill.config import BackfillConfig, BackfillConfigError, load_config
from data.backfill.limits import ThrottledGet, alpaca_limiter, server_wait
from data.providers.ohlcv.alpaca import AlpacaRawProvider, NonRawRequestError
from data.providers.outcome import FetchStatus

START, END = "2024-01-02", "2024-03-28"


def world(**kw) -> FakeAlpaca:
    return FakeAlpaca([Company([("ACME", None, None)], date(2023, 6, 1), date(2026, 12, 2)),
                       Company([("BETA", None, None)], date(2023, 6, 1), date(2026, 12, 2), base=50.0),
                       Company([("GAMA", None, None)], date(2024, 2, 1), date(2026, 12, 2), base=20.0)], **kw)


def provider(fake, **kw) -> AlpacaRawProvider:
    return AlpacaRawProvider(make_http(fake), feed="sip", now=now_fn, **kw)


def test_many_symbols_cost_one_request_and_match_single_symbol_fetches():
    fake = world()
    many = provider(fake).fetch_raw_many(["ACME", "BETA", "GAMA"], START, END, asof=END)
    assert len(fake.calls) == 1
    p = fake.calls[0]["params"]
    assert p["symbols"] == "ACME,BETA,GAMA" and p["adjustment"] == "raw" and p["asof"] == END
    for sym in ("ACME", "BETA", "GAMA"):
        single = provider(world()).fetch_raw(sym, START, END, asof=END, use_cache=False)
        assert many[sym].result.status is FetchStatus.DATA
        assert many[sym].result.bars.drop(columns=[]).equals(single.result.bars)
        assert many[sym].adjustment == "raw" and many[sym].result.price_basis == "raw"


def test_paging_across_symbols_is_followed_to_the_end():
    fake = world(page_size=25)
    many = provider(fake, max_pages=60).fetch_raw_many(["ACME", "BETA"], START, END, asof=END)
    assert len(fake.calls) > 2 and all(c["params"]["adjustment"] == "raw" for c in fake.calls)
    assert len(many["ACME"].result.bars) == 61 and len(many["BETA"].result.bars) == 61


def test_a_symbol_absent_from_a_complete_answer_is_empty_200_and_the_others_are_data():
    fake = world()
    fake.empty_symbols.add("BETA")
    many = provider(fake).fetch_raw_many(["ACME", "BETA"], START, END, asof=END)
    assert many["ACME"].result.status is FetchStatus.DATA
    assert many["BETA"].result.status is FetchStatus.EMPTY_200 and many["BETA"].result.retryable


def test_a_request_level_failure_is_the_same_unresolved_status_for_every_symbol():
    fake = world()
    fake.queue = [FakeResponse(500, {"message": "boom"})] * 10
    many = provider(fake).fetch_raw_many(["ACME", "BETA"], START, END, asof=END)
    assert {m.result.status for m in many.values()} == {FetchStatus.ERROR}
    assert all("request for 2 symbols" in m.result.detail for m in many.values())
    assert all(not m.result.has_data for m in many.values())


def test_an_incomplete_paged_answer_stores_nothing_for_anyone():
    fake = world(page_size=10)
    many = provider(fake, max_pages=2).fetch_raw_many(["ACME", "BETA"], START, END, asof=END)
    assert all(m.result.status is FetchStatus.ERROR and "partial series discarded" in m.result.detail
               for m in many.values())


def test_bars_for_a_symbol_that_was_not_asked_for_are_refused_not_guessed():
    fake = world()
    fake.queue = [FakeResponse(200, {"bars": {"ACME": [], "ZZZZ": [{"t": "2024-01-02T05:00:00Z", "o": 1, "h": 1,
                                                                     "l": 1, "c": 1, "v": 1}]},
                                     "next_page_token": None})]
    many = provider(fake).fetch_raw_many(["ACME", "BETA"], START, END, asof=END)
    assert all(m.result.status is FetchStatus.ERROR and "refusing to guess" in m.result.detail
               for m in many.values())


def test_invalid_symbols_are_never_sent_and_duplicates_are_refused():
    fake = world()
    many = provider(fake).fetch_raw_many(["ACME", "BAD SYM"], START, END, asof=END)
    assert many["BAD SYM"].result.status is FetchStatus.ERROR and fake.calls[0]["params"]["symbols"] == "ACME"
    with pytest.raises(ValueError, match="twice"):
        provider(fake).fetch_raw_many(["ACME", "acme"], START, END)


def test_the_multi_symbol_path_still_sends_raw_only():
    fake = world()
    prov = provider(fake)
    with pytest.raises(NonRawRequestError):
        prov._request_pages({"symbols": "ACME", "adjustment": "all", "feed": "sip"})
    assert fake.calls == []


# ---------------------------------------------------------------------------
# Rate limits
# ---------------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.t = 0.0
        self.slept = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def test_alpaca_limit_is_the_plan_limit_times_the_safety_margin():
    assert BackfillConfig().alpaca_effective_calls_per_minute == 180
    assert load_config({"RESEARCH_BACKFILL_ALPACA_SAFETY": "0.5"}).alpaca_effective_calls_per_minute == 100
    with pytest.raises(BackfillConfigError):
        load_config({"RESEARCH_BACKFILL_ALPACA_SAFETY": "1.5"})
    with pytest.raises(BackfillConfigError):
        load_config({"RESEARCH_BACKFILL_ALPACA_CALLS_PER_MINUTE": "two hundred"})


def test_every_request_takes_a_slot_and_the_window_holds_at_most_the_limit():
    clock = Clock()
    cfg = BackfillConfig(alpaca_calls_per_minute=10, alpaca_safety=0.5)       # 5 per minute
    limiter = alpaca_limiter(cfg, clock=clock, sleep=clock.sleep)
    sent = []
    get = ThrottledGet(limiter, lambda url, **kw: sent.append(clock.t) or FakeResponse(200, {}, headers={}),
                       wall_clock=clock)
    for _ in range(12):
        get("https://data.alpaca.markets/v2/stocks/bars")
    assert get.calls == 12
    for i, t in enumerate(sent):
        assert sum(1 for u in sent if t - 60.0 < u <= t) <= 5, i
    assert sent[5] >= 60.0 and sent[10] >= 120.0


def test_retry_after_and_rate_limit_headers_block_the_limiter():
    assert server_wait(429, {"Retry-After": "7"}, 1000.0) == 7.0
    assert server_wait(429, {"X-RateLimit-Reset": "1030"}, 1000.0) == 30.5
    assert server_wait(200, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1010"}, 1000.0) == 10.5
    assert server_wait(200, {"X-RateLimit-Remaining": "12", "X-RateLimit-Reset": "1010"}, 1000.0) is None
    assert server_wait(429, {}, 1000.0) == 60.0                    # a 429 without a usable header: a window

    clock = Clock()
    limiter = alpaca_limiter(BackfillConfig(), clock=clock, sleep=clock.sleep)
    answers = [FakeResponse(429, {}, headers={"Retry-After": "12"}), FakeResponse(200, {}, headers={})]
    sent = []
    get = ThrottledGet(limiter, lambda url, **kw: sent.append(clock.t) or answers.pop(0), wall_clock=clock)
    get("u")
    get("u")
    assert sent[1] - sent[0] >= 12.0


def test_the_provider_http_goes_through_the_throttled_transport():
    """The ``http_get`` the job hands to ``AlpacaMarketDataHttp`` sees every request, pages included."""
    from alpaca_fake import KEY, SECRET
    from data.providers.alpaca_http import AlpacaMarketDataHttp

    fake = world(page_size=25)
    clock = Clock()
    get = ThrottledGet(alpaca_limiter(BackfillConfig(), clock=clock, sleep=clock.sleep), fake.get, wall_clock=clock)
    http = AlpacaMarketDataHttp(KEY, SECRET, http_get=get, sleep=clock.sleep, clock=lambda: 1796300000.0 - 30)
    AlpacaRawProvider(http, feed="sip", now=now_fn, max_pages=60).fetch_raw_many(["ACME", "BETA"], START, END,
                                                                                asof=END)
    assert get.calls == len(fake.calls) == http.requests_sent > 1
