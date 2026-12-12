"""Seam: discovery records (#232) -> security master (#234), real classes on both sides.

Every record here is an ``IdentifierMappingRecord`` / ``DelistingEvidenceRecord``
built by the discovery layer's own converters from frames its own parsers
produced. The stand-in dataclasses of ``test_history_status.py`` are not used.
"""
from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

import identifier_fakes as fk
import pit_chain_fixture as fx
from app.models.security_master import SecurityIdentifierMapping, SecurityReviewFlag
from data.ingestion import security_lists as sl
from data.providers.identifiers import records as rec
from data.providers.identifiers import sec_delisting as sd
from data.providers.identifiers import validation as v
from data.providers.identifiers.cusip import MAPPABLE_CLASSES
from data.security_master.adapters import (apply_delisting_evidence, mappings_from_discovery_records,
                                           status_evidence_from_delisting_record)
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.registry import ResolutionOutcome, SecurityRegistry
from data.security_master.research_bridge import discovery_mappings
from data.security_master.status import HistoryStatus, StatusStore, TerminalReturnBasis, universe_as_of
from test_openfigi_provider import row

T, V = IdentifierType, ValidationStatus


def list_records(obs: pd.DataFrame, as_of: str):
    return rec.mapping_records_from_13f_list(sl.ever_listed_as_of(obs, as_of))


def key(m: IdentifierMapping):
    return (m.id_type.value, m.value, m.valid_from, m.valid_to, m.known_at, m.validation_status.value)


# ---------------------------------------------------------------------------
# Field names, grouping key
# ---------------------------------------------------------------------------

def test_real_records_carry_the_fields_the_adapter_reads_and_every_row_gets_a_grouping_key():
    d = fx.discovery()
    for r in d.mapping_records:
        assert isinstance(r, rec.IdentifierMappingRecord)
        assert {"id_value", "knowable_at", "pit_safe", "validation_status", "attributes", "flags"} <= set(r.to_dict())
        assert not hasattr(r, "value") and not hasattr(r, "known_at") and not hasattr(r, "subject_key")
    rows, skipped = mappings_from_discovery_records(d.mapping_records)
    assert {m.subject_key for m in rows} == {f"cusip:{c}" for c in (fx.NORTH, fx.FAILCO, fx.REUSER, fx.GONECO)}
    assert [why for _, why in skipped] == ["validation_status=unmapped"]
    # id_value -> value, knowable_at (a pandas timestamp) -> known_at (a date).
    first = next(m for m in rows if m.value == fx.NORTH and m.source == "sec_13f_list")
    assert (first.known_at, first.valid_from, first.valid_to) == (date(2024, 1, 10), date(2023, 12, 15), None)


# ---------------------------------------------------------------------------
# 13(f) list: valid_to means "last seen"
# ---------------------------------------------------------------------------

def test_a_listed_cusip_stays_open_and_a_deleted_one_is_closed_only_from_the_day_that_was_public(sm_session):
    rows, _ = mappings_from_discovery_records(list_records(fx.list_observations(), "2024-08-01"))
    by_cusip = {}
    for m in rows:
        by_cusip.setdefault(m.value, []).append(key(m))
    # Still listed: the source's valid_to (last list it was seen on) is not an end date.
    assert by_cusip[fx.NORTH] == [("cusip", fx.NORTH, date(2023, 12, 15), None, date(2024, 1, 10), "validated")]
    # Deleted by the 2024q2 list: open as first known, closed by a second version known when that list came out.
    assert by_cusip[fx.FAILCO] == [
        ("cusip", fx.FAILCO, date(2023, 12, 15), None, date(2024, 1, 10), "validated"),
        ("cusip", fx.FAILCO, date(2023, 12, 15), date(2024, 6, 15), date(2024, 7, 9), "validated"),
    ]

    reg = SecurityRegistry(sm_session)
    reg.ingest(rows)
    after_end = date(2024, 6, 20)
    assert reg.resolve(T.CUSIP, fx.FAILCO, after_end).reason_code == "not_valid_on_date"
    # Point in time: the day before the deleting list was public nobody could know it had ended.
    assert reg.resolve(T.CUSIP, fx.FAILCO, after_end, knowledge_date=date(2024, 7, 8)).resolved
    assert reg.resolve(T.CUSIP, fx.FAILCO, after_end, knowledge_date=date(2024, 7, 9)).reason_code == "not_valid_on_date"


def test_ingesting_list_by_list_and_all_at_once_end_in_the_same_versions_and_replay_adds_nothing(sm_session):
    obs = fx.list_observations()
    reg = SecurityRegistry(sm_session)
    for as_of in ("2024-02-01", "2024-05-01", "2024-08-01"):
        reg.ingest(mappings_from_discovery_records(list_records(obs, as_of))[0])

    def versions(session):
        return sorted((r.value, r.version, r.valid_to, r.known_at)
                      for r in session.query(SecurityIdentifierMapping).filter_by(id_type="cusip").all())

    step_by_step = versions(sm_session)
    assert [x for x in step_by_step if x[0] == fx.FAILCO] == [
        (fx.FAILCO, 1, None, date(2024, 1, 10)), (fx.FAILCO, 2, date(2024, 6, 15), date(2024, 7, 9))]
    # The full history again (it offers version 1 once more): no new row, no error.
    replay = reg.ingest(mappings_from_discovery_records(list_records(obs, "2024-08-01"))[0])
    assert (replay.created, replay.rows_added) == ([], 0) and versions(sm_session) == step_by_step


def test_all_at_once_matches_list_by_list():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base
    from app.models.security_master import SECURITY_MASTER_TABLES

    obs = fx.list_observations()
    out = []
    for dates in (("2024-02-01", "2024-05-01", "2024-08-01"), ("2024-08-01",)):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine, tables=[m.__table__ for m in SECURITY_MASTER_TABLES])
        session = sessionmaker(bind=engine)()
        reg = SecurityRegistry(session)
        for as_of in dates:
            reg.ingest(mappings_from_discovery_records(list_records(obs, as_of))[0])
        out.append(sorted((r.value, r.version, r.valid_from, r.valid_to, r.known_at)
                          for r in session.query(SecurityIdentifierMapping).all()))
        session.close()
        engine.dispose()
    assert out[0] == out[1]


def test_a_cusip_deleted_and_listed_again_is_not_closed_at_its_last_sighting(sm_session):
    def r(c, status=""):
        return (c, "NORTH FIXTURE CORP", "COM", status)

    obs = pd.concat([
        fx.list_frame([r(fx.NORTH)], 2023, 4, "2024-01-03"),
        fx.list_frame([r(fx.NORTH, "DELETED")], 2024, 1, "2024-04-02"),
        fx.list_frame([r(fx.NORTH, "ADDED")], 2024, 2, "2024-07-02"),
    ], ignore_index=True)
    (record,) = list_records(obs, "2024-08-01")
    assert "relisted_after_deletion" in record.flags and record.attributes["deleted_quarter"] == "2024q1"
    assert record.valid_to == pd.Timestamp("2024-06-15")           # "last seen", and it was there

    reg = SecurityRegistry(sm_session)
    for as_of in ("2024-02-01", "2024-05-01", "2024-08-01"):
        reg.ingest(mappings_from_discovery_records(list_records(obs, as_of))[0])
    rows = sm_session.query(SecurityIdentifierMapping).order_by(SecurityIdentifierMapping.version).all()
    assert [(x.version, x.valid_to, x.known_at) for x in rows] == [
        (1, None, date(2024, 1, 10)), (2, date(2024, 3, 15), date(2024, 4, 9)), (3, None, date(2024, 7, 9))]
    assert len({x.security_id for x in rows}) == 1
    on = date(2024, 5, 1)
    assert reg.resolve(T.CUSIP, fx.NORTH, on, knowledge_date=date(2024, 5, 1)).reason_code == "not_valid_on_date"
    assert reg.resolve(T.CUSIP, fx.NORTH, on).resolved             # known to be listed again since 2024-07-09


def test_possible_cusip_reuse_is_reported_and_creates_no_id(sm_session):
    obs = pd.concat([
        fx.list_frame([(fx.NORTH, "NORTH FIXTURE CORP", "COM")], 2023, 4, "2024-01-03"),
        fx.list_frame([(fx.NORTH, "ZEBRA UNRELATED HOLDINGS", "COM", "ADDED")], 2024, 1, "2024-04-02"),
    ], ignore_index=True)
    (record,) = list_records(obs, "2024-08-01")
    assert "possible_cusip_reuse" in record.flags and record.validation_status == "ok"
    rows, skipped = mappings_from_discovery_records([record])
    assert rows == [] and [why for _, why in skipped] == ["flagged possible_cusip_reuse: needs review"]


def test_notes_options_and_bad_check_digits_get_no_security_id(sm_session):
    obs = pd.concat([fx.list_frame(fk.Q1_ROWS, 2019, 4, "2020-01-03"), fx.list_frame(fk.Q2_ROWS, 2020, 1, "2020-04-02")],
                    ignore_index=True)
    records = list_records(obs, "2020-05-01")
    rows, skipped = discovery_mappings(records)
    assert {m.value for m in rows} == {fk.ALPHA, fk.BETA, fk.GAMMA_ADR, fk.CINS, fk.NEWCO}
    reasons = {r.id_value: why for r, why in skipped}
    assert reasons[fk.DELTA_NOTE] == "security_class=debt is not ingested"
    assert reasons[fk.BAD] == "validation_status=bad_check_digit"
    assert {reasons[c] for c in reasons if c[6:8] in ("90", "95")} == {"validation_status=bad_check_digit"}  # options
    # The duck-typed adapter with no class filter takes the note: the filter is the bridge's job.
    assert fk.DELTA_NOTE in {m.value for m in mappings_from_discovery_records(records)[0]}
    assert set(MAPPABLE_CLASSES) == {"equity", "adr", "fund", "other"}


# ---------------------------------------------------------------------------
# CINS, FIGI in attributes, OpenFIGI ticker
# ---------------------------------------------------------------------------

def test_a_cins_is_carried_as_a_cusip_and_resolves_under_that_type(sm_session):
    obs = fx.list_frame(fk.Q1_ROWS, 2019, 4, "2020-01-03")
    records = [r for r in list_records(obs, "2020-05-01") if r.id_value == fk.CINS]
    assert [r.id_type for r in records] == ["CINS"]
    rows, skipped = discovery_mappings(records)
    assert skipped == [] and [m.id_type for m in rows] == [T.CUSIP]
    reg = SecurityRegistry(sm_session)
    ((_, sid),) = reg.ingest(rows).created
    assert reg.resolve(T.CUSIP, fk.CINS, date(2020, 2, 3)).security_id == sid


def test_openfigi_identity_joins_the_cusip_group_and_its_ticker_never_decides_anything(sm_session):
    figi_records = rec.mapping_records_from_openfigi(fx.openfigi_mappings())
    north = next(r for r in figi_records if r.id_value == fx.NORTH)
    assert "figi" not in north.to_dict() and north.attributes["composite_figi"] == fx.FIGI_NORTH   # FIGI is an attribute
    assert (north.pit_safe, north.valid_from, north.valid_to) == (False, None, None)                # no dates at all

    reg = SecurityRegistry(sm_session)
    report = reg.ingest(discovery_mappings(fx.discovery().mapping_records)[0])
    ids = dict(report.created)
    sid = ids[f"cusip:{fx.NORTH}"]
    fetched = fx.OPENFIGI_FETCHED.date()
    assert reg.resolve(T.FIGI, fx.FIGI_NORTH, date(2024, 2, 1)).security_id == sid
    assert reg.resolve(T.FIGI, fx.FIGI_NORTH, date(2024, 2, 1), knowledge_date=date(2026, 12, 1)).outcome \
        is ResolutionOutcome.UNKNOWN

    stored = [r for r in sm_session.query(SecurityIdentifierMapping).filter_by(source="openfigi", id_type="ticker")]
    assert {(r.value, r.valid_from, r.valid_to, r.validation_status) for r in stored} == {
        ("NEWN", fetched, fetched, "unvalidated"), ("RUSE", fetched, fetched, "unvalidated"),
        ("GONE", fetched, fetched, "unvalidated")}
    # GONECO stopped trading in 2024; OpenFIGI still answers with its last ticker in 2026.
    assert reg.resolve(T.TICKER, "GONE", fetched).reason_code == "only_unvalidated"
    assert reg.resolve(T.TICKER, "GONE", fetched, include_unvalidated=True).security_id == ids[f"cusip:{fx.GONECO}"]
    assert universe_as_of(sm_session, fetched).n_total == 0          # a non-PIT ticker makes nobody a member
    assert universe_as_of(sm_session, date(2024, 2, 1)).n_total == 3


def test_one_figi_reached_from_two_cusips_joins_in_one_delivery_and_conflicts_across_two(sm_session):
    """Pins today's behaviour for the owner's decision: OpenFIGI answering two
    CUSIPs with one composite FIGI (a CUSIP change, or a vendor error) attaches
    both to one ID when they arrive together, and raises a conflict flag, with
    nothing attached, when the second CUSIP already has its own ID."""
    answers = {fx.FAILCO: {"data": [row(fx.FIGI_NORTH, "NEWN", share_class="BBG00PITS001")]}}
    shared = rec.mapping_records_from_openfigi(fx.openfigi_mappings(answers, cusips=[fx.NORTH, fx.FAILCO]))
    assert all("figi_shared_by_cusips" in r.flags for r in shared)
    reg = SecurityRegistry(sm_session)
    together = reg.ingest(mappings_from_discovery_records(shared)[0])
    assert len(together.created) == 1 and len(together.attached) == 1 and together.conflicts == []
    assert reg.resolve(T.CUSIP, fx.NORTH, date(2026, 12, 2)).security_id == \
        reg.resolve(T.CUSIP, fx.FAILCO, date(2026, 12, 2)).security_id


def test_one_figi_reached_from_two_cusips_conflicts_when_each_already_has_an_id(sm_session):
    reg = SecurityRegistry(sm_session)
    reg.ingest(mappings_from_discovery_records(list_records(fx.list_observations(), "2024-08-01"))[0])
    answers = {fx.REUSER: {"data": [row(fx.FIGI_NORTH, "NEWN", share_class="BBG00PITS001")]}}
    shared = rec.mapping_records_from_openfigi(fx.openfigi_mappings(answers, cusips=[fx.NORTH, fx.REUSER]))
    report = reg.ingest(mappings_from_discovery_records(shared)[0])
    assert [k for k, _ in report.conflicts] == [f"cusip:{fx.REUSER}"] and report.created == []
    assert sm_session.query(SecurityReviewFlag).filter_by(kind="mapping_conflict").count() == 1
    assert reg.resolve(T.CUSIP, fx.NORTH, date(2024, 5, 1)).security_id != \
        reg.resolve(T.CUSIP, fx.REUSER, date(2024, 5, 1)).security_id            # never merged


# ---------------------------------------------------------------------------
# Fails-to-deliver: dated tickers
# ---------------------------------------------------------------------------

def test_ftd_tickers_are_valid_for_the_observed_window_only(sm_session):
    ftd_records = rec.mapping_records_from_ftd(fx.ftd_symbols())
    assert {(r.id_value, r.attributes["ticker"]) for r in ftd_records} == {
        (fx.NORTH, "OLDN"), (fx.NORTH, "NEWN"), (fx.FAILCO, "RUSE"), (fx.REUSER, "RUSE"), (fx.GONECO, "GONE")}
    reg = SecurityRegistry(sm_session)
    report = reg.ingest(mappings_from_discovery_records(ftd_records)[0])
    ids = dict(report.created)
    assert len(ids) == 4 and report.flags_raised == 0               # RUSE twice, no overlap, no flag
    assert reg.resolve(T.TICKER, "RUSE", fx.FAILCO_LAST_BAR).security_id == ids[f"cusip:{fx.FAILCO}"]
    assert reg.resolve(T.TICKER, "RUSE", fx.REUSE_DAY).security_id == ids[f"cusip:{fx.REUSER}"]
    day_after = date(2024, 3, 29)
    assert reg.resolve(T.TICKER, "RUSE", day_after).reason_code == "not_valid_on_date"   # not guessed
    # Known only once the file was published.
    assert reg.resolve(T.TICKER, "OLDN", date(2024, 2, 1), knowledge_date=date(2024, 7, 14)).outcome \
        is ResolutionOutcome.UNKNOWN
    assert reg.resolve(T.TICKER, "OLDN", date(2024, 2, 1), knowledge_date=date(2024, 7, 15)).resolved


# ---------------------------------------------------------------------------
# Delisting evidence
# ---------------------------------------------------------------------------

FORMS = f"""Form Type   Company Name                                                  CIK         Date Filed  File Name
---------------------------------------------------------------------------------------------------------------------------------------------
25               FAILCO FIXTURE INC                                            {fx.CIK_FAILCO}  2024-03-29  edgar/data/{fx.CIK_FAILCO}/{fx.CIK_FAILCO}-24-000001.txt
25/A             GONECO FIXTURE INC                                            {fx.CIK_GONECO}  2024-05-02  edgar/data/{fx.CIK_GONECO}/{fx.CIK_GONECO}-24-000003.txt
25-NSE           TWOCLASS FIXTURE INC                                          9990000009  2024-05-06  edgar/data/9990000009/9990000001-24-000004.txt
25-NSE           FIXTURE STOCK EXCHANGE                                        9990000001  2024-05-06  edgar/data/9990000001/9990000001-24-000004.txt
15-12G           FAILCO FIXTURE INC                                            {fx.CIK_FAILCO}  2024-04-10  edgar/data/{fx.CIK_FAILCO}/{fx.CIK_FAILCO}-24-000005.txt
"""


def form_records():
    return rec.delisting_evidence_from_form_index(
        sd.parse_form_index(FORMS, sd.DELISTING_FORMS + sd.DEREGISTRATION_FORMS))


def test_real_delisting_records_map_to_evidence_without_a_return():
    by_event = {r.event: status_evidence_from_delisting_record(r) for r in form_records()}
    assert set(by_event) == {"form_25", "form_25_a", "form_25_nse", "form_15_12g"}      # the exchange row is left out
    f25 = by_event["form_25"]
    assert (f25.status, f25.failure_confirmed, f25.terminal_basis) == (
        HistoryStatus.DELISTED, False, TerminalReturnBasis.UNAVAILABLE)
    assert (f25.evidence_date, f25.effective_date) == (date(2024, 3, 30), date(2024, 3, 29))   # public a day later
    assert f25.evidence_source == f"edgar_form_index:form_25:{fx.CIK_FAILCO}-24-000001"
    assert by_event["form_25_nse"].status is HistoryStatus.DELISTED
    # An amendment and a deregistration say something ended, not what: never a terminal status.
    for event in ("form_25_a", "form_15_12g"):
        assert by_event[event].status is HistoryStatus.MISSING_DATA and by_event[event].effective_date is None


def test_form_25_evidence_needs_a_cik_link_that_no_pipeline_source_provides(sm_session):
    reg = SecurityRegistry(sm_session)
    ids = dict(reg.ingest(discovery_mappings(fx.discovery().mapping_records)[0]).created)
    # The discovery layer emits CUSIP, CINS and ticker records and no CIK: nothing can resolve.
    assert {r.id_type for r in fx.discovery().mapping_records} <= {"CUSIP", "CINS"}
    none = apply_delisting_evidence(sm_session, form_records())
    assert none.applied == [] and {why for _, why in none.unresolved} == {
        f"unknown: no mapping recorded for cik {fx.CIK_FAILCO}",
        f"unknown: no mapping recorded for cik {fx.CIK_GONECO}",
        "unknown: no mapping recorded for cik 9990000009"}

    def link(cusip, cik):
        reg.add_mapping(ids[f"cusip:{cusip}"], IdentifierMapping(
            f"cusip:{cusip}", T.CIK, cik, date(2024, 1, 10), "fixture:issuer-cik-link", V.VALIDATED))

    link(fx.FAILCO, fx.CIK_FAILCO)
    link(fx.GONECO, fx.CIK_GONECO)
    link(fx.NORTH, "9990000009")           # one issuer CIK ...
    link(fx.REUSER, "9990000009")          # ... two share classes
    report = apply_delisting_evidence(sm_session, form_records())
    failco, goneco = ids[f"cusip:{fx.FAILCO}"], ids[f"cusip:{fx.GONECO}"]
    assert report.applied == [(failco, "delisted"), (goneco, "missing_data"), (failco, "missing_data")]
    ((ambiguous, why),) = report.unresolved
    assert ambiguous.event == "form_25_nse" and why.startswith("ambiguous: cik 9990000009 maps to 2 securities")
    store = StatusStore(sm_session)
    assert store.status_as_of(failco, date(2024, 6, 28)).status is HistoryStatus.DELISTED   # the later 15 does not undo it
    assert store.status_as_of(goneco, date(2024, 6, 28)).status is HistoryStatus.MISSING_DATA
    for cusip in (fx.NORTH, fx.REUSER):                             # applied to neither class
        assert store.status_as_of(ids[f"cusip:{cusip}"], date(2024, 6, 28)).unresolved


def test_a_13f_list_deletion_is_missing_data_evidence_resolved_by_cusip(sm_session):
    reg = SecurityRegistry(sm_session)
    ids = dict(reg.ingest(discovery_mappings(fx.discovery().mapping_records)[0]).created)
    deletions = rec.delisting_evidence_from_13f_list(fx.list_observations())
    assert {(r.id_type, r.id_value) for r in deletions} == {("CUSIP", fx.FAILCO), ("CUSIP", fx.GONECO)}
    report = apply_delisting_evidence(sm_session, deletions)
    assert report.unresolved == [] and {s for _, s in report.applied} == {"missing_data"}
    st = StatusStore(sm_session).status_as_of(ids[f"cusip:{fx.FAILCO}"], date(2024, 7, 9))
    assert (st.status, st.evidence_date, st.is_terminal) == (HistoryStatus.MISSING_DATA, date(2024, 7, 9), False)
    assert StatusStore(sm_session).status_as_of(ids[f"cusip:{fx.FAILCO}"], date(2024, 7, 8)).unresolved
