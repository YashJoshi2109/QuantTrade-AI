"""Exchange halt feeds and symbol directories: parsed offline, attached to securities only when
the symbol resolves, handed to QualityStore as typed events. Symbols and names are invented."""
from __future__ import annotations

from datetime import date, time

import pytest

from data.providers.identifiers.exchange_halts import (KIND_OTHER, KIND_REGULATORY, KIND_VOLATILITY,
                                                       SOURCE_NASDAQ_LISTED, ExchangeDownloader, ExchangeFetchError,
                                                       ExchangeHaltProvider, halt_evidence, nasdaq_halts_url,
                                                       parse_nasdaq_halts_rss, parse_nyse_halts_csv,
                                                       parse_symbol_directory)
from data.security_master.halt_quality import apply_halts, halt_span, record_listing_evidence
from data.security_master.quality import ANY_SOURCE, CoverageStatus, QualityEventType, QualityStore
from data.security_master.status import HistoryStatus, StatusStore
from evidence_fakes import ev_session, make_security, nasdaq_halts_rss, nyse_halts_csv  # noqa: F401

RSS = nasdaq_halts_rss([
    ("FAKE", "Fixture Widgets Inc", "Q", "T1", "03/14/2024", "09:10:00", "03/14/2024", "10:30:00"),
    ("FAKE", "Fixture Widgets Inc", "Q", "T1", "03/14/2024", "09:10:00", "", ""),        # same halt, earlier item
    ("FAKE", "Fixture Widgets Inc", "Q", "LUDP", "03/14/2024", "14:01:02", "03/14/2024", "14:06:02"),
    ("SLEP", "Sleepy Holdings Corp", "Q", "H10", "03/14/2024", "08:00:00", "03/19/2024", "09:45:00"),
    ("NOPE", "Unknown Fixture Co", "N", "M1", "03/14/2024", "11:00:00", "", ""),
    ("", "No Symbol", "Q", "T1", "03/14/2024", "09:00:00", "", ""),
])
DIRECTORY = ("Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
             "FAKE|Fixture Widgets Inc - Common Stock|Q|N|D|100|N|N\n"
             "ZZZT|Test Fixture|Q|Y|N|100|N|N\n"
             "NOPE|Unknown Fixture Co|Q|N|N|100|N|N\n"
             "File Creation Time: 0603202417:03|||||||\n")


def test_the_nasdaq_feed_keeps_one_record_per_halt_with_its_resumption():
    halts = parse_nasdaq_halts_rss(RSS)
    assert [(h.symbol, h.reason) for h in halts] == [("SLEP", "H10"), ("FAKE", "T1"), ("NOPE", "M1"),
                                                     ("FAKE", "LUDP")]
    t1 = halts[1]
    assert t1.resumed and t1.resume_time == time(10, 30) and t1.knowable_at == date(2024, 3, 14)
    assert [h.kind for h in halts] == [KIND_REGULATORY, KIND_REGULATORY, KIND_OTHER, KIND_VOLATILITY]
    with pytest.raises(ValueError, match="DTD"):
        parse_nasdaq_halts_rss(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><rss/>')


def test_the_nyse_download_keeps_the_row_with_the_resumption():
    halts = parse_nyse_halts_csv(nyse_halts_csv([
        ("2024-03-14", "09:10:00", "FAKE", '"Fixture Widgets Inc"', "NYSE", "News pending", "", ""),
        ("2024-03-14", "09:10:00", "FAKE", '"Fixture Widgets Inc"', "NYSE", "News pending", "2024-03-14", "10:30:00"),
        ("2024-03-14", "13:00:00", "FAKE", '"Fixture Widgets Inc"', "NYSE", "LULD pause", "2024-03-14", "13:05:00"),
    ]))
    assert len(halts) == 2 and halts[0].resumed and halts[0].kind == KIND_REGULATORY
    assert halts[1].kind == KIND_VOLATILITY


def test_halt_evidence_and_spans_never_state_a_resumption_before_it_happened():
    ev = {e.symbol + e.reason: e for e in halt_evidence(parse_nasdaq_halts_rss(RSS))}
    assert ev["SLEPH10"].full_session is True and ev["FAKET1"].full_session is False
    assert halt_span(ev["FAKET1"]) == (date(2024, 3, 14), date(2024, 3, 14), date(2024, 3, 14))
    assert halt_span(ev["SLEPH10"]) == (date(2024, 3, 14), date(2024, 3, 19), date(2024, 3, 19))
    assert halt_span(ev["NOPEM1"]) == (date(2024, 3, 14), date(2024, 3, 14), date(2024, 3, 14))


def test_a_symbol_directory_is_evidence_for_its_creation_date_only():
    rows = parse_symbol_directory(DIRECTORY, SOURCE_NASDAQ_LISTED)
    assert {r.snapshot_date for r in rows} == {date(2024, 6, 3)} and rows[0].financial_status == "D"
    assert rows[1].test_issue
    with pytest.raises(ValueError, match="no date"):
        parse_symbol_directory(DIRECTORY.rsplit("File", 1)[0], SOURCE_NASDAQ_LISTED)


def test_the_downloader_is_offline_in_tests_and_caches(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    with pytest.raises(ExchangeFetchError, match="disabled in tests"):
        ExchangeDownloader().get(nasdaq_halts_url(date(2024, 3, 14)), "x.xml")
    calls = []
    dl = ExchangeDownloader(str(tmp_path), fetch=lambda url: calls.append(url) or RSS)
    p = ExchangeHaltProvider(dl)
    assert len(p.nasdaq_halts(date(2024, 3, 14))) == 4 and len(p.nasdaq_halts(date(2024, 3, 14))) == 4
    assert calls == [nasdaq_halts_url(date(2024, 3, 14))]
    assert calls[0].endswith("&haltdate=03142024")


@pytest.fixture
def listed(ev_session):
    fake = make_security(ev_session, "99000810", "FAKE", date(2023, 1, 3))
    slep = make_security(ev_session, "99000820", "SLEP", date(2023, 1, 3))
    return ev_session, fake, slep


def test_halts_become_informational_trading_halt_events(listed):
    s, fake, slep = listed
    rep = apply_halts(s, halt_evidence(parse_nasdaq_halts_rss(RSS)))
    assert [h.symbol for h, _ in rep.unresolved] == ["NOPE"] and "no_mapping" in rep.unresolved[0][1]
    q = QualityStore(s)
    fake_events = q.events(fake, event_type=QualityEventType.TRADING_HALT)
    assert len(fake_events) == 1                               # the pause and the news halt of one day: one event
    e = fake_events[0]
    assert e.source == ANY_SOURCE and not e.blocking and len(e.evidence["halts"]) == 2
    assert "regulatory_halt" in e.reason
    slep_event, = q.events(slep, event_type=QualityEventType.TRADING_HALT)
    assert (slep_event.start, slep_event.end, slep_event.known_at) == (date(2024, 3, 14), date(2024, 3, 19),
                                                                       date(2024, 3, 19))
    assert q.events(slep, as_of=date(2024, 3, 18)) == []       # its length was not public before it resumed
    assert apply_halts(s, halt_evidence(parse_nasdaq_halts_rss(RSS))).unchanged == 2
    # informational: it never makes a covered interval uncovered
    answer = q.query(fake, "fixture:raw", date(2024, 3, 14), date(2024, 3, 14), as_of=date(2024, 6, 1))
    assert answer.status is CoverageStatus.UNKNOWN and answer.informational_events and not answer.blocking_events


def test_a_resumed_halt_supersedes_the_one_day_view_and_blocking_is_opt_in(listed):
    s, _, slep = listed
    first = nasdaq_halts_rss([("SLEP", "Sleepy Holdings Corp", "Q", "H10", "03/14/2024", "08:00:00", "", "")])
    apply_halts(s, halt_evidence(parse_nasdaq_halts_rss(first)))
    later = apply_halts(s, halt_evidence(parse_nasdaq_halts_rss(RSS)), blocking_kinds={"regulatory_halt"})
    assert len(later.superseded) == 1
    q = QualityStore(s)
    on_15th = q.events(slep, as_of=date(2024, 3, 15), open_only=True)
    assert [(e.start, e.end) for e in on_15th] == [(date(2024, 3, 14), date(2024, 3, 14))]
    now = q.events(slep, as_of=date(2024, 3, 20), open_only=True)
    assert [(e.start, e.end, e.blocking) for e in now] == [(date(2024, 3, 14), date(2024, 3, 19), True)]
    blocked = q.query(slep, "fixture:raw", date(2024, 3, 15), date(2024, 3, 15), as_of=date(2024, 3, 20))
    assert blocked.status is CoverageStatus.NOT_COVERED


def test_a_halt_is_not_attached_before_the_ticker_mapping_was_known(ev_session):
    sid = make_security(ev_session, "99000810", "FAKE", date(2023, 1, 3), known=date(2024, 5, 1))
    apply_halts(ev_session, halt_evidence(parse_nasdaq_halts_rss(RSS)))
    e, = QualityStore(ev_session).events(sid, event_type=QualityEventType.TRADING_HALT)
    assert e.known_at == date(2024, 5, 1)


def test_listing_rows_are_active_evidence_on_their_date(listed):
    s, fake, _ = listed
    rep = record_listing_evidence(s, parse_symbol_directory(DIRECTORY, SOURCE_NASDAQ_LISTED))
    assert rep.recorded == [(fake, "FAKE")]
    assert {why.split(":")[0] for _, why in rep.skipped} == {"test issue", "symbol NOPE on 2024-06-03"}
    st = StatusStore(s).status_as_of(fake, date(2024, 6, 3))
    assert st.status is HistoryStatus.ACTIVE and "financial status D" in st.note
    assert StatusStore(s).status_as_of(fake, date(2024, 6, 2)).status is HistoryStatus.UNRESOLVED
    assert record_listing_evidence(s, parse_symbol_directory(DIRECTORY, SOURCE_NASDAQ_LISTED)).unchanged == 1
