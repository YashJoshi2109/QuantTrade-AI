"""Offline regression tests for the Alpaca backfill-gate experiment matrix.

One test per row of the matrix (AAPL, NVDA, MSFT, FB/META, ANTM/ELV, SQ/XYZ,
SIVB, FRC, BBBY, TWTR, a fictional ticker), run through the real pipeline code
(AlpacaRawProvider -> FetchResult -> RawPriceStore -> fingerprint -> registry)
against a fake transport. Prices are invented; only the response shapes and the
reference dates are modelled. What the live API really does for each row is
measured by ``scripts/alpaca_raw_experiments.py``; these tests pin what the
pipeline concludes from each possible answer, including the bad ones.
"""
from __future__ import annotations

from datetime import date

import pytest

from alpaca_fake import Company, FakeAlpaca, FakeResponse, make_http, now_fn
from app.models.security_master import RawPriceBar, Security, SecurityReviewFlag
from data.experiments.alpaca_matrix import (FAIL, INCONCLUSIVE, PASS, AlpacaExperimentMatrix, to_markdown)

D = date
HISTORY_START = D(2016, 1, 4)        # the fake serves nothing earlier, like the documented "since 2016"


def companies():
    otc = {"otc": 5000.0}
    return {
        "AAPL": Company([("AAPL", None, None)], HISTORY_START, D(2026, 12, 2), base=400.0,
                        splits=[(D(2020, 8, 31), 4.0)]),
        "NVDA": Company([("NVDA", None, None)], HISTORY_START, D(2026, 12, 2), base=800.0,
                        splits=[(D(2021, 7, 20), 4.0), (D(2024, 6, 10), 10.0)]),
        "MSFT": Company([("MSFT", None, None)], HISTORY_START, D(2026, 12, 2), base=300.0,
                        dividends=[(D(2024, 2, 14), 0.75), (D(2024, 5, 15), 0.75), (D(2024, 8, 15), 0.75),
                                   (D(2024, 11, 21), 0.83)]),
        "META": Company([("FB", None, D(2022, 6, 8)), ("META", D(2022, 6, 9), None)], HISTORY_START, D(2026, 12, 2)),
        "ELV": Company([("ANTM", None, D(2022, 6, 27)), ("ELV", D(2022, 6, 28), None)], HISTORY_START,
                       D(2026, 12, 2), base=350.0),
        "XYZ": Company([("SQ", None, D(2025, 1, 20)), ("XYZ", D(2025, 1, 21), None)], HISTORY_START,
                       D(2026, 12, 2), base=60.0),
        "SIVB": Company([("SIVB", None, None)], HISTORY_START, D(2023, 3, 9), base=250.0),
        "SIVBQ": Company([("SIVBQ", None, None)], D(2023, 3, 28), D(2023, 10, 31), base=0.4, feed_volume=otc),
        "FRC": Company([("FRC", None, None)], HISTORY_START, D(2023, 4, 28), base=120.0),
        "FRCB": Company([("FRCB", None, None)], D(2023, 5, 3), D(2023, 11, 30), base=0.3, feed_volume=otc),
        "BBBY_old": Company([("BBBY", None, D(2023, 5, 2))], HISTORY_START, D(2023, 5, 2), base=20.0),
        "BBBYQ": Company([("BBBYQ", None, None)], D(2023, 5, 3), D(2023, 9, 29), base=0.2, feed_volume=otc),
        "BBBY_new": Company([("OSTK", None, D(2023, 11, 5)), ("BYON", D(2023, 11, 6), D(2025, 8, 28)),
                             ("BBBY", D(2025, 8, 29), None)], HISTORY_START, D(2026, 12, 2), base=45.0),
        "TWTR": Company([("TWTR", None, None)], HISTORY_START, D(2022, 10, 27), base=38.0),
    }


def world(**kw) -> FakeAlpaca:
    fake = FakeAlpaca(list(companies().values()), **kw)
    for sym in ("SIVB", "FRC", "TWTR"):
        fake.assets[sym] = {"symbol": sym, "status": "inactive", "exchange": "NASDAQ", "tradable": False,
                            "name": f"{sym} (delisted)"}
    fake.assets["BBBY"] = {"symbol": "BBBY", "status": "active", "exchange": "NYSE", "tradable": True,
                           "name": "the company that reused the ticker"}
    fake.assets["SIVBQ"] = {"symbol": "SIVBQ", "status": "inactive", "exchange": "OTC", "tradable": False,
                            "name": "SIVBQ"}
    fake.actions["cash_dividends"] = [
        {"id": f"msft-{i}", "symbol": "MSFT", "ex_date": ex, "record_date": ex, "payable_date": pay,
         "process_date": pay, "rate": rate, "special": False, "foreign": False, "currency": "USD"}
        for i, (ex, pay, rate) in enumerate([("2024-02-14", "2024-03-14", 0.75), ("2024-05-15", "2024-06-13", 0.75),
                                             ("2024-08-15", "2024-09-12", 0.75), ("2024-11-21", "2024-12-12", 0.83)])]
    return fake


@pytest.fixture
def run(sm_session):
    def make(fake=None, **http_kw):
        fake = fake or world()
        m = AlpacaExperimentMatrix(make_http(fake, **http_kw), sm_session, now=now_fn)
        m.fake = fake
        return m
    return make


def facts(row) -> str:
    return "\n".join(row.facts)


def raw_requests(row):
    return [r for r in row.requests if r.get("endpoint") == "/v2/stocks/bars" and not r.get("comparison_only")]


# ---------------------------------------------------------------------------
# Splits
# ---------------------------------------------------------------------------

def test_aapl_split_in_range_is_visible_and_the_2014_one_is_reported_out_of_reach(run):
    m = run()
    row = m.split_row("AAPL", "Historical stock splits")
    assert row.verdict == PASS
    text = facts(row)
    assert "split 2014-06-09 7:1 not visible: empty_200 (HTTP 200)" in text
    assert "split 2020-08-31 expected 4:1" in text and "raw shows the unadjusted jump" in text
    assert "1 of 2 reference splits visible; 1 fall where no bars are returned" in text
    assert all(r["adjustment"] == "raw" for r in raw_requests(row))
    assert [r["adjustment"] for r in row.requests if r.get("comparison_only")] == ["all"]
    assert m.earliest_row().facts == ["earliest bar returned for 2015-01-02..2016-06-30: 2016-01-04 (feed sip)"]


def test_nvda_both_splits_show_the_raw_jump_and_adjusted_shows_none(run, sm_session):
    row = run().split_row("NVDA", "Recent stock splits and raw price verification")
    assert row.verdict == PASS
    assert "x4.0" in row.facts[0] and "adjustment=all x1.0" in row.facts[0]
    assert "x10.0" in row.facts[1] and "adjustment=all x1.0" in row.facts[1]
    # The bars went through the raw store under a security ID, tagged raw.
    assert {r.source for r in sm_session.query(RawPriceBar).all()} == {"alpaca:sip:raw"}


def test_split_row_fails_when_the_vendor_serves_adjusted_prices_as_raw(run):
    fake = world()
    fake.companies = [c for c in fake.companies if c.symbol_on(D(2024, 1, 2)) != "NVDA"]
    fake.companies.append(Company([("NVDA", None, None)], HISTORY_START, D(2026, 12, 2), base=800.0))  # no jump
    row = run(fake).split_row("NVDA", "Recent stock splits and raw price verification")
    assert row.verdict == FAIL and "DOES NOT match" in facts(row)


def test_split_row_is_inconclusive_when_requests_fail(run):
    fake = world()
    fake.queue.extend(FakeResponse(403, {"message": "forbidden."}) for _ in range(2))
    row = run(fake).split_row("NVDA", "Recent stock splits and raw price verification")
    assert row.verdict == INCONCLUSIVE and "error (HTTP 403)" in facts(row)


# ---------------------------------------------------------------------------
# Dividends
# ---------------------------------------------------------------------------

def test_msft_raw_is_not_dividend_adjusted_and_actions_carry_no_announcement_date(run):
    row = run().dividend_row("MSFT", "Historical dividends")
    assert row.verdict == PASS
    text = facts(row)
    assert text.count("raw is not dividend-adjusted") == 4
    assert "date fields ['ex_date', 'payable_date', 'process_date', 'record_date']" in text
    assert "declaration/announcement field: none" in text
    assert "honest known_at from the vendor: no" in text and "4 skipped, 0 mapped" in text
    ca = [r for r in row.requests if r["endpoint"] == "/v1/corporate-actions"][0]
    assert ca["records"] == 4 and ca["http_status"] == 200 and ca["types"] == "cash_dividend"


def test_dividend_row_fails_if_raw_equals_adjusted(run):
    fake = world()
    for c in fake.companies:
        c.dividends = []                 # "all" now equals raw: no step at any ex-date
    assert run(fake).dividend_row("MSFT").verdict == FAIL


# ---------------------------------------------------------------------------
# Ticker changes: one security, continuous series, stable fingerprint
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("old,new,change", [("FB", "META", "2022-06-09"), ("ANTM", "ELV", "2022-06-28"),
                                            ("SQ", "XYZ", "2025-01-21")])
def test_rename_joins_into_one_series_and_the_fingerprint_corroborates(run, sm_session, old, new, change):
    row = run().rename_row(old, new, change, "Ticker change")
    assert row.verdict == PASS, facts(row)
    text = facts(row)
    assert len(raw_requests(row)) == 12              # 2 symbols x 2 windows x 3 asof settings
    assert {r["asof"] for r in raw_requests(row)} == {"vendor-default", "-", str(D.fromisoformat(change).replace(
        day=D.fromisoformat(change).day - 1))}
    assert f"{old} before the change, asof=-: data" in text
    assert f"{old} after the change, asof=-: empty_200" in text
    assert f"{new} before the change, asof=-: empty_200" in text
    assert f"{new} before the change, asof=vendor-default: data" in text      # mapped history
    assert "0 overlapping dates): continuous" in text
    assert "match (series contains the stored first 20 raw bars); flagged=False" in text
    assert sm_session.query(SecurityReviewFlag).count() == 0
    assert sm_session.query(Security).count() == 1   # one security across the rename
    dates = [r.bar_date for r in sm_session.query(RawPriceBar).order_by(RawPriceBar.bar_date)]
    assert len(dates) == len(set(dates)) and dates[0] < D.fromisoformat(change) <= dates[-1]


def test_rename_row_fails_when_the_two_symbols_do_not_join(run):
    fake = world()
    fake.companies = [c for c in fake.companies if not any(n[0] == "FB" for n in c.names)]
    fake.companies.append(Company([("FB", None, D(2022, 6, 8))], HISTORY_START, D(2022, 6, 8)))
    fake.companies.append(Company([("META", None, None)], D(2022, 7, 5), D(2026, 12, 2)))   # a 4-week hole
    row = run(fake).rename_row("FB", "META", "2022-06-09", "Ticker change")
    assert row.verdict == FAIL and "NOT continuous" in facts(row)


def test_rename_row_flags_when_the_new_symbol_serves_other_bars_for_the_old_dates(run, sm_session):
    fake = world()
    fake.companies = [c for c in fake.companies if not any(n[0] == "FB" for n in c.names)]
    fake.companies.append(Company([("FB", None, D(2022, 6, 8))], HISTORY_START, D(2022, 6, 8)))
    fake.companies.append(Company([("META", None, None)], HISTORY_START, D(2026, 12, 2), base=7.0))
    row = run(fake).rename_row("FB", "META", "2022-06-09", "Ticker change")
    assert row.verdict == FAIL and "mismatch" in facts(row)
    assert sm_session.query(SecurityReviewFlag).count() == 1


def test_rename_row_is_inconclusive_without_the_old_symbols_bars(run):
    fake = world()
    fake.companies = [c for c in fake.companies if not any(n[0] == "FB" for n in c.names)]
    row = run(fake).rename_row("FB", "META", "2022-06-09", "Ticker change")
    assert row.verdict == INCONCLUSIVE and "cannot join" in facts(row)


# ---------------------------------------------------------------------------
# Failures and delistings
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("symbol,last_day,otc,purpose", [
    ("SIVB", "2023-03-09", "SIVBQ", "Failed company"),
    ("FRC", "2023-04-28", "FRCB", "Failed bank"),
    ("BBBY", "2023-05-02", "BBBYQ", "Bankruptcy and ticker reuse"),
    ("TWTR", "2022-10-27", None, "Acquisition and delisting"),
])
def test_failed_or_acquired_names_have_bars_to_the_last_day_and_empty_200_after(run, symbol, last_day, otc, purpose):
    row = run().failure_row(symbol, last_day, otc, purpose)
    assert row.verdict == PASS, facts(row)
    text = facts(row)
    assert f"last {last_day} close" in text
    assert "after the last bar (asof='-'): empty_200 (HTTP 200)" in text
    if symbol == "BBBY":
        # Today the string belongs to another company: the default mapping answers with ITS bars.
        assert "the default asof returns a DIFFERENT series for the same dates" in text
        assert "never use the default" in text
    else:
        assert "DIFFERENT series" not in text
    if otc:
        assert f"OTC symbol {otc} on feed sip: empty_200" in text
        assert f"OTC symbol {otc} on feed otc: data" in text
    assert f"assets/{symbol}:" in text


def test_failure_row_fails_when_a_delisted_name_has_no_bars_and_is_inconclusive_on_errors(run):
    fake = world()
    fake.companies = [c for c in fake.companies if c.names[0][0] != "TWTR"]
    row = run(fake).failure_row("TWTR", "2022-10-27", None, "Acquisition and delisting")
    assert row.verdict == FAIL and "asof=vendor-default: empty_200 (HTTP 200)" in facts(row)

    fake = world()
    fake.queue.extend(FakeResponse(429, {"message": "too many requests."},
                                   headers={"X-RateLimit-Reset": "1796399999"}) for _ in range(3))
    row = run(fake).failure_row("TWTR", "2022-10-27", None, "Acquisition and delisting")
    assert row.verdict == INCONCLUSIVE and "rate_limited (HTTP 429)" in facts(row)


def test_bbby_reuse_one_request_can_mix_two_companies_and_the_pipeline_keeps_them_apart(run, sm_session):
    row = run().reuse_row("BBBY")
    assert row.verdict == PASS, facts(row)
    text = facts(row)
    assert "asof=-: ONE response holds two eras" in text and "the request mixes the two companies" in text
    assert "asof=vendor-default: one era only" in text
    assert "asof=-: fingerprint of the first 20 bars of each era: inconclusive" in text   # different start dates
    assert "two securities kept apart" in text and "unknown (not_valid_on_date) in between" in text
    assert "bounded ingest of BBBY across both eras: unresolved_security" in text
    assert sm_session.query(RawPriceBar).count() == 0            # nothing was stored for the mixed request


def test_bbby_reuse_when_the_default_mapping_also_mixes_the_provider_refuses_the_overlap(run):
    row = run(world(mixes_reused_ticker=True)).reuse_row("BBBY")
    text = facts(row)
    assert "asof=vendor-default: error (HTTP 200)" in text       # two bars for one trading date
    assert row.requests[0]["detail"].startswith("malformed response: two bars for trading date")
    assert row.verdict == PASS and "two securities kept apart" in text


# ---------------------------------------------------------------------------
# Fictional ticker
# ---------------------------------------------------------------------------

def test_fictional_ticker_200_empty_is_empty_200_and_looks_like_a_delisted_symbol(run):
    row = run().fictional_row()
    assert row.verdict == PASS
    text = facts(row)
    assert "fictional ZQXJV: HTTP 200 -> FetchStatus.EMPTY_200; retryable=True; confirmed_absent_at_vendor=False" in text
    assert "body {'bars': {}, 'next_page_token': None}" in text
    assert "real but delisted TWTR after its last day: HTTP 200 -> FetchStatus.EMPTY_200" in text
    assert "cannot be told apart" in text
    assert "assets/ZQXJV: HTTP 404" in text and "assets endpoint: tells them apart" in text


def test_fictional_ticker_404_is_not_found(run):
    fake = world()
    fake.queue.append(FakeResponse(404, {"message": "symbol not found"}))
    row = run(fake).fictional_row()
    assert row.verdict == PASS and "HTTP 404 -> FetchStatus.NOT_FOUND" in facts(row)
    assert "return different outcomes" in facts(row)


# ---------------------------------------------------------------------------
# Whole matrix
# ---------------------------------------------------------------------------

def test_the_whole_matrix_runs_get_only_raw_only_and_reports_every_row(run):
    m = run()
    rows = m.run_all()
    assert [r.security for r in rows] == [
        "AAPL", "AAPL (earliest bar)", "NVDA", "MSFT", "FB / META", "ANTM / ELV", "SQ / XYZ",
        "SIVB", "FRC", "BBBY", "TWTR", "BBBY (ticker reuse)", "ZQXJV (fictional)"]
    assert {r.verdict for r in rows} == {PASS}
    paths = {c["path"].rsplit("/", 1)[0] if c["path"].startswith("/v2/assets/") else c["path"] for c in m.fake.calls}
    assert paths == {"/v2/stocks/bars", "/v1/corporate-actions", "/v2/assets"}
    non_raw = [c for c in m.fake.calls if c["path"] == "/v2/stocks/bars" and c["params"]["adjustment"] != "raw"]
    assert non_raw and all(c["params"]["adjustment"] == "all" for c in non_raw)   # comparison requests only
    assert len(m.fake.calls) < 200                                # inside one minute of the Basic plan quota
    table = to_markdown(rows)
    assert table.count("\n") == len(rows) + 1 and "PKFAKE" not in table and "fake-secret" not in table
    for r in rows:
        for req in r.requests:
            assert "APCA" not in str(req) and "PKFAKE" not in str(req)
