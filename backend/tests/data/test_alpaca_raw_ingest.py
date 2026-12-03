"""Bounded Alpaca raw ingest into the raw price store, and the corporate-action adapter. No network."""
from __future__ import annotations

from datetime import date, datetime

import pytest

from alpaca_fake import Company, FakeAlpaca, FakeResponse, make_http, now_fn
from app.models.security_master import RawPriceBar, SecurityReviewFlag
from data.config import FreeDataConfig
from data.ingestion.alpaca_raw import AlpacaRawIngestion, IngestBoundError, RawIngestTarget
from data.providers.ohlcv.alpaca import AlpacaRawProvider
from data.providers.ohlcv.stooq import StooqProvider
from data.providers.ohlcv.yfinance_provider import YFinanceProvider
from data.security_master.alpaca_actions import (SOURCE, SOURCE_UPPER_BOUND, KnownAtPolicy,
                                                 map_corporate_actions)
from data.security_master.corporate_actions import ActionType, CorporateActionStore
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.raw_prices import AdjustedPriceError, RawPriceStore, bars_from_frame
from data.security_master.registry import SecurityRegistry

START, END = "2024-01-02", "2024-03-28"


def world(**kw) -> FakeAlpaca:
    return FakeAlpaca([Company([("ACME", None, None)], date(2023, 6, 1), date(2026, 12, 2))], **kw)


def provider(fake, feed="sip", **kw) -> AlpacaRawProvider:
    return AlpacaRawProvider(make_http(fake, **kw), feed=feed, now=now_fn)


@pytest.fixture
def sid(sm_session):
    return SecurityRegistry(sm_session).create_security("test")


def ticker(sm_session, security_id, symbol, valid_from=None, valid_to=None):
    SecurityRegistry(sm_session).add_mapping(security_id, IdentifierMapping(
        subject_key=f"t:{security_id}", id_type=IdentifierType.TICKER, value=symbol,
        known_at=valid_to or valid_from or date(2020, 1, 1), source="test",
        validation_status=ValidationStatus.VALIDATED, valid_from=valid_from, valid_to=valid_to))


# ---------------------------------------------------------------------------
# Raw store acceptance
# ---------------------------------------------------------------------------

def test_alpaca_is_a_raw_source_and_the_adjusted_providers_still_are_not(sm_session, sid):
    res = provider(world()).fetch_daily_bars_result("ACME", START, END)
    bars, skipped = bars_from_frame(res.bars)
    store = RawPriceStore(sm_session)
    report = store.append_bars(sid, "alpaca:sip:raw", bars, price_basis=res.price_basis,
                               recorded_at=res.fetched_at)
    assert report.inserted == 63 and skipped == 0
    for other in (YFinanceProvider(), StooqProvider()):
        with pytest.raises(AdjustedPriceError):
            store.append_bars(sid, other.name, bars, price_basis=other.price_basis)


def test_ingest_stores_bars_with_feed_adjustment_and_fetch_time(sm_session, sid):
    fake = world()
    report = AlpacaRawIngestion(sm_session, provider(fake)).run([RawIngestTarget("acme", sid)], START, END)
    o = report.outcomes[0]
    assert (o.state, o.inserted, o.unchanged, o.restated) == ("stored", 63, 0, 0)
    assert (o.source_id, o.feed, o.adjustment, o.asof) == ("alpaca:sip:raw", "sip", "raw", END)
    assert (o.first_bar, o.last_bar) == ("2024-01-02", "2024-03-28") and o.fingerprint == "registered"
    rows = sm_session.query(RawPriceBar).all()
    assert len(rows) == 63 and {r.source for r in rows} == {"alpaca:sip:raw"}
    assert {r.recorded_at for r in rows} == {datetime(2026, 12, 3, 15, 0)}     # fetch time, naive UTC
    assert all(c["params"]["adjustment"] == "raw" for c in fake.calls)
    assert fake.calls[0]["params"]["asof"] == END               # the symbol as of the range, not as of today
    assert report.to_dict()["counts"] == {"stored": 1}
    AlpacaRawIngestion(sm_session, provider(fake)).run([RawIngestTarget("ACME", sid, asof="-")], START, END)
    assert fake.calls[-1]["params"]["asof"] == "-"


def test_reingest_is_idempotent_and_a_vendor_change_is_a_new_version(sm_session, sid):
    fake = world()
    ing = AlpacaRawIngestion(sm_session, provider(fake))
    ing.run([RawIngestTarget("ACME", sid)], START, END)
    again = ing.run([RawIngestTarget("ACME", sid)], START, END).outcomes[0]
    assert (again.inserted, again.unchanged, again.restated) == (0, 63, 0)
    fake.companies[0].feed_volume["sip"] = 1_000_500.0         # the vendor corrects volume
    later = ing.run([RawIngestTarget("ACME", sid)], "2024-03-01", END).outcomes[0]
    assert later.restated == 20 and later.inserted == 0
    assert sm_session.query(RawPriceBar).count() == 83
    assert len(RawPriceStore(sm_session).versions(sid, "alpaca:sip:raw", date(2024, 3, 1))) == 2


def test_iex_and_sip_are_separate_series_not_restatements(sm_session, sid):
    fake = world()
    AlpacaRawIngestion(sm_session, provider(fake)).run([RawIngestTarget("ACME", sid)], START, END)
    iex = AlpacaRawIngestion(sm_session, provider(fake, feed="iex")).run([RawIngestTarget("ACME", sid)], START, END)
    assert iex.outcomes[0].restated == 0 and iex.outcomes[0].inserted == 63
    store = RawPriceStore(sm_session)
    assert store.get_bars(sid, "alpaca:sip:raw")[0].volume != store.get_bars(sid, "alpaca:iex:raw")[0].volume


def test_unresolved_outcomes_store_nothing_and_are_reported_for_retry(sm_session, sid):
    fake = world()
    other = SecurityRegistry(sm_session).create_security("test")
    third = SecurityRegistry(sm_session).create_security("test")
    fake.queue.append(FakeResponse(200, {"bars": {}, "next_page_token": None}))
    fake.queue.append(FakeResponse(404, {"message": "not found"}))
    fake.queue.append(FakeResponse(403, {"message": "forbidden."}))
    report = AlpacaRawIngestion(sm_session, provider(fake)).run(
        [RawIngestTarget("GONE", sid), RawIngestTarget("NOPE", other), RawIngestTarget("DENY", third)], START, END)
    assert [o.state for o in report.outcomes] == ["empty_200", "not_found", "error"]
    assert report.unresolved_symbols == ["DENY", "GONE"]         # not_found is not "retry", and not "absent"
    assert sm_session.query(RawPriceBar).count() == 0


def test_ticker_is_resolved_through_the_registry_and_no_id_is_ever_created(sm_session, sid):
    fake = world()
    ing = AlpacaRawIngestion(sm_session, provider(fake))
    unknown = ing.run([RawIngestTarget("ACME")], START, END).outcomes[0]
    assert unknown.state == "unresolved_security" and "no_mapping" in unknown.detail and fake.calls == []
    ticker(sm_session, sid, "ACME", valid_from=date(2020, 1, 1))
    ok = ing.run([RawIngestTarget("ACME")], START, END).outcomes[0]
    assert ok.state == "stored" and ok.security_id == sid
    missing = ing.run([RawIngestTarget("ACME", "QS999999999")], START, END).outcomes[0]
    assert missing.state == "unresolved_security"


def test_a_range_that_spans_two_owners_of_a_ticker_is_refused(sm_session, sid):
    newer = SecurityRegistry(sm_session).create_security("test")
    ticker(sm_session, sid, "ACME", valid_to=date(2024, 1, 31))
    ticker(sm_session, newer, "ACME", valid_from=date(2024, 3, 1))
    fake = world()
    o = AlpacaRawIngestion(sm_session, provider(fake)).run([RawIngestTarget("ACME")], START, END).outcomes[0]
    assert o.state == "unresolved_security" and sid in o.detail and newer in o.detail
    assert fake.calls == [] and sm_session.query(RawPriceBar).count() == 0


def test_bounds_refuse_anything_that_looks_like_a_backfill(sm_session, sid):
    ing = AlpacaRawIngestion(sm_session, provider(world()), max_symbols=2, max_span_days=100)
    with pytest.raises(IngestBoundError):
        ing.run([RawIngestTarget(s, sid) for s in ("A", "B", "C")], START, END)
    with pytest.raises(IngestBoundError):
        ing.run([RawIngestTarget("A", sid)], "2020-01-01", END)
    with pytest.raises(IngestBoundError):
        ing.run([RawIngestTarget("A", sid), RawIngestTarget("a", sid)], START, END)
    with pytest.raises(IngestBoundError):
        ing.run([RawIngestTarget("A", sid)], END, START)


def test_a_fingerprint_mismatch_blocks_the_append_and_raises_a_flag(sm_session, sid):
    fake = world()
    ing = AlpacaRawIngestion(sm_session, provider(fake))
    ing.run([RawIngestTarget("ACME", sid)], START, END)
    # The ticker now returns a different company's bars for the same dates.
    fake.companies[0] = Company([("ACME", None, None)], date(2023, 6, 1), date(2026, 12, 2), base=17.0)
    full = ing.run([RawIngestTarget("ACME", sid)], START, END).outcomes[0]
    assert full.state == "fingerprint_mismatch" and full.inserted == 0 and not full.retryable
    partial = ing.run([RawIngestTarget("ACME", sid)], "2024-01-10", "2024-01-12").outcomes[0]
    assert partial.state == "fingerprint_mismatch"
    assert sm_session.query(SecurityReviewFlag).count() == 2
    assert sm_session.query(RawPriceBar).count() == 63          # nothing from the other company
    later = ing.run([RawIngestTarget("ACME", sid)], "2024-06-03", "2024-06-28").outcomes[0]
    assert later.state == "stored" and "does not touch the fingerprint window" in later.fingerprint


def test_config_has_the_raw_cache_dir_in_the_ignored_raw_tree():
    cfg = FreeDataConfig()
    assert cfg.raw_ohlcv_alpaca.endswith("data/raw/ohlcv/alpaca") and cfg.alpaca_raw_feed == "sip"


# ---------------------------------------------------------------------------
# Corporate actions: known_at is first-hand or explicitly an upper bound
# ---------------------------------------------------------------------------

PAGE = {"corporate_actions": {
    "forward_splits": [{"id": "s1", "symbol": "ACME", "ex_date": "2024-06-10", "record_date": "2024-06-06",
                        "payable_date": "2024-06-07", "process_date": "2024-06-10", "old_rate": 1, "new_rate": 10}],
    "reverse_splits": [{"id": "s2", "symbol": "ACME", "ex_date": "2025-02-03", "process_date": "2025-02-03",
                        "old_rate": 20, "new_rate": 1}],
    "cash_dividends": [{"id": "d1", "symbol": "ACME", "ex_date": "2024-08-15", "record_date": "2024-08-15",
                        "payable_date": "2024-09-12", "process_date": "2024-09-12", "rate": 0.75,
                        "special": False, "foreign": False, "currency": "USD"}],
    "name_changes": [{"id": "n1", "old_symbol": "ACME", "new_symbol": "ACMX", "process_date": "2025-01-21"}],
    "cash_mergers": [{"id": "m1", "acquiree_symbol": "ACME", "acquirer_symbol": "", "effective_date": "2025-10-28",
                      "process_date": "2025-10-28", "rate": 54.2}],
    "worthless_removals": [{"id": "w1", "symbol": "ACME", "process_date": "2025-09-29"}],
    "spin_offs": [{"id": "x1", "source_symbol": "ACME", "new_symbol": "KID", "ex_date": "2024-04-02",
                   "source_rate": 1, "new_rate": 0.25}],
}, "next_page_token": None}


def test_no_vendor_date_is_an_announcement_date():
    keys = {k for records in PAGE["corporate_actions"].values() for r in records for k in r}
    assert not [k for k in keys if "declar" in k or "announc" in k]


def test_history_seen_after_the_fact_is_not_recorded_by_default():
    report = map_corporate_actions([PAGE], observed_on=date(2026, 12, 3))
    assert report.mapped == []
    assert report.skipped == {"seen after its effective date: no honest known_at": 6,
                              "unsupported type: worthless_removals": 1}


def test_an_upcoming_action_is_known_from_the_day_it_was_observed(sm_session, sid):
    report = map_corporate_actions([PAGE], observed_on=date(2024, 5, 28))
    by_key = {m.record.action_key: m.record for m in report.mapped}
    assert set(by_key) == {"alpaca:s1", "alpaca:s2", "alpaca:d1", "alpaca:n1", "alpaca:m1"}   # x1 was 2024-04-02
    split = by_key["alpaca:s1"]
    assert (split.action_type, split.ratio, split.effective_date, split.known_at, split.source) == (
        ActionType.SPLIT, 10.0, date(2024, 6, 10), date(2024, 5, 28), SOURCE)
    assert by_key["alpaca:s2"].ratio == pytest.approx(0.05)
    assert by_key["alpaca:d1"].cash_amount == 0.75 and by_key["alpaca:d1"].effective_date == date(2024, 8, 15)
    assert (by_key["alpaca:n1"].old_symbol, by_key["alpaca:n1"].new_symbol) == ("ACME", "ACMX")
    assert by_key["alpaca:m1"].action_type is ActionType.MERGER and by_key["alpaca:m1"].cash_amount == 54.2

    store = CorporateActionStore(sm_session)
    for m in report.mapped:
        store.record(sid, m.record)
    assert [a.action_key for a in store.known_as_of(sid, date(2024, 5, 27))] == []
    assert len(store.known_as_of(sid, date(2024, 5, 28))) == 5


def test_the_upper_bound_is_opt_in_and_says_what_it_is():
    report = map_corporate_actions([PAGE], observed_on=date(2026, 12, 3),
                                   policy=KnownAtPolicy.EFFECTIVE_DATE_UPPER_BOUND)
    assert len(report.mapped) == 6 and report.skipped == {"unsupported type: worthless_removals": 1}
    for m in report.mapped:
        assert m.record.known_at == m.record.effective_date
        assert m.record.source == SOURCE_UPPER_BOUND and "upper bound" in m.record.note
    spin = next(m.record for m in report.mapped if m.record.action_type is ActionType.SPIN_OFF)
    assert spin.distribution_value is None and "value not provided" in spin.note


def test_incomplete_records_are_counted_not_guessed():
    page = {"corporate_actions": {
        "forward_splits": [{"id": "a", "symbol": "ACME", "ex_date": "2030-01-02", "old_rate": 0, "new_rate": 2},
                           {"symbol": "ACME", "ex_date": "2030-01-02", "old_rate": 1, "new_rate": 2}],
        "cash_dividends": [{"id": "b", "symbol": "ACME", "rate": 0.1}],
    }}
    report = map_corporate_actions([page], observed_on=date(2026, 12, 3))
    assert report.mapped == []
    assert report.skipped == {"incomplete record: forward_splits": 2,
                              "no symbol or effective date: cash_dividends": 1}
