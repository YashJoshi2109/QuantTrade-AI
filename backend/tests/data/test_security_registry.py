"""Security registry: immutable IDs, dated identifier mappings, explicit resolution."""
from __future__ import annotations

from datetime import date
from typing import Iterable, List

import pytest
from sqlalchemy import text

from app.models.security_master import (ImmutableRecordError, Security, SecurityIdentifierMapping,
                                        SecurityReviewFlag)
from data.security_master.identifiers import (IdentifierMapping, IdentifierMappingSource, IdentifierType,
                                              ValidationStatus, cusip_check_digit, normalise_identifier)
from data.security_master.registry import (FLAG_MAPPING_CONFLICT, FLAG_TICKER_OVERLAP, ResolutionOutcome,
                                           SecurityRegistry)

V, U, R = ValidationStatus.VALIDATED, ValidationStatus.UNVALIDATED, ValidationStatus.REJECTED
KNOWN = date(2020, 1, 2)

CUSIP_META = "30303M102"
CUSIP_AAPL = "037833100"
CUSIP_MSFT = "594918104"
CUSIP_GOOGL = "02079K305"
CUSIP_GOOG = "02079K107"
FIGI_AAPL = "BBG000B9XRY4"


class FakeMappingSource:
    """In-memory stand-in for the discovery side's output."""

    def __init__(self, rows: Iterable[IdentifierMapping]) -> None:
        self.rows: List[IdentifierMapping] = list(rows)

    def iter_mappings(self) -> Iterable[IdentifierMapping]:
        return iter(self.rows)


def m(subject, id_type, value, *, status=V, valid_from=None, valid_to=None, exchange=None, known_at=KNOWN,
      source="fake-discovery"):
    return IdentifierMapping(subject_key=subject, id_type=id_type, value=value, known_at=known_at, source=source,
                             validation_status=status, valid_from=valid_from, valid_to=valid_to, exchange=exchange)


# ---------------------------------------------------------------------------
# Boundary dataclass
# ---------------------------------------------------------------------------

def test_fake_source_satisfies_the_protocol():
    assert isinstance(FakeMappingSource([]), IdentifierMappingSource)


def test_identifier_normalisation_and_validation():
    assert normalise_identifier(IdentifierType.TICKER, " aapl ") == "AAPL"
    assert normalise_identifier(IdentifierType.CIK, "320193") == "0000320193"
    assert normalise_identifier(IdentifierType.CUSIP, "30303m102") == CUSIP_META
    assert normalise_identifier(IdentifierType.FIGI, FIGI_AAPL.lower()) == FIGI_AAPL
    assert cusip_check_digit("03783310") == 0 and cusip_check_digit("59491810") == 4
    for bad_type, bad in [(IdentifierType.CUSIP, "037833101"), (IdentifierType.CUSIP, "0378331"),
                          (IdentifierType.CIK, "12AB"), (IdentifierType.FIGI, "XX"), (IdentifierType.TICKER, " ")]:
        with pytest.raises(ValueError):
            normalise_identifier(bad_type, bad)


def test_mapping_rejects_bad_rows():
    with pytest.raises(ValueError):
        m("s", IdentifierType.TICKER, "X", valid_from=date(2021, 1, 1), valid_to=date(2020, 1, 1))
    with pytest.raises(ValueError):
        m("s", IdentifierType.CUSIP, CUSIP_AAPL, exchange="XNAS")
    with pytest.raises(ValueError):
        m("", IdentifierType.CUSIP, CUSIP_AAPL)
    with pytest.raises(ValueError):
        m("s", IdentifierType.CUSIP, CUSIP_AAPL, source=" ")


def test_there_is_no_fingerprint_identifier_type():
    # vendor_asset is a corroborating reference id (vendor_asset.py); it cannot create an ID either
    assert {t.value for t in IdentifierType} == {"figi", "cusip", "cik", "ticker", "vendor_asset"}
    assert not [n for n in dir(SecurityRegistry) if "fingerprint" in n.lower()]


# ---------------------------------------------------------------------------
# ID immutability and no reuse
# ---------------------------------------------------------------------------

def test_ids_are_distinct_and_formatted(sm_session):
    reg = SecurityRegistry(sm_session)
    ids = [reg.create_security("test") for _ in range(5)]
    assert ids == ["QS000000001", "QS000000002", "QS000000003", "QS000000004", "QS000000005"]


def test_security_row_carries_no_mutable_identifier():
    cols = {c.name for c in Security.__table__.columns}
    assert cols == {"security_id", "origin_source", "origin_note", "created_at"}


def test_orm_refuses_update_and_delete_of_a_security(sm_session):
    reg = SecurityRegistry(sm_session)
    sid = reg.create_security("test")
    sm_session.commit()
    row = sm_session.get(Security, sid)
    row.origin_source = "changed"
    with pytest.raises(ImmutableRecordError):
        sm_session.flush()
    sm_session.rollback()
    sm_session.delete(sm_session.get(Security, sid))
    with pytest.raises(ImmutableRecordError):
        sm_session.flush()
    sm_session.rollback()
    assert reg.exists(sid)


def test_orm_refuses_update_of_a_mapping(sm_session):
    reg = SecurityRegistry(sm_session)
    sid = reg.create_security("test")
    reg.add_mapping(sid, m("s", IdentifierType.TICKER, "FB", valid_from=date(2012, 5, 18)))
    sm_session.commit()
    row = sm_session.query(SecurityIdentifierMapping).one()
    row.valid_to = date(2022, 6, 8)
    with pytest.raises(ImmutableRecordError):
        sm_session.flush()
    sm_session.rollback()


def test_id_is_never_reused_even_after_rows_are_removed_with_raw_sql(sm_session):
    reg = SecurityRegistry(sm_session)
    issued = [reg.create_security("test") for _ in range(3)]
    sm_session.commit()
    # Bypass the ORM guard the way a careless operator could.
    sm_session.execute(text("DELETE FROM security_master WHERE security_id = :s"), {"s": issued[-1]})
    sm_session.execute(text("DELETE FROM security_id_allocations WHERE id = 3"))
    sm_session.commit()
    again = [reg.create_security("test") for _ in range(2)]
    assert again == ["QS000000004", "QS000000005"]
    assert not set(again) & set(issued)


def test_id_survives_ticker_rename(sm_session):
    """FB became META on 2022-06-09: one security, one ID, two dated ticker rows."""
    reg = SecurityRegistry(sm_session)
    report = reg.ingest(FakeMappingSource([
        m("cusip:meta", IdentifierType.CUSIP, CUSIP_META, valid_from=date(2012, 5, 18)),
        m("cusip:meta", IdentifierType.TICKER, "FB", valid_from=date(2012, 5, 18), valid_to=date(2022, 6, 8),
          exchange="XNAS"),
        m("cusip:meta", IdentifierType.TICKER, "META", valid_from=date(2022, 6, 9), exchange="XNAS"),
    ]))
    (subject, sid), = report.created
    assert subject == "cusip:meta"

    before = reg.resolve("ticker", "FB", date(2021, 3, 1))
    after = reg.resolve("ticker", "META", date(2023, 3, 1))
    by_cusip = reg.resolve(IdentifierType.CUSIP, CUSIP_META, date(2023, 3, 1))
    assert before.security_id == after.security_id == by_cusip.security_id == sid

    stale = reg.resolve("ticker", "FB", date(2023, 3, 1))
    assert stale.outcome is ResolutionOutcome.UNKNOWN and stale.reason_code == "not_valid_on_date"
    assert stale.security_id is None and stale.candidates == (sid,)
    early = reg.resolve("ticker", "META", date(2021, 3, 1))
    assert early.outcome is ResolutionOutcome.UNKNOWN
    assert sm_session.query(Security).count() == 1


def test_closing_a_ticker_interval_is_a_new_version_not_an_update(sm_session):
    reg = SecurityRegistry(sm_session)
    sid = reg.create_security("test")
    open_row = m("s", IdentifierType.TICKER, "FB", valid_from=date(2012, 5, 18))
    assert reg.add_mapping(sid, open_row) is True
    assert reg.add_mapping(sid, open_row) is False          # idempotent
    closed = m("s", IdentifierType.TICKER, "FB", valid_from=date(2012, 5, 18), valid_to=date(2022, 6, 8),
               known_at=date(2022, 6, 9))
    assert reg.add_mapping(sid, closed) is True

    rows = sm_session.query(SecurityIdentifierMapping).order_by(SecurityIdentifierMapping.version).all()
    assert [(r.version, r.valid_to) for r in rows] == [(1, None), (2, date(2022, 6, 8))]

    # Latest knowledge: FB no longer valid in 2023. Knowledge of 2022-01-01: still open-ended.
    assert reg.resolve("ticker", "FB", date(2023, 1, 3)).outcome is ResolutionOutcome.UNKNOWN
    pit = reg.resolve("ticker", "FB", date(2023, 1, 3), knowledge_date=date(2022, 1, 1))
    assert pit.resolved and pit.security_id == sid

    with pytest.raises(ValueError):
        reg.add_mapping(sid, m("s", IdentifierType.TICKER, "FB", valid_from=date(2012, 5, 18),
                               valid_to=date(2021, 1, 1), known_at=date(2019, 1, 1)))


# ---------------------------------------------------------------------------
# Resolution outcomes
# ---------------------------------------------------------------------------

def test_reused_ticker_resolves_by_date_to_different_securities(sm_session):
    reg = SecurityRegistry(sm_session)
    old, new = reg.create_security("test"), reg.create_security("test")
    reg.add_mapping(old, m("a", IdentifierType.TICKER, "ABC", valid_from=date(2001, 1, 2), valid_to=date(2010, 6, 30)))
    reg.add_mapping(new, m("b", IdentifierType.TICKER, "ABC", valid_from=date(2015, 3, 2)))
    assert reg.resolve("ticker", "abc", date(2005, 1, 3)).security_id == old
    assert reg.resolve("ticker", "ABC", date(2020, 1, 3)).security_id == new
    gap = reg.resolve("ticker", "ABC", date(2012, 1, 3))
    assert gap.outcome is ResolutionOutcome.UNKNOWN and gap.candidates == (old, new)
    assert reg.resolve("ticker", "ABC", date(2010, 6, 30)).security_id == old      # inclusive end
    assert reg.resolve("ticker", "ABC", date(2015, 3, 2)).security_id == new       # inclusive start


def test_overlapping_ticker_is_ambiguous_and_nothing_is_picked(sm_session):
    reg = SecurityRegistry(sm_session)
    a, b = reg.create_security("test"), reg.create_security("test")
    reg.add_mapping(a, m("a", IdentifierType.TICKER, "ABC", valid_from=date(2001, 1, 2), valid_to=date(2010, 6, 30)))
    reg.add_mapping(b, m("b", IdentifierType.TICKER, "ABC", valid_from=date(2010, 1, 4)))
    res = reg.resolve("ticker", "ABC", date(2010, 3, 1))
    assert res.outcome is ResolutionOutcome.AMBIGUOUS and res.reason_code == "multiple_securities"
    assert res.security_id is None and res.candidates == (a, b)
    assert a in res.reason and b in res.reason


def test_same_ticker_on_two_exchanges_needs_the_exchange(sm_session):
    reg = SecurityRegistry(sm_session)
    us, ca = reg.create_security("test"), reg.create_security("test")
    reg.add_mapping(us, m("a", IdentifierType.TICKER, "T", valid_from=date(2000, 1, 3), exchange="XNYS"))
    reg.add_mapping(ca, m("b", IdentifierType.TICKER, "T", valid_from=date(2000, 1, 3), exchange="XTSE"))
    assert reg.resolve("ticker", "T", date(2020, 1, 2)).outcome is ResolutionOutcome.AMBIGUOUS
    assert reg.resolve("ticker", "T", date(2020, 1, 2), exchange="xtse").security_id == ca


def test_cik_shared_by_share_classes_is_ambiguous(sm_session):
    reg = SecurityRegistry(sm_session)
    reg.ingest([
        m("googl", IdentifierType.CUSIP, CUSIP_GOOGL), m("googl", IdentifierType.CIK, "1652044"),
        m("goog", IdentifierType.CUSIP, CUSIP_GOOG), m("goog", IdentifierType.CIK, "1652044"),
    ])
    res = reg.resolve("cik", "1652044", date(2022, 1, 3))
    assert res.outcome is ResolutionOutcome.AMBIGUOUS and res.reason_code == "issuer_level_identifier"
    assert len(res.candidates) == 2
    assert reg.resolve("cusip", CUSIP_GOOG, date(2022, 1, 3)).resolved


def test_unknown_outcomes_say_why(sm_session):
    reg = SecurityRegistry(sm_session)
    sid = reg.create_security("test")
    reg.add_mapping(sid, m("s", IdentifierType.TICKER, "UNV", status=U))
    reg.add_mapping(sid, m("s", IdentifierType.TICKER, "REJ", status=R))
    reg.add_mapping(sid, m("s", IdentifierType.TICKER, "LATE", known_at=date(2024, 1, 2)))

    assert reg.resolve("ticker", "NOPE", date(2022, 1, 3)).reason_code == "no_mapping"
    assert reg.resolve("cusip", "bad", date(2022, 1, 3)).reason_code == "malformed_identifier"

    unv = reg.resolve("ticker", "UNV", date(2022, 1, 3))
    assert unv.outcome is ResolutionOutcome.UNKNOWN and unv.reason_code == "only_unvalidated"
    assert reg.resolve("ticker", "UNV", date(2022, 1, 3), include_unvalidated=True).security_id == sid

    assert reg.resolve("ticker", "REJ", date(2022, 1, 3)).reason_code == "no_usable_mapping"
    assert reg.resolve("ticker", "REJ", date(2022, 1, 3), include_unvalidated=True).outcome \
        is ResolutionOutcome.UNKNOWN

    assert reg.resolve("ticker", "LATE", date(2022, 1, 3), knowledge_date=date(2023, 1, 1)).reason_code \
        == "no_usable_mapping"
    assert reg.resolve("ticker", "LATE", date(2022, 1, 3), knowledge_date=date(2024, 1, 2)).resolved


def test_rejecting_a_mapping_is_a_new_version_and_stops_resolution(sm_session):
    reg = SecurityRegistry(sm_session)
    sid = reg.create_security("test")
    reg.add_mapping(sid, m("s", IdentifierType.TICKER, "XYZ", valid_from=date(2020, 1, 2)))
    assert reg.resolve("ticker", "XYZ", date(2021, 1, 4)).resolved
    reg.add_mapping(sid, m("s", IdentifierType.TICKER, "XYZ", valid_from=date(2020, 1, 2), status=R,
                           known_at=date(2021, 6, 1)))
    assert reg.resolve("ticker", "XYZ", date(2021, 1, 4)).outcome is ResolutionOutcome.UNKNOWN
    assert reg.resolve("ticker", "XYZ", date(2021, 1, 4), knowledge_date=date(2021, 1, 4)).resolved
    assert sm_session.query(SecurityIdentifierMapping).count() == 2
    assert reg.mappings_for(sid) == []


def test_resolved_reason_notes_an_open_start(sm_session):
    reg = SecurityRegistry(sm_session)
    sid = reg.create_security("test")
    reg.add_mapping(sid, m("s", IdentifierType.TICKER, "OPEN"))
    res = reg.resolve("ticker", "OPEN", date(1990, 1, 2))
    assert res.resolved and "no recorded start date" in res.reason


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------

def test_ticker_or_cik_alone_cannot_create_an_id(sm_session):
    reg = SecurityRegistry(sm_session)
    report = reg.ingest([
        m("t-only", IdentifierType.TICKER, "LONE", valid_from=date(2020, 1, 2)),
        m("cik-only", IdentifierType.CIK, "320193"),
        m("unvalidated", IdentifierType.CUSIP, CUSIP_MSFT, status=U),
    ])
    assert report.created == [] and report.rows_added == 0
    assert [s for s, _ in report.deferred] == ["t-only", "cik-only", "unvalidated"]
    assert all("cannot create an ID" in why for _, why in report.deferred)
    assert sm_session.query(Security).count() == 0


def test_ingest_creates_once_and_is_idempotent(sm_session):
    reg = SecurityRegistry(sm_session)
    rows = [
        m("aapl", IdentifierType.CUSIP, CUSIP_AAPL),
        m("aapl", IdentifierType.FIGI, FIGI_AAPL),
        m("aapl", IdentifierType.CIK, "320193"),
        m("aapl", IdentifierType.TICKER, "AAPL", valid_from=date(1980, 12, 12), exchange="XNAS"),
    ]
    first = reg.ingest(FakeMappingSource(rows))
    (_, sid), = first.created
    assert first.rows_added == 4

    second = reg.ingest(FakeMappingSource(rows))
    assert second.created == [] and second.attached == [("aapl", sid)]
    assert second.rows_added == 0 and second.rows_unchanged == 4
    assert sm_session.query(Security).count() == 1

    # A later delivery that knows only the FIGI still lands on the same ID.
    third = reg.ingest([m("figi-group", IdentifierType.FIGI, FIGI_AAPL),
                        m("figi-group", IdentifierType.TICKER, "AAPL", valid_from=date(1980, 12, 12),
                          exchange="XNAS")])
    assert third.attached == [("figi-group", sid)] and third.created == []
    assert {x.id_type for x in reg.mappings_for(sid)} == {IdentifierType.FIGI, IdentifierType.CUSIP,
                                                          IdentifierType.CIK, IdentifierType.TICKER}


def test_group_matching_two_existing_ids_is_flagged_and_never_merged(sm_session):
    reg = SecurityRegistry(sm_session)
    reg.ingest([m("a", IdentifierType.CUSIP, CUSIP_AAPL), m("b", IdentifierType.FIGI, FIGI_AAPL)])
    assert sm_session.query(Security).count() == 2
    before = sm_session.query(SecurityIdentifierMapping).count()

    report = reg.ingest([m("joined", IdentifierType.CUSIP, CUSIP_AAPL), m("joined", IdentifierType.FIGI, FIGI_AAPL)])
    assert report.created == [] and report.attached == []
    assert [s for s, _ in report.conflicts] == ["joined"] and report.flags_raised == 1
    assert sm_session.query(Security).count() == 2
    assert sm_session.query(SecurityIdentifierMapping).count() == before
    flag = sm_session.query(SecurityReviewFlag).one()
    assert flag.kind == FLAG_MAPPING_CONFLICT and "never merged" in flag.detail


def test_overlapping_ticker_from_ingest_is_stored_flagged_and_ambiguous(sm_session):
    reg = SecurityRegistry(sm_session)
    reg.ingest([m("a", IdentifierType.CUSIP, CUSIP_AAPL),
                m("a", IdentifierType.TICKER, "DUP", valid_from=date(2010, 1, 4), exchange="XNAS")])
    report = reg.ingest([m("b", IdentifierType.CUSIP, CUSIP_MSFT),
                         m("b", IdentifierType.TICKER, "DUP", valid_from=date(2015, 1, 2), exchange="XNAS")])
    assert report.flags_raised == 1
    assert sm_session.query(SecurityReviewFlag).one().kind == FLAG_TICKER_OVERLAP
    assert reg.resolve("ticker", "DUP", date(2012, 1, 3)).resolved
    assert reg.resolve("ticker", "DUP", date(2016, 1, 4)).outcome is ResolutionOutcome.AMBIGUOUS


def test_create_script_is_idempotent_and_reversible_and_app_startup_does_not_create_the_tables():
    from pathlib import Path

    from sqlalchemy import create_engine, inspect

    import app.models as models_pkg
    from app.models.security_master import SECURITY_MASTER_TABLES
    from scripts import create_security_master_tables as script

    engine = create_engine("sqlite://")
    script.migrate(engine)
    script.migrate(engine)
    assert set(inspect(engine).get_table_names()) == {m.__tablename__ for m in SECURITY_MASTER_TABLES}
    script.rollback(engine)
    assert inspect(engine).get_table_names() == []
    engine.dispose()
    # Offline only: the web app's model registry does not import this module.
    assert "security_master" not in Path(models_pkg.__file__).read_text()


def test_add_mapping_requires_an_existing_security(sm_session):
    with pytest.raises(KeyError):
        SecurityRegistry(sm_session).add_mapping("QS999999999", m("s", IdentifierType.TICKER, "X"))
