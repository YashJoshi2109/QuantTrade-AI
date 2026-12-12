"""Vendor asset ids: corroborating only, never a creator of security IDs, not point in time
before they were observed. Offline: the HTTP layer is wired to the in-repo fake."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from alpaca_fake import FakeAlpaca, make_http
from app.models.security_master import Security, SecurityReviewFlag
from data.providers.alpaca_http import EndpointNotAllowed
from data.providers.identifiers.alpaca_assets import (ERROR, FOUND, NOT_FOUND, AlpacaAssetProvider,
                                                      observation_from_response)
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.registry import ResolutionOutcome, SecurityRegistry
from data.security_master.status import HistoryStatus
from data.security_master.ticker_intervals import TickerObservation, apply_ticker_intervals, build_ticker_intervals
from data.security_master.vendor_asset import (ATTACHED, FLAGGED, NOT_ATTACHED, UNCHANGED, attach_asset_observation,
                                               status_evidence_from_asset, ticker_observation_from_asset)
from evidence_fakes import ev_session, make_security  # noqa: F401  (fixture)

DAY = date(2024, 6, 3)
ID_ONE = "0000aaaa-0000-4000-8000-000000000001"
ID_TWO = "0000aaaa-0000-4000-8000-000000000002"


def provider(assets, day=DAY):
    fake = FakeAlpaca()
    fake.assets.update(assets)
    http = make_http(fake)
    return AlpacaAssetProvider(http, now_fn=lambda: datetime(day.year, day.month, day.day, 21, tzinfo=timezone.utc)), fake


def asset(symbol, asset_id, status="active", tradable=True):
    return {"id": asset_id, "symbol": symbol, "status": status, "exchange": "NYSE", "tradable": tradable,
            "name": f"{symbol} Fixture Corp", "class": "us_equity"}


def test_the_client_reads_one_asset_record_through_the_get_only_layer():
    p, fake = provider({"FAKE": asset("FAKE", ID_ONE.upper()), "GONE": asset("GONE", ID_TWO, "inactive", False)})
    found = p.fetch("fake")
    assert found.outcome == FOUND and found.asset_id == ID_ONE and found.active and found.observed_on == DAY
    gone = p.fetch("GONE")
    assert gone.found and not gone.active and gone.tradable is False
    assert p.fetch("NOPE").outcome == NOT_FOUND
    assert [c["path"] for c in fake.calls] == ["/v2/assets/FAKE", "/v2/assets/GONE", "/v2/assets/NOPE"]
    with pytest.raises(EndpointNotAllowed):
        AlpacaAssetProvider(p.http, base_url="https://example.com").fetch("FAKE")
    with pytest.raises(EndpointNotAllowed):
        p.fetch("../v2/orders")


def test_unusable_answers_are_errors_not_absence():
    class R:
        def __init__(self, status, body=None, error=""):
            self.status, self.body, self.error = status, body, error

    assert observation_from_response("x", R(200, {"symbol": "X"}), DAY).outcome == ERROR
    assert observation_from_response("x", R(503, None, "unavailable"), DAY).outcome == ERROR
    assert observation_from_response("x", R(None, None, "timeout"), DAY).outcome == ERROR
    assert status_evidence_from_asset(observation_from_response("x", R(None), DAY)) is None


def test_a_vendor_asset_id_cannot_create_a_security(ev_session):
    with pytest.raises(ValueError, match="must start on or after"):
        IdentifierMapping("g", IdentifierType.VENDOR_ASSET, f"alpaca:{ID_ONE}", DAY, "alpaca:assets",
                          ValidationStatus.VALIDATED, date(2020, 1, 2))
    report = SecurityRegistry(ev_session).ingest([
        IdentifierMapping("g", IdentifierType.VENDOR_ASSET, f"alpaca:{ID_ONE}", DAY, "alpaca:assets",
                          ValidationStatus.VALIDATED, DAY),
        IdentifierMapping("g", IdentifierType.TICKER, "FAKE", DAY, "alpaca:assets", ValidationStatus.VALIDATED, DAY)])
    assert report.created == [] and report.deferred and ev_session.query(Security).count() == 0

    p, _ = provider({"FAKE": asset("FAKE", ID_ONE)})
    out = attach_asset_observation(ev_session, p.fetch("FAKE"))       # no security has FAKE
    assert out.outcome == NOT_ATTACHED and "cannot create a security" in out.reason
    assert ev_session.query(Security).count() == 0


def test_it_attaches_to_the_existing_security_from_its_observation_date_only(ev_session):
    sid = make_security(ev_session, "99000330", "FAKE", date(2024, 1, 2), date(2024, 12, 31))
    p, _ = provider({"FAKE": asset("FAKE", ID_ONE)})
    o = p.fetch("FAKE")
    first = attach_asset_observation(ev_session, o)
    assert first.outcome == ATTACHED and first.security_id == sid
    assert first.validation_status is ValidationStatus.VALIDATED
    assert attach_asset_observation(ev_session, o).outcome == UNCHANGED
    reg = SecurityRegistry(ev_session)
    assert reg.resolve(IdentifierType.VENDOR_ASSET, f"alpaca:{ID_ONE}", DAY).security_id == sid
    before = reg.resolve(IdentifierType.VENDOR_ASSET, f"alpaca:{ID_ONE}", date(2024, 5, 31))
    assert before.outcome is ResolutionOutcome.UNKNOWN and before.reason_code == "not_valid_on_date"
    assert ev_session.query(Security).count() == 1


def test_a_symbol_now_pointing_at_another_asset_is_flagged_not_attached(ev_session):
    sid = make_security(ev_session, "99000330", "FAKE", date(2024, 1, 2), date(2024, 12, 31))
    p, fake = provider({"FAKE": asset("FAKE", ID_ONE)})
    attach_asset_observation(ev_session, p.fetch("FAKE"))
    fake.assets["FAKE"] = asset("FAKE", ID_TWO)                     # the vendor reassigned the symbol
    later, _ = provider(fake.assets, day=date(2024, 7, 1))
    out = attach_asset_observation(ev_session, later.fetch("FAKE"))
    assert out.outcome == FLAGGED and "different asset" in out.reason
    assert ev_session.query(SecurityReviewFlag).filter_by(kind="vendor_asset_changed").count() == 1
    ids = {m.value for m in SecurityRegistry(ev_session).mappings_for(sid)
           if m.id_type is IdentifierType.VENDOR_ASSET}
    assert ids == {f"alpaca:{ID_ONE}"}

    # the same asset id showing up under a symbol of another security is a conflict
    other = make_security(ev_session, "99000440", "OTHR", date(2024, 1, 2), date(2024, 12, 31))
    moved, _ = provider({"OTHR": asset("OTHR", ID_ONE)}, day=date(2024, 7, 2))
    out = attach_asset_observation(ev_session, moved.fetch("OTHR"))
    assert out.outcome == FLAGGED and out.security_id == other
    assert ev_session.query(SecurityReviewFlag).filter_by(kind="vendor_asset_conflict").count() == 1


def test_an_inferred_ticker_only_supports_an_unvalidated_attachment(ev_session):
    sid = make_security(ev_session, "99000330")
    apply_ticker_intervals(ev_session, build_ticker_intervals([
        TickerObservation(sid, "FAKE", date(2024, 5, 1), date(2024, 5, 31), "sec_ftd", date(2024, 6, 20))],
        max_edge_days=7))
    p, _ = provider({"FAKE": asset("FAKE", ID_ONE)})
    out = attach_asset_observation(ev_session, p.fetch("FAKE"))
    assert out.outcome == ATTACHED and out.validation_status is ValidationStatus.UNVALIDATED
    reg = SecurityRegistry(ev_session)
    assert reg.resolve(IdentifierType.VENDOR_ASSET, f"alpaca:{ID_ONE}", DAY).outcome is ResolutionOutcome.UNKNOWN


def test_asset_records_are_never_terminal_evidence_and_never_dated_tickers():
    p, _ = provider({"FAKE": asset("FAKE", ID_ONE), "GONE": asset("GONE", ID_TWO, "inactive", False)})
    assert status_evidence_from_asset(p.fetch("FAKE")).status is HistoryStatus.ACTIVE
    assert status_evidence_from_asset(p.fetch("GONE")).status is HistoryStatus.MISSING_DATA
    assert status_evidence_from_asset(p.fetch("NOPE")).status is HistoryStatus.MISSING_DATA
    t = ticker_observation_from_asset("QS000000001", p.fetch("FAKE"))
    assert t is not None and t.pit_safe is False and t.first == t.last == DAY
    assert ticker_observation_from_asset("QS000000001", p.fetch("GONE")) is None
