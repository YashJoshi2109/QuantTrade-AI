"""Alpaca corporate actions into the corporate action store. No network."""
from __future__ import annotations

from datetime import date

import pytest

from alpaca_fake import FakeAlpaca, FakeResponse, make_http
from app.models.security_master import CorporateAction
from data.ingestion.alpaca_actions import ingest_corporate_actions
from data.security_master.alpaca_actions import SOURCE_UPPER_BOUND, KnownAtPolicy
from data.security_master.corporate_actions import CorporateActionStore
from data.security_master.registry import SecurityRegistry


@pytest.fixture
def sid(sm_session):
    return SecurityRegistry(sm_session).create_security("test")


def world() -> FakeAlpaca:
    fake = FakeAlpaca()
    fake.actions["forward_splits"] = [{"id": "s1", "symbol": "ACME", "ex_date": "2024-06-10",
                                       "process_date": "2024-06-10", "old_rate": 1, "new_rate": 10}]
    fake.actions["cash_dividends"] = [
        {"id": "d1", "symbol": "ACME", "ex_date": "2024-08-15", "payable_date": "2024-09-12", "rate": 0.75},
        {"id": "d2", "symbol": "OTHER", "ex_date": "2024-08-20", "payable_date": "2024-09-20", "rate": 0.10}]
    return fake


def test_upcoming_actions_are_recorded_as_known_on_the_day_they_were_seen(sm_session, sid):
    fake = world()
    report = ingest_corporate_actions(sm_session, make_http(fake), {"acme": sid, "OTHER": sid}, "2024-06-01",
                                      "2024-12-31", observed_on=date(2024, 6, 3))
    assert (report.status, report.recorded, report.unchanged, report.skipped) == ("stored", 3, 0, {})
    call = fake.calls[0]
    assert call["path"] == "/v1/corporate-actions"
    assert call["params"] == {"symbols": "ACME,OTHER", "start": "2024-06-01", "end": "2024-12-31",
                              "limit": 1000, "sort": "asc"}
    store = CorporateActionStore(sm_session)
    assert store.known_as_of(sid, date(2024, 6, 2)) == []
    assert {a.known_at for a in store.known_as_of(sid, date(2024, 6, 3))} == {date(2024, 6, 3)}
    again = ingest_corporate_actions(sm_session, make_http(fake), {"ACME": sid, "OTHER": sid}, "2024-06-01",
                                     "2024-12-31", observed_on=date(2024, 6, 4))
    assert (again.recorded, again.unchanged) == (0, 3)


def test_history_is_skipped_unless_the_upper_bound_is_asked_for(sm_session, sid):
    fake = world()
    args = (sm_session, make_http(fake), {"ACME": sid}, "2024-06-01", "2024-12-31")
    default = ingest_corporate_actions(*args, observed_on=date(2026, 12, 3))
    assert default.recorded == 0
    assert default.skipped == {"seen after its effective date: no honest known_at": 2}
    assert sm_session.query(CorporateAction).count() == 0

    opted = ingest_corporate_actions(*args, observed_on=date(2026, 12, 3),
                                     policy=KnownAtPolicy.EFFECTIVE_DATE_UPPER_BOUND)
    assert opted.recorded == 2 and opted.skipped == {}
    rows = sm_session.query(CorporateAction).all()
    assert {r.source for r in rows} == {SOURCE_UPPER_BOUND}
    assert all(r.known_at == r.effective_date and "upper bound" in r.note for r in rows)


def test_a_failed_or_unfinished_fetch_records_nothing(sm_session, sid):
    fake = world()
    fake.queue.append(FakeResponse(403, {"message": "forbidden."}))
    report = ingest_corporate_actions(sm_session, make_http(fake), {"ACME": sid}, "2024-06-01", "2024-12-31",
                                      observed_on=date(2024, 6, 3))
    assert (report.status, report.http_status, report.recorded) == ("error", 403, 0)
    fake.queue.extend(FakeResponse(429, {"message": "too many requests."},
                                   headers={"X-RateLimit-Reset": "1796399999"}) for _ in range(2))
    throttled = ingest_corporate_actions(sm_session, make_http(fake), {"ACME": sid}, "2024-06-01", "2024-12-31",
                                         observed_on=date(2024, 6, 3))
    assert throttled.status == "rate_limited"
    assert sm_session.query(CorporateAction).count() == 0


def test_bounds(sm_session, sid):
    http = make_http(world())
    with pytest.raises(ValueError):
        ingest_corporate_actions(sm_session, http, {}, "2024-01-01", "2024-12-31", observed_on=date(2024, 1, 1))
    with pytest.raises(ValueError):
        ingest_corporate_actions(sm_session, http, {"A": sid}, "2015-01-01", "2024-12-31",
                                 observed_on=date(2024, 1, 1))
    with pytest.raises(ValueError):
        ingest_corporate_actions(sm_session, http, {f"S{i}": sid for i in range(30)}, "2024-01-01", "2024-12-31",
                                 observed_on=date(2024, 1, 1))
