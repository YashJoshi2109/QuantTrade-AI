"""History-status classification, terminal return basis, universe query and adapters."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Dict, Optional

import pandas as pd
import pytest

from app.models.security_master import ImmutableRecordError, SecurityStatusEvidence
from data.providers.outcome import FetchResult, FetchStatus
from data.security_master.adapters import (BacktestEvidenceRow, BacktestHistoryAdapter, BacktestStatusRow,
                                           apply_delisting_evidence, mappings_from_discovery_records,
                                           status_evidence_from_delisting_record)
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.raw_prices import RawBar, RawPriceStore
from data.security_master.registry import ResolutionOutcome, SecurityRegistry
from data.security_master.status import (TERMINAL_BASIS_PRIORITY, HistoryStatus, StatusEvidence, StatusStore,
                                         TerminalReturnBasis, evidence_from_fetch, universe_as_of)

SRC = "vendor"
B = TerminalReturnBasis
CUSIP_AAPL, CUSIP_MSFT, CUSIP_META = "037833100", "594918104", "30303M102"
CUSIP_GOOGL, CUSIP_GOOG = "02079K305", "02079K107"


@pytest.fixture
def sid(sm_session):
    return SecurityRegistry(sm_session).create_security("test")


def last_close(session, sid, close=8.0, d=date(2024, 3, 28)):
    RawPriceStore(session).append_bars(sid, SRC, [RawBar(d, close, close, close, close, 100.0)],
                                       price_basis="raw", recorded_at=datetime(2024, 3, 28, 22))


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

def test_the_six_statuses_and_the_basis_priority_order():
    assert {s.value for s in HistoryStatus} == {
        "active", "missing_data", "delisted", "acquired_merged", "bankrupt", "unresolved"}
    assert [b.value for b in TERMINAL_BASIS_PRIORITY] == [
        "verified_delisting_return", "final_trading_price", "shareholder_recovery_value", "unavailable"]


def test_default_is_unresolved_with_no_evidence(sm_session, sid):
    st = StatusStore(sm_session).status_as_of(sid, date(2024, 6, 3))
    assert st.status is HistoryStatus.UNRESOLVED and st.unresolved
    assert st.evidence_source is None and st.evidence_date is None
    assert not st.is_terminal and not st.confirmed_failure
    assert st.terminal.basis is B.NOT_APPLICABLE and st.terminal.value is None
    with pytest.raises(KeyError):
        StatusStore(sm_session).status_as_of("QS999999999", date(2024, 6, 3))


def test_evidence_requires_a_source_and_a_date():
    with pytest.raises(ValueError):
        StatusEvidence(HistoryStatus.DELISTED, "", date(2024, 4, 1))
    with pytest.raises(ValueError):
        StatusEvidence(HistoryStatus.DELISTED, "src", None)
    with pytest.raises(ValueError):
        StatusEvidence(HistoryStatus.ACTIVE, "src", datetime(2024, 4, 1))


def test_terminal_return_fields_are_validated_per_basis():
    d = date(2024, 4, 1)
    bad = [
        dict(status=HistoryStatus.ACTIVE, terminal_basis=B.UNAVAILABLE),
        dict(status=HistoryStatus.ACTIVE, terminal_value_per_share=1.0),
        dict(status=HistoryStatus.MISSING_DATA, terminal_return=-1.0),
        dict(status=HistoryStatus.DELISTED, terminal_basis=B.NOT_APPLICABLE),
        dict(status=HistoryStatus.DELISTED, terminal_basis=B.VERIFIED_DELISTING_RETURN),
        dict(status=HistoryStatus.DELISTED, terminal_basis=B.VERIFIED_DELISTING_RETURN, terminal_return=-0.5),
        dict(status=HistoryStatus.DELISTED, terminal_basis=B.VERIFIED_DELISTING_RETURN, terminal_return=-1.5,
             effective_date=d),
        dict(status=HistoryStatus.DELISTED, terminal_basis=B.FINAL_TRADING_PRICE),
        dict(status=HistoryStatus.DELISTED, terminal_basis=B.FINAL_TRADING_PRICE, terminal_value_per_share=0.0),
        dict(status=HistoryStatus.BANKRUPT, terminal_basis=B.SHAREHOLDER_RECOVERY_VALUE,
             terminal_value_per_share=-1.0),
        dict(status=HistoryStatus.BANKRUPT, terminal_basis=B.UNAVAILABLE, terminal_value_per_share=0.0),
        dict(status=HistoryStatus.ACQUIRED_MERGED, failure_confirmed=True),
        dict(status=HistoryStatus.ACTIVE, failure_confirmed=True),
    ]
    for kw in bad:
        with pytest.raises(ValueError):
            StatusEvidence(evidence_source="src", evidence_date=d, **kw)
    # Defaults: terminal -> unavailable, non-terminal -> not_applicable.
    assert StatusEvidence(HistoryStatus.BANKRUPT, "src", d).terminal_basis is B.UNAVAILABLE
    assert StatusEvidence(HistoryStatus.ACTIVE, "src", d).terminal_basis is B.NOT_APPLICABLE


def test_status_as_of_reads_only_evidence_dated_on_or_before(sm_session, sid):
    store = StatusStore(sm_session)
    store.record(sid, StatusEvidence(HistoryStatus.ACTIVE, "ohlcv:vendor:data", date(2024, 1, 5)))
    store.record(sid, StatusEvidence(HistoryStatus.DELISTED, "exchange-notice", date(2024, 4, 1),
                                     effective_date=date(2024, 3, 29)))
    assert store.status_as_of(sid, date(2024, 1, 4)).status is HistoryStatus.UNRESOLVED
    assert store.status_as_of(sid, date(2024, 3, 31)).status is HistoryStatus.ACTIVE
    late = store.status_as_of(sid, date(2024, 4, 1))
    assert late.status is HistoryStatus.DELISTED and late.is_terminal
    assert (late.evidence_source, late.evidence_date, late.effective_date) == (
        "exchange-notice", date(2024, 4, 1), date(2024, 3, 29))
    assert len(store.history(sid, date(2024, 12, 31))) == 2


def test_failed_fetches_and_missing_data_never_override_a_confirmed_terminal_status(sm_session, sid):
    store = StatusStore(sm_session)
    store.record(sid, StatusEvidence(HistoryStatus.BANKRUPT, "court-docket", date(2024, 4, 1)))
    store.record(sid, StatusEvidence(HistoryStatus.UNRESOLVED, "ohlcv:vendor:error", date(2024, 5, 1)))
    store.record(sid, StatusEvidence(HistoryStatus.MISSING_DATA, "ohlcv:vendor:not_found", date(2024, 5, 2)))
    assert store.status_as_of(sid, date(2024, 6, 3)).status is HistoryStatus.BANKRUPT
    # A later positive record can correct a wrong terminal call.
    store.record(sid, StatusEvidence(HistoryStatus.ACTIVE, "relisting-notice", date(2024, 7, 1)))
    assert store.status_as_of(sid, date(2024, 7, 1)).status is HistoryStatus.ACTIVE
    assert store.status_as_of(sid, date(2024, 6, 30)).status is HistoryStatus.BANKRUPT


def test_unresolved_evidence_does_not_replace_active_but_missing_data_does(sm_session, sid):
    store = StatusStore(sm_session)
    store.record(sid, StatusEvidence(HistoryStatus.UNRESOLVED, "ohlcv:vendor:empty_200", date(2024, 1, 2)))
    first = store.status_as_of(sid, date(2024, 1, 2))
    assert first.status is HistoryStatus.UNRESOLVED and first.evidence_source == "ohlcv:vendor:empty_200"
    store.record(sid, StatusEvidence(HistoryStatus.ACTIVE, "ohlcv:vendor:data", date(2024, 1, 3)))
    store.record(sid, StatusEvidence(HistoryStatus.UNRESOLVED, "ohlcv:vendor:rate_limited", date(2024, 1, 4)))
    assert store.status_as_of(sid, date(2024, 1, 4)).status is HistoryStatus.ACTIVE
    store.record(sid, StatusEvidence(HistoryStatus.MISSING_DATA, "ohlcv:vendor:data", date(2024, 3, 1)))
    assert store.status_as_of(sid, date(2024, 3, 1)).status is HistoryStatus.MISSING_DATA


def test_confirmed_failure_is_distinct_from_unresolved_and_from_a_bare_delisting(sm_session):
    reg, store = SecurityRegistry(sm_session), StatusStore(sm_session)
    ids = {k: reg.create_security("test") for k in
           ("none", "missing", "form25", "failed", "bankrupt", "acquired")}
    d = date(2024, 4, 1)
    store.record(ids["missing"], StatusEvidence(HistoryStatus.MISSING_DATA, "ohlcv:vendor:not_found", d))
    store.record(ids["form25"], StatusEvidence(HistoryStatus.DELISTED, "edgar:form_25", d))
    store.record(ids["failed"], StatusEvidence(HistoryStatus.DELISTED, "exchange-deficiency-notice", d,
                                               failure_confirmed=True))
    store.record(ids["bankrupt"], StatusEvidence(HistoryStatus.BANKRUPT, "court-docket", d))
    store.record(ids["acquired"], StatusEvidence(HistoryStatus.ACQUIRED_MERGED, "merger-8k", d))
    got = {k: store.status_as_of(v, d) for k, v in ids.items()}
    assert {k: s.confirmed_failure for k, s in got.items()} == {
        "none": False, "missing": False, "form25": False, "failed": True, "bankrupt": True, "acquired": False}
    assert {k: s.is_terminal for k, s in got.items()} == {
        "none": False, "missing": False, "form25": True, "failed": True, "bankrupt": True, "acquired": True}
    assert [k for k, s in got.items() if s.unresolved] == ["none"]
    # Every terminal one has a source; unavailable is explicit, not None.
    for k in ("form25", "failed", "bankrupt", "acquired"):
        assert got[k].evidence_source and got[k].terminal.basis is B.UNAVAILABLE
        assert got[k].terminal.value is None and not got[k].terminal.available


def test_failure_confirmation_can_arrive_in_a_later_evidence_row(sm_session, sid):
    store = StatusStore(sm_session)
    store.record(sid, StatusEvidence(HistoryStatus.DELISTED, "edgar:form_25", date(2024, 4, 1)))
    assert not store.status_as_of(sid, date(2024, 4, 1)).confirmed_failure
    store.record(sid, StatusEvidence(HistoryStatus.DELISTED, "exchange-deficiency-notice", date(2024, 4, 9),
                                     failure_confirmed=True))
    assert not store.status_as_of(sid, date(2024, 4, 8)).confirmed_failure
    assert store.status_as_of(sid, date(2024, 4, 9)).confirmed_failure


def test_status_rows_are_append_only(sm_session, sid):
    StatusStore(sm_session).record(sid, StatusEvidence(HistoryStatus.ACTIVE, "src", date(2024, 1, 5)))
    sm_session.commit()
    sm_session.query(SecurityStatusEvidence).one().status = "delisted"
    with pytest.raises(ImmutableRecordError):
        sm_session.flush()
    sm_session.rollback()


# ---------------------------------------------------------------------------
# Terminal return basis
# ---------------------------------------------------------------------------

def test_terminal_basis_priority_and_computation(sm_session, sid):
    last_close(sm_session, sid, 8.0)
    store = StatusStore(sm_session)
    gone = date(2024, 3, 29)
    store.record(sid, StatusEvidence(HistoryStatus.DELISTED, "form-25", date(2024, 4, 1), effective_date=gone))
    t = store.status_as_of(sid, date(2024, 4, 1), SRC).terminal
    assert t.basis is B.UNAVAILABLE and t.value is None and t.evidence_source == "form-25"

    store.record(sid, StatusEvidence(HistoryStatus.DELISTED, "liquidation-notice", date(2024, 4, 5),
                                     effective_date=gone, terminal_basis=B.SHAREHOLDER_RECOVERY_VALUE,
                                     terminal_value_per_share=2.0))
    t = store.status_as_of(sid, date(2024, 4, 5), SRC).terminal
    assert t.basis is B.SHAREHOLDER_RECOVERY_VALUE and t.value == pytest.approx(2.0 / 8.0 - 1)
    assert (t.value_per_share, t.reference_close, t.reference_date) == (2.0, 8.0, date(2024, 3, 28))
    assert t.evidence_source == "liquidation-notice"

    store.record(sid, StatusEvidence(HistoryStatus.DELISTED, "otc-quote", date(2024, 4, 8), effective_date=gone,
                                     terminal_basis=B.FINAL_TRADING_PRICE, terminal_value_per_share=6.0))
    t = store.status_as_of(sid, date(2024, 4, 8), SRC).terminal
    assert t.basis is B.FINAL_TRADING_PRICE and t.value == pytest.approx(-0.25)

    store.record(sid, StatusEvidence(HistoryStatus.DELISTED, "verified-file", date(2024, 4, 20),
                                     effective_date=gone, terminal_basis=B.VERIFIED_DELISTING_RETURN,
                                     terminal_return=-0.30))
    t = store.status_as_of(sid, date(2024, 4, 20), SRC).terminal
    assert t.basis is B.VERIFIED_DELISTING_RETURN and t.value == -0.30 and t.evidence_source == "verified-file"
    # Earlier as-of dates still give what was known then.
    assert store.status_as_of(sid, date(2024, 4, 7), SRC).terminal.basis is B.SHAREHOLDER_RECOVERY_VALUE
    assert len(store.terminal_evidence(sid, date(2024, 4, 20))) == 3


def test_price_based_basis_without_a_raw_close_is_reported_unavailable_with_the_reason(sm_session, sid):
    store = StatusStore(sm_session)
    store.record(sid, StatusEvidence(HistoryStatus.DELISTED, "otc-quote", date(2024, 4, 8),
                                     terminal_basis=B.FINAL_TRADING_PRICE, terminal_value_per_share=6.0))
    for source in (None, SRC):          # no vendor named, or a vendor with no bars
        t = store.status_as_of(sid, date(2024, 4, 8), source).terminal
        assert t.basis is B.UNAVAILABLE and t.value is None
        assert "no raw close" in t.detail and "final_trading_price=6.0" in t.detail


# ---------------------------------------------------------------------------
# Fetch outcomes as evidence
# ---------------------------------------------------------------------------

def _data(last: str) -> FetchResult:
    df = pd.DataFrame({"symbol": "X", "date": pd.to_datetime(["2024-05-01", last]), "open": [1.0, 1.0],
                       "high": [1.0, 1.0], "low": [1.0, 1.0], "close": [1.0, 1.0], "volume": [1.0, 1.0],
                       "source": "t"})
    return FetchResult(FetchStatus.DATA, "vendor", "X", bars=df)


def test_fetch_outcome_is_never_evidence_of_a_terminal_status():
    today = date(2024, 6, 10)
    fresh = evidence_from_fetch(_data("2024-06-07"), today)
    assert fresh.status is HistoryStatus.ACTIVE and fresh.evidence_date == date(2024, 6, 7)
    assert fresh.evidence_source == "ohlcv:vendor:data"

    stale = evidence_from_fetch(_data("2024-05-20"), today)
    assert stale.status is HistoryStatus.MISSING_DATA and "cause not established" in stale.note
    assert evidence_from_fetch(_data("2024-05-20"), today, active_max_stale_days=30).status is HistoryStatus.ACTIVE

    not_found = evidence_from_fetch(FetchResult(FetchStatus.NOT_FOUND, "vendor", "X", http_status=404), today)
    assert not_found.status is HistoryStatus.MISSING_DATA and "not proof of absence" in not_found.note

    for status in (FetchStatus.EMPTY_200, FetchStatus.RATE_LIMITED, FetchStatus.ERROR):
        ev = evidence_from_fetch(FetchResult(status, "vendor", "X", detail="d"), today)
        assert ev.status is HistoryStatus.UNRESOLVED and ev.evidence_source == f"ohlcv:vendor:{status.value}"

    seen = {evidence_from_fetch(r, today).status for r in (
        _data("2024-06-07"), _data("2024-01-02"), FetchResult(FetchStatus.NOT_FOUND, "v", "X"),
        FetchResult(FetchStatus.EMPTY_200, "v", "X"), FetchResult(FetchStatus.ERROR, "v", "X"))}
    assert not seen & {HistoryStatus.DELISTED, HistoryStatus.ACQUIRED_MERGED, HistoryStatus.BANKRUPT}


# ---------------------------------------------------------------------------
# Universe query (survivorship gate)
# ---------------------------------------------------------------------------

def _universe(session):
    reg, store = SecurityRegistry(session), StatusStore(session)
    k = date(2015, 1, 2)

    def listed(subject, cusip, ticker, start, end=None, status=ValidationStatus.VALIDATED):
        report = reg.ingest([
            IdentifierMapping(subject, IdentifierType.CUSIP, cusip, k, "fake", ValidationStatus.VALIDATED),
            IdentifierMapping(subject, IdentifierType.TICKER, ticker, k, "fake", status, valid_from=start,
                              valid_to=end),
        ])
        return report.created[0][1]

    ids = {
        "alive": listed("a", CUSIP_AAPL, "ALIV", date(2010, 1, 4)),
        "failed": listed("b", CUSIP_MSFT, "FAIL", date(2010, 1, 4), date(2020, 3, 31)),
        "bought": listed("c", CUSIP_META, "BGHT", date(2012, 5, 18), date(2021, 6, 30)),
        "quiet": listed("d", CUSIP_GOOGL, "QUIT", date(2014, 4, 3)),
        "later": listed("e", CUSIP_GOOG, "LATR", date(2022, 1, 3)),
    }
    store.record(ids["alive"], StatusEvidence(HistoryStatus.ACTIVE, "ohlcv:vendor:data", date(2024, 6, 7)))
    store.record(ids["alive"], StatusEvidence(HistoryStatus.ACTIVE, "ohlcv:vendor:data", date(2016, 1, 4)))
    store.record(ids["failed"], StatusEvidence(HistoryStatus.BANKRUPT, "court-docket", date(2020, 4, 2),
                                               effective_date=date(2020, 3, 31)))
    store.record(ids["bought"], StatusEvidence(HistoryStatus.ACQUIRED_MERGED, "merger-8k", date(2021, 7, 1),
                                               effective_date=date(2021, 6, 30)))
    return ids


def test_universe_as_of_counts_every_status_including_zero(sm_session):
    ids = _universe(sm_session)
    snap = universe_as_of(sm_session, date(2016, 1, 4))
    assert {m.security_id for m in snap.members} == {ids["alive"], ids["failed"], ids["bought"], ids["quiet"]}
    assert snap.status_counts == {"active": 1, "missing_data": 0, "delisted": 0, "acquired_merged": 0,
                                  "bankrupt": 0, "unresolved": 3}
    assert snap.n_total == 4 and snap.n_terminal == 0 and not snap.includes_delisted
    assert (snap.membership_date, snap.status_as_of) == (date(2016, 1, 4), date(2016, 1, 4))


def test_universe_gate_sees_later_delistings_of_past_members(sm_session):
    ids = _universe(sm_session)
    snap = universe_as_of(sm_session, date(2016, 1, 4), status_as_of=date(2024, 6, 10))
    assert snap.status_counts == {"active": 1, "missing_data": 0, "delisted": 0, "acquired_merged": 1,
                                  "bankrupt": 1, "unresolved": 1}
    assert snap.includes_delisted and snap.n_terminal == 2
    assert snap.n_confirmed_failures == 1 and snap.n_unresolved == 1
    by_id = {m.security_id: m for m in snap.members}
    assert by_id[ids["failed"]].evidence_source == "court-docket"
    assert by_id[ids["failed"]].evidence_date == date(2020, 4, 2)
    assert by_id[ids["quiet"]].status is HistoryStatus.UNRESOLVED           # no evidence: not assumed alive

    # A survivors-only universe (members on a date after the failures) fails the gate.
    today = universe_as_of(sm_session, date(2024, 6, 10))
    assert {m.security_id for m in today.members} == {ids["alive"], ids["quiet"], ids["later"]}
    assert not today.includes_delisted and today.n_terminal == 0


def test_universe_ignores_unvalidated_and_rejected_ticker_mappings(sm_session):
    reg = SecurityRegistry(sm_session)
    k = date(2015, 1, 2)
    sid = reg.create_security("test")
    reg.add_mapping(sid, IdentifierMapping("s", IdentifierType.TICKER, "UNV", k, "fake",
                                           ValidationStatus.UNVALIDATED, valid_from=date(2010, 1, 4)))
    assert universe_as_of(sm_session, date(2016, 1, 4)).n_total == 0
    reg.add_mapping(sid, IdentifierMapping("s", IdentifierType.TICKER, "OK", k, "fake",
                                           ValidationStatus.VALIDATED, valid_from=date(2010, 1, 4)))
    assert universe_as_of(sm_session, date(2016, 1, 4)).n_total == 1
    reg.add_mapping(sid, IdentifierMapping("s", IdentifierType.TICKER, "OK", date(2017, 1, 3), "fake",
                                           ValidationStatus.REJECTED, valid_from=date(2010, 1, 4)))
    assert universe_as_of(sm_session, date(2016, 1, 4)).n_total == 0


# ---------------------------------------------------------------------------
# Adapter: discovery records (duck-typed stand-ins with the discovery field names)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FakeMappingRecord:
    id_type: str
    id_value: str
    source: str
    knowable_at: Optional[pd.Timestamp]
    pit_safe: bool
    validation_status: str
    validation_reason: str = ""
    valid_from: Optional[pd.Timestamp] = None
    valid_to: Optional[pd.Timestamp] = None
    attributes: Dict[str, Any] = field(default_factory=dict)
    flags: str = ""


@dataclass(frozen=True)
class FakeDelistingRecord:
    event: str
    source: str
    knowable_at: pd.Timestamp
    event_date: Optional[pd.Timestamp]
    id_type: str
    id_value: str
    name: str = ""
    reference: str = ""
    attributes: Dict[str, Any] = field(default_factory=dict)


TS = pd.Timestamp


def _discovery_records():
    return [
        FakeMappingRecord("CUSIP", CUSIP_META, "sec_13f_list", TS("2012-07-10"), True, "ok",
                          valid_from=TS("2012-06-30"), valid_to=TS("2024-03-31"),
                          attributes={"issuer_name": "META PLATFORMS", "deleted_quarter": ""}),
        FakeMappingRecord("CUSIP", CUSIP_META, "sec_ftd", TS("2021-03-20"), True, "ok",
                          valid_from=TS("2021-03-01"), valid_to=TS("2021-03-12"), attributes={"ticker": "FB"}),
        FakeMappingRecord("CUSIP", CUSIP_META, "sec_ftd", TS("2023-03-20"), True, "ok",
                          valid_from=TS("2023-03-01"), valid_to=TS("2023-03-14"), attributes={"ticker": "META"}),
        FakeMappingRecord("CUSIP", CUSIP_META, "openfigi", TS("2026-11-30 14:00"), False, "mapped",
                          attributes={"figi": "BBG000MM2P62", "composite_figi": "BBG000MM2P62",
                                      "share_class_figi": "BBG001SQCQC5", "latest_ticker": "META",
                                      "exch_code": "US"}),
        FakeMappingRecord("CUSIP", CUSIP_MSFT, "openfigi", TS("2026-11-30"), False, "ambiguous"),
        FakeMappingRecord("CUSIP", "037833101", "sec_13f_list", TS("2012-07-10"), True, "bad_check_digit"),
        FakeMappingRecord("CUSIP", "037833101", "sec_13f_list", TS("2012-07-10"), True, "ok"),
        FakeMappingRecord("CUSIP", CUSIP_AAPL, "openfigi", None, False, "mapped"),
        FakeMappingRecord("CUSIP", CUSIP_GOOG, "sec_13f_list", TS("2014-07-10"), True, "ok",
                          valid_from=TS("2014-06-30"), valid_to=TS("2019-12-31"),
                          attributes={"deleted_quarter": "2020q1"}),
    ]


def test_discovery_records_become_mappings_and_bad_ones_are_skipped_with_a_reason():
    rows, skipped = mappings_from_discovery_records(_discovery_records())
    assert [why for _, why in skipped] == [
        "validation_status=ambiguous", "validation_status=bad_check_digit",
        "malformed identifier: CUSIP check digit does not match: '037833101'", "no knowable_at"]
    meta = [r for r in rows if r.subject_key == f"cusip:{CUSIP_META}"]
    assert {(r.id_type.value, r.value, r.valid_from, r.valid_to, r.known_at) for r in meta} == {
        ("cusip", CUSIP_META, date(2012, 6, 30), None, date(2012, 7, 10)),      # "last seen" is not "ended"
        ("cusip", CUSIP_META, date(2021, 3, 1), None, date(2021, 3, 20)),
        ("ticker", "FB", date(2021, 3, 1), date(2021, 3, 12), date(2021, 3, 20)),
        ("cusip", CUSIP_META, date(2023, 3, 1), None, date(2023, 3, 20)),
        ("ticker", "META", date(2023, 3, 1), date(2023, 3, 14), date(2023, 3, 20)),
        ("cusip", CUSIP_META, None, None, date(2026, 11, 30)),
        ("figi", "BBG000MM2P62", None, None, date(2026, 11, 30)),
        ("ticker", "META", date(2026, 11, 30), date(2026, 11, 30), date(2026, 11, 30)),
    }
    # Deleted from the list: an open version, then the version that closes it.
    goog_open, goog_closed = [r for r in rows if r.subject_key == f"cusip:{CUSIP_GOOG}"]
    assert (goog_open.valid_to, goog_closed.valid_to) == (None, date(2019, 12, 31))
    # The OpenFIGI ticker is today's name fetched today: stored, never validated.
    assert [(r.id_type.value, r.source) for r in rows
            if r.validation_status is not ValidationStatus.VALIDATED] == [("ticker", "openfigi")]


def test_discovery_records_ingest_into_one_id_with_dated_tickers(sm_session):
    rows, _ = mappings_from_discovery_records(_discovery_records())
    reg = SecurityRegistry(sm_session)
    report = reg.ingest(rows)
    assert len(report.created) == 2 and report.conflicts == [] and report.flags_raised == 0
    meta = dict(report.created)[f"cusip:{CUSIP_META}"]

    assert reg.resolve("ticker", "FB", date(2021, 3, 5)).security_id == meta
    assert reg.resolve("ticker", "META", date(2023, 3, 6)).security_id == meta
    # Only the observed windows are asserted: outside them the ticker is unknown, not guessed.
    assert reg.resolve("ticker", "FB", date(2021, 6, 1)).outcome is ResolutionOutcome.UNKNOWN
    assert reg.resolve("cusip", CUSIP_META, date(2022, 1, 3)).security_id == meta
    # OpenFIGI is pit_safe=False: invisible to a resolve pinned before the fetch date.
    assert reg.resolve("figi", "BBG000MM2P62", date(2022, 1, 3)).security_id == meta
    assert reg.resolve("figi", "BBG000MM2P62", date(2022, 1, 3), knowledge_date=date(2022, 1, 3)).outcome \
        is ResolutionOutcome.UNKNOWN
    assert reg.resolve("cusip", CUSIP_GOOG, date(2020, 6, 1)).outcome is ResolutionOutcome.UNKNOWN


def test_delisting_records_map_to_status_evidence_without_inventing_a_return():
    form25 = status_evidence_from_delisting_record(FakeDelistingRecord(
        "form_25", "edgar_form_index", TS("2020-04-02 17:01"), TS("2020-04-02"), "CIK", "320193",
        reference="0001234567-20-000001"))
    assert form25.status is HistoryStatus.DELISTED and not form25.failure_confirmed
    assert form25.terminal_basis is B.UNAVAILABLE and form25.terminal_return is None
    assert form25.evidence_source == "edgar_form_index:form_25:0001234567-20-000001"
    assert (form25.evidence_date, form25.effective_date) == (date(2020, 4, 2), date(2020, 4, 2))

    for event in ("sec_13f_list_deleted", "form_15", "form_15_12b"):
        ev = status_evidence_from_delisting_record(FakeDelistingRecord(
            event, "sec_13f_list", TS("2020-07-10"), TS("2020-06-30"), "CUSIP", CUSIP_MSFT, reference="2020q2"))
        assert ev.status is HistoryStatus.MISSING_DATA and ev.effective_date is None


def test_apply_delisting_evidence_resolves_or_reports(sm_session):
    reg = SecurityRegistry(sm_session)
    k = date(2015, 1, 2)
    V = ValidationStatus.VALIDATED
    created = dict(reg.ingest([
        IdentifierMapping("msft", IdentifierType.CUSIP, CUSIP_MSFT, k, "fake", V),
        IdentifierMapping("msft", IdentifierType.CIK, "789019", k, "fake", V),
        IdentifierMapping("googl", IdentifierType.CUSIP, CUSIP_GOOGL, k, "fake", V),
        IdentifierMapping("googl", IdentifierType.CIK, "1652044", k, "fake", V),
        IdentifierMapping("goog", IdentifierType.CUSIP, CUSIP_GOOG, k, "fake", V),
        IdentifierMapping("goog", IdentifierType.CIK, "1652044", k, "fake", V),
    ]).created)
    report = apply_delisting_evidence(sm_session, [
        FakeDelistingRecord("form_25", "edgar_form_index", TS("2020-04-02"), TS("2020-04-02"), "CIK", "789019",
                            reference="acc-1"),
        FakeDelistingRecord("form_25", "edgar_form_index", TS("2020-04-02"), TS("2020-04-02"), "CIK", "1652044"),
        FakeDelistingRecord("sec_13f_list_deleted", "sec_13f_list", TS("2020-07-10"), TS("2020-06-30"), "CUSIP",
                            CUSIP_AAPL, reference="2020q2"),
        FakeDelistingRecord("form_25", "edgar_form_index", TS("2020-04-02"), None, "TICKER", "X"),
    ])
    assert report.applied == [(created["msft"], "delisted")]
    assert [why.split(":")[0] for _, why in report.unresolved] == ["ambiguous", "unknown", "unsupported id_type TICKER"]
    store = StatusStore(sm_session)
    st = store.status_as_of(created["msft"], date(2020, 4, 2))
    assert st.status is HistoryStatus.DELISTED and not st.confirmed_failure
    assert st.terminal.basis is B.UNAVAILABLE
    # The ambiguous CIK was applied to neither share class.
    assert store.status_as_of(created["googl"], date(2021, 1, 4)).unresolved
    assert store.status_as_of(created["goog"], date(2021, 1, 4)).unresolved


# ---------------------------------------------------------------------------
# Adapter: backtest providers
# ---------------------------------------------------------------------------

def test_backtest_adapter_status_shapes(sm_session):
    reg, store = SecurityRegistry(sm_session), StatusStore(sm_session)
    none, acq, failed = (reg.create_security("test") for _ in range(3))
    store.record(acq, StatusEvidence(HistoryStatus.ACQUIRED_MERGED, "merger-8k", date(2024, 4, 1),
                                     effective_date=date(2024, 3, 29)))
    store.record(failed, StatusEvidence(HistoryStatus.DELISTED, "exchange-deficiency-notice", date(2024, 4, 1),
                                        effective_date=date(2024, 3, 29), failure_confirmed=True))
    adapter = BacktestHistoryAdapter(sm_session, date(2024, 4, 30), SRC)

    assert adapter.get_status("QS999999999") is None
    assert adapter.get_status(none) == BacktestStatusRow(none, "unresolved")
    assert adapter.get_status(acq) == BacktestStatusRow(acq, "acquired", date(2024, 3, 29), False, "merger-8k",
                                                        date(2024, 4, 1))
    f = adapter.get_status(failed)
    assert (f.status, f.failure_confirmed, f.evidence_source) == ("delisted", True, "exchange-deficiency-notice")
    # Bound to its as-of date.
    assert BacktestHistoryAdapter(sm_session, date(2024, 3, 31)).get_status(failed).status == "unresolved"
    assert adapter.get_terminal_evidence(none) == () and adapter.get_terminal_evidence(acq) == ()
    assert adapter.get_terminal_evidence("QS999999999") == ()


def test_backtest_adapter_terminal_evidence_carries_reference_price_and_source(sm_session, sid):
    last_close(sm_session, sid, 8.0)
    store = StatusStore(sm_session)
    gone = date(2024, 3, 29)
    store.record(sid, StatusEvidence(HistoryStatus.BANKRUPT, "court-docket", date(2024, 4, 1), effective_date=gone))
    store.record(sid, StatusEvidence(HistoryStatus.BANKRUPT, "plan-of-liquidation", date(2024, 4, 5),
                                     effective_date=gone, terminal_basis=B.SHAREHOLDER_RECOVERY_VALUE,
                                     terminal_value_per_share=0.4))
    store.record(sid, StatusEvidence(HistoryStatus.BANKRUPT, "otc-quote", date(2024, 4, 8), effective_date=gone,
                                     terminal_basis=B.FINAL_TRADING_PRICE, terminal_value_per_share=1.0))
    store.record(sid, StatusEvidence(HistoryStatus.BANKRUPT, "verified-file", date(2024, 4, 20),
                                     effective_date=gone, terminal_basis=B.VERIFIED_DELISTING_RETURN,
                                     terminal_return=-0.9))
    got = BacktestHistoryAdapter(sm_session, date(2024, 4, 30), SRC).get_terminal_evidence(sid)
    assert got == (
        BacktestEvidenceRow("shareholder_recovery_value", 0.4, "plan-of-liquidation", 8.0, date(2024, 4, 5), False),
        BacktestEvidenceRow("final_trading_price", 1.0, "otc-quote", 8.0, date(2024, 4, 8), False),
        BacktestEvidenceRow("verified_delisting_return", -0.9, "verified-file", None, date(2024, 4, 20), True),
    )
    # Without a vendor series there is no reference price; the backtest then rejects price evidence.
    no_ref = BacktestHistoryAdapter(sm_session, date(2024, 4, 30)).get_terminal_evidence(sid)
    assert [e.reference_price for e in no_ref] == [None, None, None]
    assert len(BacktestHistoryAdapter(sm_session, date(2024, 4, 6), SRC).get_terminal_evidence(sid)) == 1


def test_backtest_adapter_factories_build_the_consumer_types(sm_session, sid):
    StatusStore(sm_session).record(sid, StatusEvidence(
        HistoryStatus.DELISTED, "verified-file", date(2024, 4, 20), effective_date=date(2024, 3, 29),
        terminal_basis=B.VERIFIED_DELISTING_RETURN, terminal_return=-0.3))
    adapter = BacktestHistoryAdapter(
        sm_session, date(2024, 4, 30),
        status_factory=lambda r: ("status", r.security_id, r.status, r.failure_confirmed),
        evidence_factory=lambda r: ("evidence", r.kind, r.value, r.verified),
    )
    assert adapter.get_status(sid) == ("status", sid, "delisted", False)
    assert adapter.get_terminal_evidence(sid) == (("evidence", "verified_delisting_return", -0.3, True),)
