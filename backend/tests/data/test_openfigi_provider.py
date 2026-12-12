"""OpenFIGI provider: batching, rate limits, retries, cache, ambiguity, key handling.

The fake session answers with the response shapes recorded from the live API on
2026-12-02 (one result object per job; ``warning`` for no match; ``error`` for a bad
value; a single error object for a whole request).
"""
from __future__ import annotations

import json
import logging
import random
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import identifier_fakes as fk
from data.providers.base import IdentifierMappingProvider
from data.providers.http_retry import (RetryExhausted, RetryPolicy, SlidingWindowLimiter, backoff_delay,
                                       parse_retry_after, request_with_retry)
from data.providers.identifiers import openfigi as of

SECRET = "k3y-that-must-never-leak"
T0 = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def row(figi, ticker="AAA", composite=None, share_class="BBG001S000A1", exch="US", name="ALPHA WIDGETS INC"):
    return {"figi": figi, "name": name, "ticker": ticker, "exchCode": exch, "compositeFIGI": composite or figi,
            "securityType": "Common Stock", "marketSector": "Equity", "shareClassFIGI": share_class,
            "securityType2": "Common Stock", "securityDescription": ticker}


class FakeSession:
    """Answers each job from ``answers`` (idValue -> result object); scripted
    responses in ``script`` are returned first, one per request."""

    def __init__(self, answers=None, script=None):
        self.answers = answers or {}
        self.script = list(script or [])
        self.requests = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.requests.append({"url": url, "jobs": json, "headers": dict(headers or {})})
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            if step is not None:
                return step
        return Resp(200, [self.answers.get(j["idValue"], {"warning": "No identifier found."}) for j in json])


class Clock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def provider(tmp_path=None, session=None, api_key="", **kw):
    clock = kw.pop("clock", Clock())
    kw.setdefault("now", lambda: T0)
    return of.OpenFIGIProvider(cache_dir=str(tmp_path / "figi") if tmp_path else None, api_key=api_key,
                               session=session or FakeSession(), sleep=clock.sleep, clock=clock,
                               rng=random.Random(0), **kw), clock


def cusips(n):
    return [fk.cusip(f"{i:05d}A10") for i in range(n)]


# -- retry helpers ---------------------------------------------------------------

def test_backoff_is_exponential_capped_and_jittered():
    policy = RetryPolicy(base_delay=1.0, max_delay=8.0, jitter=0.25)
    rng = random.Random(1)
    delays = [backoff_delay(i, policy, rng) for i in range(6)]
    for i, d in enumerate(delays):
        base = min(8.0, 2.0 ** i)
        assert base <= d <= base * 1.25
    assert len({round(d / min(8.0, 2.0 ** i), 6) for i, d in enumerate(delays)}) > 1      # jitter varies


def test_parse_retry_after_seconds_and_http_date():
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after(" 2.5 ") == 2.5
    assert parse_retry_after("-3") == 0.0
    assert parse_retry_after(None) is None and parse_retry_after("soon") is None
    now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
    assert parse_retry_after("Wed, 02 Dec 2026 12:00:30 GMT", now) == 30.0
    assert parse_retry_after("Wed, 02 Dec 2026 11:00:00 GMT", now) == 0.0


def test_request_with_retry_honours_retry_after_and_is_bounded():
    sleeps = []
    script = [Resp(429, headers={"Retry-After": "7"}), Resp(503), OSError("reset"), Resp(200, [])]
    resp = request_with_retry(lambda: _next(script), policy=RetryPolicy(max_attempts=5), sleep=sleeps.append,
                              rng=random.Random(0))
    assert resp.status_code == 200
    assert 7.0 <= sleeps[0] <= 7.0 * 1.25              # the server's number, never less
    assert 2.0 <= sleeps[1] <= 2.5 and 4.0 <= sleeps[2] <= 5.0

    sleeps.clear()
    with pytest.raises(RetryExhausted) as e:
        request_with_retry(lambda: Resp(503), policy=RetryPolicy(max_attempts=3), sleep=sleeps.append)
    assert e.value.status == 503 and len(sleeps) == 2  # 3 attempts, 2 waits

    # a Retry-After longer than the client waits ends the attempt instead of sleeping for it
    sleeps.clear()
    with pytest.raises(RetryExhausted) as e:
        request_with_retry(lambda: Resp(429, headers={"Retry-After": "3600"}), sleep=sleeps.append)
    assert e.value.retry_after == 3600.0 and sleeps == []

    # a non-retryable status is returned to the caller untouched
    assert request_with_retry(lambda: Resp(404), sleep=sleeps.append).status_code == 404


def _next(script):
    step = script.pop(0)
    if isinstance(step, Exception):
        raise step
    return step


def test_sliding_window_limiter_never_exceeds_the_window():
    clock = Clock()
    lim = SlidingWindowLimiter(3, 60.0, clock=clock, sleep=clock.sleep)
    stamps = []
    for _ in range(8):
        lim.acquire()
        stamps.append(clock.t)
    for i in range(len(stamps) - 3):
        assert stamps[i + 3] - stamps[i] >= 60.0       # any 4 calls span at least a window
    lim2 = SlidingWindowLimiter(5, 60.0, clock=clock, sleep=clock.sleep)
    lim2.block_for(12.0)
    before = clock.t
    lim2.acquire()
    assert clock.t - before >= 12.0


# -- limits ----------------------------------------------------------------------

def test_documented_limits_with_and_without_key(tmp_path):
    assert of.LIMITS == {False: (25, 10), True: (250, 100)}
    anon, _ = provider(tmp_path)
    keyed, _ = provider(tmp_path, api_key=SECRET)
    assert (anon.authenticated, anon.max_jobs, anon.limiter.max_calls) == (False, 10, 20)
    assert (keyed.authenticated, keyed.max_jobs, keyed.limiter.max_calls) == (True, 100, 200)


def test_key_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv(of.API_KEY_ENV, SECRET)
    assert of.OpenFIGIProvider(session=FakeSession()).authenticated
    monkeypatch.delenv(of.API_KEY_ENV)
    assert not of.OpenFIGIProvider(session=FakeSession()).authenticated
    monkeypatch.setenv(of.API_KEY_ENV, "   ")
    assert not of.OpenFIGIProvider(session=FakeSession()).authenticated


def test_batches_respect_the_job_limit(tmp_path):
    ids = cusips(23)
    s = FakeSession()
    p, _ = provider(tmp_path, s)
    df = p.map_cusips(ids)
    assert [len(r["jobs"]) for r in s.requests] == [10, 10, 3]
    assert len(df) == 23 and set(df["mapping_status"]) == {of.STATUS_UNMAPPED}

    s2 = FakeSession()
    p2, _ = provider(tmp_path / "keyed", s2, api_key=SECRET)
    p2.map_cusips(cusips(230))
    assert [len(r["jobs"]) for r in s2.requests] == [100, 100, 30]
    assert all(r["headers"][of.API_KEY_HEADER] == SECRET for r in s2.requests)
    assert all(of.API_KEY_HEADER not in r["headers"] for r in s.requests)


def test_request_rate_stays_under_the_unauthenticated_limit(tmp_path):
    s = FakeSession()
    p, clock = provider(tmp_path, s)
    p.map_cusips(cusips(450))                           # 45 requests of 10 jobs
    assert len(s.requests) == 45
    # 20 per minute (80% of 25): the 21st and the 41st request each wait for a new window
    assert clock.t >= 120.0
    assert clock.t < 181.0


def test_server_rate_headers_pause_the_client(tmp_path):
    s = FakeSession(script=[Resp(200, [{"warning": "No identifier found."}] * 10,
                                 {"ratelimit-remaining": "0", "ratelimit-reset": "37"})])
    p, clock = provider(tmp_path, s)
    p.map_cusips(cusips(20))
    assert len(s.requests) == 2 and 37.0 in clock.sleeps


def test_429_waits_for_retry_after_then_succeeds(tmp_path):
    s = FakeSession(answers={fk.ALPHA: {"data": [row("BBG000000001")]}},
                    script=[Resp(429, headers={"Retry-After": "11"})])
    p, clock = provider(tmp_path, s)
    df = p.map_cusips([fk.ALPHA])
    assert df.loc[0, "mapping_status"] == of.STATUS_MAPPED
    assert len(s.requests) == 2 and 11.0 <= clock.sleeps[0] <= 11.0 * 1.25


def test_persistent_429_is_bounded_and_raises(tmp_path):
    s = FakeSession(script=[Resp(429, headers={"Retry-After": "1"})] * 10)
    p, _ = provider(tmp_path, s, max_retries=3)
    with pytest.raises(of.OpenFIGIError, match="gave up after 3 attempts"):
        p.map_cusips([fk.ALPHA])
    assert len(s.requests) == 3


def test_413_and_whole_request_errors_split_the_batch(tmp_path):
    ids = cusips(4)
    answers = {c: {"data": [row(f"BBG00000000{i}", share_class=f"BBG001S0000{i}")]} for i, c in enumerate(ids)}
    s = FakeSession(answers, script=[Resp(413, {"error": "Payload too large"})])
    p, _ = provider(tmp_path, s)
    df = p.map_cusips(ids)
    assert [len(r["jobs"]) for r in s.requests] == [4, 2, 2]
    assert set(df["mapping_status"]) == {of.STATUS_MAPPED}

    # recorded live: 10 jobs answered with one error object
    whole = Resp(200, [{"error": "There was an error while processing this request."}])
    s2 = FakeSession(answers, script=[whole, None, whole, None, whole])
    p2, _ = provider(tmp_path / "b", s2)
    df2 = p2.map_cusips(ids).set_index("cusip")
    assert [len(r["jobs"]) for r in s2.requests] == [4, 2, 2, 1, 1]
    assert df2.loc[ids[3], "mapping_status"] == of.STATUS_ERROR
    assert "error while processing" in df2.loc[ids[3], "mapping_reason"]
    assert list(df2.loc[ids[:3], "mapping_status"]) == [of.STATUS_MAPPED] * 3


def test_bad_key_raises_without_exposing_it(tmp_path, caplog):
    s = FakeSession(script=[Resp(401, {"error": "Unauthorized"})])
    p, _ = provider(tmp_path, s, api_key=SECRET)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(of.OpenFIGIError) as e:
            p.map_cusips([fk.ALPHA])
    assert "401" in str(e.value) and SECRET not in str(e.value)
    assert SECRET not in caplog.text and SECRET not in repr(p) and SECRET not in str(vars(p).keys())


def test_key_never_reaches_the_cache_or_the_logs(tmp_path, caplog):
    s = FakeSession({fk.ALPHA: {"data": [row("BBG000000001")]}}, script=[Resp(503)])
    p, _ = provider(tmp_path, s, api_key=SECRET)
    with caplog.at_level(logging.DEBUG):
        p.map_cusips([fk.ALPHA, fk.BETA])
    files = list((tmp_path / "figi").rglob("*.json"))
    assert len(files) == 2
    assert all(SECRET not in f.read_text() for f in files)
    assert SECRET not in caplog.text


# -- jobs ------------------------------------------------------------------------

def test_jobs_use_cins_for_letter_prefixed_cusips_and_ask_for_unlisted(tmp_path):
    s = FakeSession()
    p, _ = provider(tmp_path, s)
    p.map_cusips([fk.ALPHA, fk.CINS])
    jobs = {j["idValue"]: j for j in s.requests[0]["jobs"]}
    assert jobs[fk.ALPHA] == {"idType": "ID_CUSIP", "idValue": fk.ALPHA, "exchCode": "US",
                              "includeUnlistedEquities": True}
    assert jobs[fk.CINS]["idType"] == "ID_CINS"
    assert s.requests[0]["url"] == "https://api.openfigi.com/v3/mapping"


def test_malformed_cusips_are_reported_and_never_sent(tmp_path):
    s = FakeSession()
    p, _ = provider(tmp_path, s)
    df = p.map_cusips([fk.BAD, "12345", fk.ALPHA, fk.ALPHA.lower(), ""]).set_index("cusip")
    assert [j["idValue"] for j in s.requests[0]["jobs"]] == [fk.ALPHA]      # deduplicated, bad ones withheld
    assert df.loc[fk.BAD, ["mapping_status", "mapping_reason"]].tolist() == [of.STATUS_INVALID, "bad_check_digit"]
    assert df.loc["12345", "mapping_reason"] == "bad_length"
    assert pd.isna(df.loc[fk.BAD, "fetched_at"]) and pd.isna(df.loc[fk.BAD, "figi"])
    assert len(df) == 3


# -- results: never pick ---------------------------------------------------------

def test_single_composite_is_mapped():
    r = of.collapse_result({"data": [row("BBG000B9XRY4", "AAPL", share_class="BBG001S5N8V8", name="APPLE INC")]})
    assert r["mapping_status"] == of.STATUS_MAPPED and r["mapping_reason"] == ""
    assert (r["figi"], r["composite_figi"], r["share_class_figi"]) == ("BBG000B9XRY4", "BBG000B9XRY4", "BBG001S5N8V8")
    assert (r["openfigi_ticker"], r["openfigi_exch_code"], r["openfigi_security_type"]) == ("AAPL", "US", "Common Stock")
    assert r["n_candidates"] == 1


def test_venue_rows_of_one_composite_are_one_security():
    data = [row("BBG000VENUE1", exch="UN", composite="BBG000COMP01"), row("BBG000COMP01", exch="US"),
            row("BBG000VENUE2", exch="UA", composite="BBG000COMP01")]
    r = of.collapse_result({"data": data})
    assert r["mapping_status"] == of.STATUS_MAPPED
    assert r["figi"] == "BBG000COMP01" and r["openfigi_exch_code"] == "US" and r["n_candidates"] == 3


def test_several_composites_are_ambiguous_and_nothing_is_chosen():
    data = [row("BBG000COMP01", "LEM"), row("BBG000COMP02", "LEHMQ"), row("BBG000COMP03", "LEMG")]
    r = of.collapse_result({"data": data})
    assert r["mapping_status"] == of.STATUS_AMBIGUOUS
    assert r["mapping_reason"] == "3 composite FIGIs, 1 share-class FIGIs"
    assert all(r[c] is None for c in of.IDENTITY_COLUMNS + of.NON_PIT_COLUMNS)
    assert {c["figi"] for c in json.loads(r["candidates"])} == {"BBG000COMP01", "BBG000COMP02", "BBG000COMP03"}


def test_several_share_classes_are_ambiguous():
    data = [row("BBG000COMP01", share_class="BBG001S000A1"),
            row("BBG000VENUE1", composite="BBG000COMP01", share_class="BBG001S000B2")]
    r = of.collapse_result({"data": data})
    assert r["mapping_status"] == of.STATUS_AMBIGUOUS and r["figi"] is None


def test_warning_error_and_invalid_results():
    assert of.collapse_result({"warning": "No identifier found."})["mapping_status"] == of.STATUS_UNMAPPED
    assert of.collapse_result({"error": "Invalid idValue format."})["mapping_status"] == of.STATUS_INVALID
    r = of.collapse_result({"error": "Single job result exceeds 15,000 FIGIs."})
    assert r["mapping_status"] == of.STATUS_ERROR and "15,000" in r["mapping_reason"]
    assert of.collapse_result({"data": []})["mapping_status"] == of.STATUS_UNMAPPED


def test_map_cusips_returns_one_row_per_input_in_input_order(tmp_path):
    answers = {fk.ALPHA: {"data": [row("BBG000000001")]},
               fk.BETA: {"data": [row("BBG000000002", "B1"), row("BBG000000003", "B2")]}}
    p, _ = provider(tmp_path, FakeSession(answers))
    assert isinstance(p, IdentifierMappingProvider)
    df = p.map_cusips([fk.BETA, fk.ALPHA, fk.GAMMA_ADR, fk.BAD])
    assert list(df.columns) == of.MAPPING_COLUMNS
    assert df["cusip"].tolist() == [fk.BETA, fk.ALPHA, fk.GAMMA_ADR, fk.BAD]
    assert df["mapping_status"].tolist() == [of.STATUS_AMBIGUOUS, of.STATUS_MAPPED, of.STATUS_UNMAPPED,
                                             of.STATUS_INVALID]
    assert not df["pit_safe"].any() and set(df["source"]) == {"openfigi"}
    sent = df[df["mapping_status"] != of.STATUS_INVALID]
    assert (sent["fetched_at"] == pd.Timestamp("2026-12-02 12:00")).all()
    assert (sent["available_at"] == sent["fetched_at"]).all()     # knowable when fetched, not before


def test_map_tickers_flags_a_ticker_answered_by_two_securities(tmp_path):
    answers = {"ABC": {"data": [row("BBG000OLD001", "ABC", share_class="BBG001SOLD01", name="ABC OLD CO"),
                                row("BBG000NEW001", "ABC", share_class="BBG001SNEW01", name="ABC NEW INC")]},
               "XYZ": {"data": [row("BBG000XYZ001", "XYZ")]}}
    s = FakeSession(answers)
    p, _ = provider(tmp_path, s)
    df = p.map_tickers(["abc", "XYZ"]).set_index("id_value")
    assert s.requests[0]["jobs"][0] == {"idType": "TICKER", "idValue": "ABC", "exchCode": "US",
                                        "includeUnlistedEquities": True}
    assert df.loc["ABC", "mapping_status"] == of.STATUS_AMBIGUOUS and pd.isna(df.loc["ABC", "figi"])
    assert df.loc["XYZ", "mapping_status"] == of.STATUS_MAPPED
    assert df["cusip"].isna().all() and set(df["id_type"]) == {"TICKER"}


# -- cache -----------------------------------------------------------------------

def test_answers_are_cached_and_reruns_send_nothing(tmp_path):
    answers = {fk.ALPHA: {"data": [row("BBG000000001")]}}
    s = FakeSession(answers)
    p, _ = provider(tmp_path, s)
    first = p.map_cusips([fk.ALPHA, fk.BETA])
    assert len(s.requests) == 1 and p.cache_hits == 0

    later = T0 + timedelta(days=400)
    s2 = FakeSession()
    p2, _ = provider(tmp_path, s2, now=lambda: later)
    again = p2.map_cusips([fk.ALPHA, fk.BETA])
    assert s2.requests == [] and p2.cache_hits == 2                 # hit for the match and for the miss
    pd.testing.assert_frame_equal(first, again)                     # fetched_at stays the original fetch time

    # only the new CUSIP goes out
    s3 = FakeSession()
    p3, _ = provider(tmp_path, s3)
    p3.map_cusips([fk.ALPHA, fk.GAMMA_ADR])
    assert [j["idValue"] for j in s3.requests[0]["jobs"]] == [fk.GAMMA_ADR]


def test_errors_are_not_cached(tmp_path):
    s = FakeSession({fk.ALPHA: {"error": "There was an error while processing this request."}})
    p, _ = provider(tmp_path, s)
    assert p.map_cusips([fk.ALPHA]).loc[0, "mapping_status"] == of.STATUS_ERROR
    assert list((tmp_path / "figi").rglob("*.json")) == []
    s2 = FakeSession({fk.ALPHA: {"data": [row("BBG000000001")]}})
    p2, _ = provider(tmp_path, s2)
    assert p2.map_cusips([fk.ALPHA]).loc[0, "mapping_status"] == of.STATUS_MAPPED and len(s2.requests) == 1


def test_cache_ttl_refetches_old_answers(tmp_path):
    s = FakeSession()
    p, _ = provider(tmp_path, s, cache_ttl_days=30)
    p.map_cusips([fk.ALPHA])
    s2 = FakeSession()
    p2, _ = provider(tmp_path, s2, cache_ttl_days=30, now=lambda: T0 + timedelta(days=31))
    df = p2.map_cusips([fk.ALPHA])
    assert len(s2.requests) == 1 and df.loc[0, "fetched_at"] == pd.Timestamp("2027-01-02 12:00")


def test_live_path_refuses_to_run_in_tests(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    with pytest.raises(of.OpenFIGIError, match="disabled in tests"):
        of.OpenFIGIProvider(api_key="").map_cusips([fk.ALPHA])
