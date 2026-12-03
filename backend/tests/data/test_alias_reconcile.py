"""Ticker rename reconciliation: state machine, integrity checks, retries, quarantine, audit.

No network. The renames are shaped like the three measured pairs (FB->META
2022-06-09, ANTM->ELV 2022-06-28, SQ->XYZ 2025-01-21) and the BBBY ticker
reuse; prices are invented. The fake vendor answers the way the live run of
2026-12-03 did for ELV and XYZ: the old symbol has data as of its last day,
the new symbol has only its own bars with asof="-", and the new symbol with
the default asof returns the whole history.
"""
from __future__ import annotations

import inspect
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from alpaca_fake import Company, FakeAlpaca, FakeResponse, make_http
from app.models.security_lifecycle import (SECURITY_LIFECYCLE_TABLES, AliasQuarantinedBar, AliasTransition,
                                           AliasTransitionEvent)
from app.models.security_master import ImmutableRecordError, RawPriceBar, Security, SecurityReviewFlag
from data.ingestion.alpaca_raw import AlpacaRawIngestion, RawIngestTarget
from data.providers.ohlcv.alpaca import AlpacaRawProvider
from data.security_master import alias_reconcile as ar
from data.security_master.alias_join import FAIL, PASS, RETRY, check_calendar, check_coverage
from data.security_master.alias_reconcile import (AliasReconciler, IllegalTransition, RetryPolicy, State,
                                                  ingest_block_reason)
from data.security_master.alpaca_actions import map_corporate_actions
from data.security_master.fingerprint import FingerprintStore
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.raw_prices import RawBar
from data.security_master.registry import SecurityRegistry
from data.security_master.trading_calendar import SPECIAL_CLOSURES, TradingCalendar

D = date
START = D(2016, 1, 4)
PAIRS = [("FB", "META", D(2022, 6, 9)), ("ANTM", "ELV", D(2022, 6, 28)), ("SQ", "XYZ", D(2025, 1, 21))]
CAL = TradingCalendar()


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def forward(self, **kw):
        self.t += timedelta(**kw)


class Tampering(AlpacaRawProvider):
    """The real provider, with a hook to alter a fetched frame (to model a bad vendor answer)."""
    hook = None

    def fetch_raw(self, symbol, start_date, end_date, **kw):
        fetch = super().fetch_raw(symbol, start_date, end_date, **kw)
        if type(self).hook and fetch.result.has_data:
            fetch.result.bars = type(self).hook(symbol, kw.get("asof"), fetch.result.bars.copy())
        return fetch


@pytest.fixture(autouse=True)
def _no_hook():
    Tampering.hook = None
    yield
    Tampering.hook = None


@pytest.fixture
def session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base
    from app.models.security_master import SECURITY_MASTER_TABLES

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in SECURITY_MASTER_TABLES + SECURITY_LIFECYCLE_TABLES])
    s = sessionmaker(bind=engine)()
    yield s
    s.close()
    engine.dispose()


def renamed(old, new, eff, base=100.0) -> Company:
    return Company([(old, None, eff - timedelta(days=1)), (new, eff, None)], START, D(2026, 12, 2), base=base)


def ticker(session, sid, symbol, valid_from=None, valid_to=None):
    SecurityRegistry(session).add_mapping(sid, IdentifierMapping(
        subject_key=f"t:{sid}", id_type=IdentifierType.TICKER, value=symbol,
        known_at=valid_from or valid_to or D(2016, 1, 4), source="test",
        validation_status=ValidationStatus.VALIDATED, valid_from=valid_from, valid_to=valid_to))


def security_with_rename(session, old, new, eff) -> str:
    sid = SecurityRegistry(session).create_security("test")
    ticker(session, sid, old, valid_to=eff - timedelta(days=1))
    ticker(session, sid, new, valid_from=eff)
    return sid


class Rig:
    def __init__(self, session, companies, policy=None, provider_cls=AlpacaRawProvider):
        self.session = session
        self.clock = Clock()
        self.fake = FakeAlpaca(companies)
        self.provider = provider_cls(make_http(self.fake), now=self.clock)
        self.rec = AliasReconciler(session, self.provider, policy=policy, now=self.clock)

    def bars(self):
        return self.session.query(RawPriceBar).order_by(RawPriceBar.bar_date).all()

    def events(self, tid):
        return [(e.from_state, e.to_state, e.trigger, e.attempt) for e in self.rec.history(tid)]


@pytest.fixture
def rig(session):
    def make(old="ANTM", new="ELV", eff=D(2022, 6, 28), **kw):
        sid = security_with_rename(session, old, new, eff)
        r = Rig(session, kw.pop("companies", None) or [renamed(old, new, eff)], **kw)
        r.sid = sid
        (det,) = r.rec.detect_from_registry(sid)
        assert det.registered
        r.tid = det.transition_id
        return r
    return make


def check(outcome, name):
    return next(c for c in outcome.checks if c.name == name)


# ---------------------------------------------------------------------------
# Trading calendar and the shared join checks
# ---------------------------------------------------------------------------

def test_calendar_knows_weekends_holidays_and_the_special_closure_in_the_sq_window():
    assert not CAL.is_session(D(2025, 1, 18)) and not CAL.is_session(D(2025, 1, 20))      # weekend, MLK day
    assert D(2025, 1, 9) in SPECIAL_CLOSURES and not CAL.is_session(D(2025, 1, 9))
    assert CAL.next_session(D(2025, 1, 17)) == D(2025, 1, 21) and CAL.prev_session(D(2025, 1, 21)) == D(2025, 1, 17)
    assert len(CAL.sessions(D(2024, 11, 22), D(2025, 1, 17))) == 37      # what Alpaca returned for SQ
    assert len(CAL.sessions(D(2022, 4, 29), D(2022, 6, 27))) == 40       # ... and for ANTM
    assert CAL.shift(D(2025, 1, 21), -1) == D(2025, 1, 17) and CAL.on_or_after(D(2025, 1, 18)) == D(2025, 1, 21)


def test_adjacency_is_judged_in_trading_sessions_not_calendar_days():
    old = CAL.sessions(D(2025, 1, 2), D(2025, 1, 17))
    new = CAL.sessions(D(2025, 1, 21), D(2025, 1, 31))
    ok = check_calendar(old, new, D(2025, 1, 21), CAL)
    assert ok.outcome == PASS and ok.evidence["calendar_days_apart"] == 4
    gap = check_calendar(old[:-1], new, D(2025, 1, 21), CAL)                # Friday's bar is missing
    assert gap.outcome == FAIL and gap.evidence["sessions_between"] == ["2025-01-17"]
    late = check_calendar(old, new[1:], D(2025, 1, 21), CAL)
    assert late.outcome == FAIL and "1 trading session(s) between" in late.reason
    shifted = check_calendar(old[:-1], [old[-1]] + new, D(2025, 1, 21), CAL)
    assert shifted.outcome == FAIL and "not at the effective date" in shifted.reason
    assert check_calendar([], new, D(2025, 1, 21), CAL).outcome == FAIL       # not evaluable is not a pass
    assert check_calendar(old, new, D(2025, 1, 20), CAL).outcome == FAIL      # a holiday cannot be effective


def test_coverage_needs_every_session_once_and_on_one_side_only():
    ws, eff, we = D(2025, 1, 2), D(2025, 1, 21), D(2025, 1, 31)
    old, new = CAL.sessions(ws, D(2025, 1, 17)), CAL.sessions(eff, we)
    assert check_coverage(old, new, ws, eff, we, CAL).outcome == PASS
    for bad_old, bad_new, text in [
        (old[:3] + old[4:], new, "1 missing old-alias session(s)"),
        (old, new[:-1], "1 missing new-alias session(s)"),
        (old, new + [new[2]], "1 duplicate date(s)"),
        (old, [old[-1]] + new, "1 date(s) on both aliases"),
        (old + [D(2025, 1, 9)], new, "1 bar(s) outside the expected sessions"),
    ]:
        res = check_coverage(bad_old, bad_new, ws, eff, we, CAL)
        assert res.outcome == FAIL and text in res.reason, res.reason
    assert check_coverage(old, [], ws, eff, D(2025, 1, 20), CAL).outcome == FAIL    # no session on the new side


# ---------------------------------------------------------------------------
# Detection and canonical ID
# ---------------------------------------------------------------------------

def test_registry_detection_registers_once_and_moves_nothing(rig, session):
    r = rig()
    t = session.get(AliasTransition, r.tid)
    assert (t.security_id, t.old_symbol, t.new_symbol, t.effective_date, t.detected_by) == (
        r.sid, "ANTM", "ELV", D(2022, 6, 28), "registry")
    assert r.rec.state(r.tid) is State.PENDING and r.events(r.tid) == [(None, "pending", "detected:registry", 0)]
    again = r.rec.detect_from_registry()
    assert [(d.registered, d.transition_id, d.reason) for d in again] == [(False, r.tid, "already registered")]
    assert session.query(AliasTransition).count() == 1 and session.query(AliasTransitionEvent).count() == 1
    assert r.bars() == [] and r.fake.calls == [] and session.query(Security).count() == 1


def test_a_vendor_name_change_registers_only_what_the_registry_confirms(rig, session):
    r = rig("SQ", "XYZ", D(2025, 1, 21))
    session.query(AliasTransition).count()
    page = {"corporate_actions": {"name_changes": [
        {"id": "n1", "old_symbol": "SQ", "new_symbol": "XYZ", "process_date": "2025-01-21"},
        {"id": "n2", "old_symbol": "AAA", "new_symbol": "BBB", "process_date": "2025-01-21"}]}}
    actions = map_corporate_actions([page], observed_on=D(2025, 1, 2)).mapped
    first = r.rec.detect_from_vendor_events(actions)
    assert [(d.registered, d.transition_id) for d in first] == [(False, r.tid), (False, None)]
    assert first[0].reason == "already registered"            # the same rename the registry already produced
    assert "alias not resolved to one security" in first[1].reason and "no_mapping" in first[1].reason
    r.rec.detect_from_vendor_events(actions)                   # detecting again changes nothing
    assert session.query(AliasTransition).count() == 1
    flags = session.query(SecurityReviewFlag).filter_by(kind=ar.FLAG_RENAME_NOT_RECONCILED).all()
    assert len(flags) == 1 and "AAA->BBB" in flags[0].detail


def test_vendor_event_alone_registers_when_both_aliases_are_one_security(session):
    sid = security_with_rename(session, "FB", "META", D(2022, 6, 9))
    r = Rig(session, [renamed("FB", "META", D(2022, 6, 9))])
    page = {"corporate_actions": {"name_changes": [
        {"id": "n9", "old_symbol": "FB", "new_symbol": "META", "process_date": "2022-06-09"}]}}
    (det,) = r.rec.detect_from_vendor_events(map_corporate_actions([page], observed_on=D(2022, 6, 1)).mapped)
    assert det.registered and session.get(AliasTransition, det.transition_id).security_id == sid
    assert r.events(det.transition_id) == [(None, "pending", "detected:vendor_event", 0)]


def test_ticker_reuse_is_never_a_rename(session):
    """BBBY: the old company until 2023-05-02, another company from 2025-08-29."""
    reg = SecurityRegistry(session)
    old_co, new_co = reg.create_security("test"), reg.create_security("test")
    ticker(session, old_co, "BBBY", valid_to=D(2023, 5, 2))
    ticker(session, new_co, "BYON", valid_from=D(2023, 11, 6), valid_to=D(2025, 8, 28))
    ticker(session, new_co, "BBBY", valid_from=D(2025, 8, 29))
    r = Rig(session, [])
    dets = r.rec.detect_from_registry()
    # The only rename is BYON -> BBBY inside the SECOND company; the two BBBY eras are not linked.
    assert [(d.old_symbol, d.new_symbol, d.registered) for d in dets] == [("BYON", "BBBY", True)]
    assert session.get(AliasTransition, dets[0].transition_id).security_id == new_co
    page = {"corporate_actions": {"name_changes": [
        {"id": "x", "old_symbol": "BBBY", "new_symbol": "BBBYQ", "process_date": "2023-05-03"}]}}
    (ev,) = r.rec.detect_from_vendor_events(map_corporate_actions([page], observed_on=D(2023, 5, 1)).mapped)
    assert not ev.registered and "no_mapping" in ev.reason
    refused = r.rec.register(old_co, "BBBY", "BBBY", D(2025, 8, 29), detected_by="manual")
    assert not refused.registered
    cross = r.rec.canonical_security("BBBY", "BYON", D(2023, 11, 6))
    assert cross[0] is None and "not_valid_on_date" in cross[1]
    assert session.query(AliasTransition).count() == 1 and r.fake.calls == []


def test_aliases_that_are_two_securities_are_refused_with_the_reason(session):
    reg = SecurityRegistry(session)
    a, b = reg.create_security("test"), reg.create_security("test")
    ticker(session, a, "OLD", valid_to=D(2024, 3, 1))
    ticker(session, b, "NEW", valid_from=D(2024, 3, 4))
    r = Rig(session, [])
    assert r.rec.detect_from_registry() == []                 # different securities: nothing adjoins
    det = r.rec.register(a, "OLD", "NEW", D(2024, 3, 4), detected_by="manual")
    assert not det.registered and f"OLD is {a} and NEW is {b}: two securities" in det.reason
    assert session.query(AliasTransition).count() == 0
    assert session.query(SecurityReviewFlag).filter_by(kind=ar.FLAG_RENAME_NOT_RECONCILED).count() == 1


def test_mappings_with_a_trading_session_between_them_do_not_adjoin(session):
    sid = SecurityRegistry(session).create_security("test")
    ticker(session, sid, "OLD", valid_to=D(2024, 3, 1))        # Friday
    ticker(session, sid, "NEW", valid_from=D(2024, 3, 6))      # Wednesday: Monday and Tuesday in between
    assert Rig(session, []).rec.detect_from_registry() == []


# ---------------------------------------------------------------------------
# Happy path, one per measured pair
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("old,new,eff", PAIRS)
def test_a_rename_is_verified_and_both_sides_land_under_one_security(rig, session, old, new, eff):
    r = rig(old, new, eff)
    out = r.rec.advance(r.tid)
    assert out.state is State.VERIFIED and out.changed and out.attempt == 1
    assert [(c.name, c.outcome) for c in out.checks] == [(n, PASS) for n in ar.CHECK_NAMES]
    assert out.appended == {"old_inserted": 30, "old_unchanged": 0, "old_restated": 0,
                            "new_inserted": 30, "new_unchanged": 0, "new_restated": 0}
    bars = r.bars()
    assert len(bars) == 60 and {b.security_id for b in bars} == {r.sid}
    assert {b.source for b in bars} == {"alpaca:sip:raw"} and len({b.bar_date for b in bars}) == 60
    assert bars[29].bar_date == CAL.prev_session(eff) and bars[30].bar_date == eff
    assert r.events(r.tid) == [(None, "pending", "detected:registry", 0), ("pending", "reconciling", "advance", 0),
                               ("reconciling", "verified", "checks_passed", 1)]
    assert FingerprintStore(session).get(r.sid, "alpaca:sip:raw") is not None

    # The asof policy, as sent.
    day_before = (eff - timedelta(days=1)).isoformat()
    sent = [(c["params"]["symbols"], c["params"].get("asof"), c["params"]["start"][:10], c["params"]["end"][:10])
            for c in r.fake.calls]
    ws = CAL.shift(eff, -30).isoformat()
    assert sent == [(old, day_before, ws, day_before), (new, None, ws, day_before),
                    (new, "-", eff.isoformat(), CAL.shift(eff, 29).isoformat())]
    assert all(c["params"]["adjustment"] == "raw" for c in r.fake.calls)
    if old == "SQ":
        assert check(out, "calendar").evidence["calendar_days_apart"] == 4       # weekend + MLK day
        assert check(out, "calendar").evidence["last_old_bar"] == "2025-01-17"


def test_rerunning_a_verified_transition_is_a_no_op(rig, session):
    r = rig()
    r.rec.advance(r.tid)
    events, calls = session.query(AliasTransitionEvent).count(), len(r.fake.calls)
    again = r.rec.advance(r.tid)
    assert again.state is State.VERIFIED and not again.changed and "already verified" in again.detail
    assert r.rec.advance_due() == [] and r.rec.due() == []
    assert session.query(AliasTransitionEvent).count() == events and len(r.fake.calls) == calls
    assert len(r.bars()) == 60
    with pytest.raises(IllegalTransition):
        r.rec.approve(r.tid, approved_by="ops", reason="again")


# ---------------------------------------------------------------------------
# Retries: bounded, resumable, never sleeping
# ---------------------------------------------------------------------------

def test_mapping_not_ready_on_day_one_then_ready_later(rig, session):
    r = rig()
    r.fake.empty_symbols = {"ELV"}                             # the vendor has nothing under the new symbol yet
    first = r.rec.advance(r.tid)
    assert first.state is State.RECONCILING and first.attempt == 1
    assert first.next_attempt_not_before == datetime(2026, 12, 3, 16, 0)       # now + base_delay, persisted
    assert {c.name: c.outcome for c in first.checks} == {"identity": RETRY, "calendar": RETRY, "coverage": RETRY,
                                                         "fingerprint": RETRY}
    assert "empty_200 for ELV" in check(first, "calendar").reason
    assert r.bars() == [] and session.query(AliasQuarantinedBar).count() == 0

    calls = len(r.fake.calls)
    early = r.rec.advance(r.tid)                               # asked again too soon: nothing happens
    assert not early.changed and early.detail == "not due yet" and len(r.fake.calls) == calls
    assert r.rec.advance_due() == []
    assert r.provider.http.sleeps == []                        # the workflow never sleeps

    r.clock.forward(hours=1)
    r.fake.empty_symbols = set()
    (done,) = r.rec.advance_due()
    assert done.state is State.VERIFIED and done.attempt == 2 and len(r.bars()) == 60
    assert r.events(r.tid)[1:] == [("pending", "reconciling", "advance", 0),
                                   ("reconciling", "reconciling", "retry_scheduled", 1),
                                   ("reconciling", "verified", "checks_passed", 2)]


def test_rate_limits_and_errors_are_retry_eligible_too(rig):
    r = rig()
    r.rec.provider.http.max_retries = 0
    r.fake.queue.append(FakeResponse(429, {"message": "too many requests."},
                                     headers={"X-RateLimit-Reset": "1796399999"}))
    out = r.rec.advance(r.tid)
    assert out.state is State.RECONCILING and "rate_limited for ANTM" in check(out, "identity").reason
    r.clock.forward(hours=1)
    r.fake.queue.append(FakeResponse(500, {"message": "internal server error"}))
    out = r.rec.advance(r.tid)
    assert out.state is State.RECONCILING and out.attempt == 2
    assert out.next_attempt_not_before == datetime(2026, 12, 3, 18, 0)         # the wait doubles


def test_attempt_bound_exhausted_goes_to_quarantine(rig, session):
    r = rig(policy=RetryPolicy(max_attempts=3))
    r.fake.empty_symbols = {"ELV"}
    states = []
    for _ in range(3):
        states.append(r.rec.advance(r.tid).state)
        r.clock.forward(hours=5)
    assert states == [State.RECONCILING, State.RECONCILING, State.QUARANTINED]
    last = r.rec.history(r.tid)[-1]
    assert (last.trigger, last.attempt) == ("retry_bound_exhausted", 3)
    assert "retry bound exhausted after 3 attempt(s)" in last.detail and "calendar" in last.detail
    assert r.bars() == []
    held = session.query(AliasQuarantinedBar).all()            # what was fetched is kept as evidence
    assert len(held) == 30 and {h.side for h in held} == {"old"} and {h.symbol for h in held} == {"ANTM"}
    assert r.rec.advance(r.tid).changed is False and r.rec.due() == []         # not retried forever


def test_elapsed_time_bound_exhausted_goes_to_quarantine(rig):
    r = rig(policy=RetryPolicy(max_attempts=50, max_elapsed=timedelta(hours=6), base_delay=timedelta(hours=4)))
    r.fake.empty_symbols = {"ELV"}
    assert r.rec.advance(r.tid).state is State.RECONCILING
    r.clock.forward(hours=4)
    assert r.rec.advance(r.tid).state is State.RECONCILING
    r.clock.forward(hours=8)
    out = r.rec.advance(r.tid)
    assert out.state is State.QUARANTINED and out.attempt == 3 and "12:00:00" in out.detail


def test_new_alias_whose_first_session_is_not_complete_waits(session):
    eff = D(2026, 12, 3)                                       # "today" for the clock
    sid = security_with_rename(session, "OLD", "NEW", eff)
    r = Rig(session, [renamed("OLD", "NEW", eff)])
    (det,) = r.rec.detect_from_registry(sid)
    out = r.rec.advance(det.transition_id)
    assert out.state is State.RECONCILING
    assert "first session is not complete yet" in check(out, "coverage").reason


def test_vendor_not_found_is_a_failure_not_a_retry(rig):
    r = rig()
    r.fake.queue.append(FakeResponse(404, {"message": "symbol not found"}))
    out = r.rec.advance(r.tid)
    assert out.state is State.QUARANTINED and check(out, "identity").outcome == FAIL
    assert "reports ANTM as not found" in check(out, "identity").reason


# ---------------------------------------------------------------------------
# Integrity failures: each one quarantines with its own reason
# ---------------------------------------------------------------------------

def quarantined(r, session, failed, text):
    out = r.rec.advance(r.tid)
    assert out.state is State.QUARANTINED, [(c.name, c.outcome, c.reason) for c in out.checks]
    assert sorted(c.name for c in out.checks if c.outcome == FAIL) == sorted(failed)
    assert any(text in c.reason for c in out.checks if c.outcome == FAIL), [c.reason for c in out.checks]
    assert r.bars() == []                                      # nothing reaches the raw store
    assert session.query(AliasQuarantinedBar).count() > 0
    assert r.rec.history(r.tid)[-1].trigger == "checks_failed"
    return out


def test_a_gap_between_the_aliases_quarantines(session, rig):
    eff = D(2022, 6, 28)
    companies = [Company([("ANTM", None, eff - timedelta(days=1))], START, eff - timedelta(days=1)),
                 Company([("ELV", None, None)], D(2022, 7, 1), D(2026, 12, 2))]       # three sessions missing
    r = rig(companies=companies)
    out = quarantined(r, session, ["calendar", "coverage"], "3 trading session(s) between")
    assert "3 missing new-alias session(s) (first 2022-06-28)" in check(out, "coverage").reason
    assert check(out, "fingerprint").outcome == RETRY          # could not be evaluated: not a pass


def test_a_missing_session_inside_one_side_quarantines(session, rig):
    r = rig(provider_cls=Tampering)
    Tampering.hook = lambda sym, asof, df: df.drop(df.index[25]).reset_index(drop=True) if sym == "ANTM" else df
    quarantined(r, session, ["coverage"], "1 missing old-alias session(s)")


def test_an_overlapping_date_quarantines(session, rig):
    r = rig(provider_cls=Tampering)

    def overlap(sym, asof, df):
        if sym == "ELV" and asof == "-":
            extra = df.iloc[[0]].copy()
            extra["date"] = pd.Timestamp(CAL.prev_session(D(2022, 6, 28)))
            return pd.concat([extra, df], ignore_index=True)
        return df

    Tampering.hook = overlap
    out = quarantined(r, session, ["calendar", "coverage"], "1 date(s) on both aliases")
    assert "not after the old alias ends" in check(out, "calendar").reason


def test_a_duplicate_date_quarantines(session, rig):
    r = rig(provider_cls=Tampering)
    Tampering.hook = lambda sym, asof, df: (pd.concat([df, df.iloc[[3]]], ignore_index=True)
                                            if sym == "ELV" and asof == "-" else df)
    quarantined(r, session, ["coverage"], "1 duplicate date(s)")


def test_a_cross_alias_fingerprint_mismatch_quarantines(session, rig):
    r = rig(provider_cls=Tampering)

    def other_bars(sym, asof, df):
        if sym == "ELV" and asof is None:                      # the old dates requested under the new symbol
            df.loc[2, "close"] = df.loc[2, "close"] + 1.0
        return df

    Tampering.hook = other_bars
    out = quarantined(r, session, ["fingerprint"], "differ")
    ev = check(out, "fingerprint").evidence
    assert ev["old_digest"] != ev["new_digest"] and ev["cross_alias"].startswith("mismatch")


def test_a_stored_fingerprint_that_disagrees_quarantines(session, rig):
    r = rig()
    ws = CAL.shift(D(2022, 6, 28), -30)
    other = [RawBar(d, 5.0, 6.0, 4.0, 5.5, 1000.0) for d in CAL.sessions(ws, D(2022, 6, 27))[:20]]
    assert FingerprintStore(session).verify_or_register(r.sid, "alpaca:sip:raw", other).registered
    out = quarantined(r, session, ["fingerprint"], "differ from the security's stored fingerprint")
    assert check(out, "fingerprint").evidence["stored_bars_changed"] == 20


def test_too_few_bars_to_fingerprint_is_a_failure_not_a_pass(session, rig):
    r = rig(policy=RetryPolicy(sessions_before=10))
    out = quarantined(r, session, ["fingerprint"], "fewer than 20 bars to fingerprint")
    assert "not evaluated" in check(out, "fingerprint").reason


def test_bars_keyed_by_another_symbol_fail_identity(session, rig):
    r = rig(provider_cls=Tampering)
    Tampering.hook = lambda sym, asof, df: df.assign(symbol="OTHER") if sym == "ANTM" else df
    quarantined(r, session, ["identity"], "keyed ['OTHER']")


def test_aliases_that_resolve_to_two_ids_at_reconcile_time_quarantine(session):
    reg = SecurityRegistry(session)
    a, b = reg.create_security("test"), reg.create_security("test")
    ticker(session, a, "ANTM", valid_to=D(2022, 6, 27))
    ticker(session, b, "ELV", valid_from=D(2022, 6, 28))
    r = Rig(session, [renamed("ANTM", "ELV", D(2022, 6, 28))])
    t = AliasTransition(security_id=a, old_symbol="ANTM", new_symbol="ELV", effective_date=D(2022, 6, 28),
                        transition_key="forced", detected_by="manual")      # written around register()
    session.add(t)
    session.flush()
    r.rec._event(t.id, State.PENDING, "detected:manual")
    out = r.rec.advance(t.id)
    assert out.state is State.QUARANTINED and check(out, "identity").outcome == FAIL
    assert f"ANTM is {a} and ELV is {b}: two securities" in check(out, "identity").reason
    assert r.bars() == []


# ---------------------------------------------------------------------------
# An unverified transition blocks ordinary ingest
# ---------------------------------------------------------------------------

def test_unverified_transition_blocks_ingest_at_and_after_the_effective_date(rig, session):
    r = rig()
    ingest = AlpacaRawIngestion(session, r.provider)
    eff = D(2022, 6, 28)

    before = ingest.run([RawIngestTarget("ANTM", r.sid)], "2022-05-02", "2022-06-27").outcomes[0]
    assert before.state == "stored" and before.inserted == 39                 # old alias, before: unaffected
    stored, calls = len(r.bars()), len(r.fake.calls)

    across = ingest.run([RawIngestTarget("ANTM", r.sid)], "2022-06-01", "2022-07-15").outcomes[0]
    assert across.state == "blocked_pending_rename" and not across.retryable
    assert "ANTM->ELV effective 2022-06-28 (state pending)" in across.detail and "crosses it" in across.detail
    after = ingest.run([RawIngestTarget("ELV", r.sid)], "2022-06-28", "2022-07-15").outcomes[0]
    assert after.state == "blocked_pending_rename" and "lies after it" in after.detail
    assert len(r.bars()) == stored and len(r.fake.calls) == calls             # nothing fetched, nothing stored

    assert ingest_block_reason(session, r.sid, D(2022, 1, 3), eff - timedelta(days=1)) is None
    assert ingest_block_reason(session, r.sid, eff, eff) is not None
    other = SecurityRegistry(session).create_security("test")
    assert ingest_block_reason(session, other, D(2022, 1, 3), D(2022, 12, 30)) is None

    assert r.rec.advance(r.tid).state is State.VERIFIED
    assert ingest_block_reason(session, r.sid, D(2022, 6, 1), D(2022, 7, 15)) is None
    ok = ingest.run([RawIngestTarget("ELV", r.sid)], "2022-06-28", "2022-07-15").outcomes[0]
    assert ok.state == "stored" and ok.restated == 0


def test_quarantined_and_reconciling_transitions_block_too(rig, session):
    r = rig(policy=RetryPolicy(max_attempts=2))
    r.fake.empty_symbols = {"ELV"}
    r.rec.advance(r.tid)
    assert "state reconciling" in ingest_block_reason(session, r.sid, D(2022, 6, 1), D(2022, 7, 15))
    r.clock.forward(hours=2)
    r.rec.advance(r.tid)
    assert "state quarantined" in ingest_block_reason(session, r.sid, D(2022, 6, 28), D(2022, 7, 15))


def test_without_lifecycle_tables_nothing_is_blocked(sm_session):
    sid = SecurityRegistry(sm_session).create_security("test")
    assert ar.lifecycle_tables_exist(sm_session) is False
    assert ingest_block_reason(sm_session, sid, D(2022, 1, 3), D(2022, 12, 30)) is None


# ---------------------------------------------------------------------------
# Atomicity
# ---------------------------------------------------------------------------

def test_a_failure_mid_append_leaves_no_bars_and_no_state_change(rig, session, monkeypatch):
    r = rig()
    session.commit()
    real = r.rec.store.append_bars
    calls = {"n": 0}

    def fails_on_the_second_side(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("disk full")
        return real(*a, **kw)

    monkeypatch.setattr(r.rec.store, "append_bars", fails_on_the_second_side)
    with pytest.raises(RuntimeError, match="disk full"):
        r.rec.advance(r.tid)
    assert calls["n"] == 2                                     # the old side HAD been appended in the savepoint
    assert r.bars() == [] and session.query(AliasQuarantinedBar).count() == 0
    assert r.rec.state(r.tid) is State.PENDING and session.query(AliasTransitionEvent).count() == 1
    assert FingerprintStore(session).get(r.sid, "alpaca:sip:raw") is None
    session.commit()                                           # the outer transaction is still usable
    assert r.bars() == []

    monkeypatch.setattr(r.rec.store, "append_bars", real)
    assert r.rec.advance(r.tid).state is State.VERIFIED and len(r.bars()) == 60


def test_a_failure_while_writing_the_verified_event_rolls_the_bars_back(rig, session, monkeypatch):
    r = rig()
    real = r.rec._event

    def fails_on_verified(tid, to_state, *a, **kw):
        if to_state is State.VERIFIED:
            raise RuntimeError("audit write failed")
        return real(tid, to_state, *a, **kw)

    monkeypatch.setattr(r.rec, "_event", fails_on_verified)
    with pytest.raises(RuntimeError):
        r.rec.advance(r.tid)
    assert r.bars() == [] and r.rec.state(r.tid) is State.PENDING


# ---------------------------------------------------------------------------
# Quarantine: approval plus revalidation, never approval alone
# ---------------------------------------------------------------------------

def test_release_needs_approval_and_passing_checks(rig, session):
    r = rig(provider_cls=Tampering)
    Tampering.hook = lambda sym, asof, df: df.drop(df.index[25]).reset_index(drop=True) if sym == "ANTM" else df
    assert r.rec.advance(r.tid).state is State.QUARANTINED

    # Approved while the data is still bad: every check runs again, fails again, nothing is released.
    still_bad = r.rec.approve(r.tid, approved_by="yash", reason="looked fine to me")
    assert still_bad.state is State.QUARANTINED and check(still_bad, "coverage").outcome == FAIL
    assert [c.name for c in still_bad.checks] == list(ar.CHECK_NAMES)
    assert r.bars() == []

    # Approved after the vendor data is right: the same checks pass and only then are bars appended.
    Tampering.hook = None
    released = r.rec.approve(r.tid, approved_by="yash", reason="vendor backfilled 2022-06-03")
    assert released.state is State.VERIFIED and len(r.bars()) == 60
    assert [(c.name, c.outcome) for c in released.checks] == [(n, PASS) for n in ar.CHECK_NAMES]
    assert r.events(r.tid)[2:] == [
        ("reconciling", "quarantined", "checks_failed", 1),
        ("quarantined", "reconciling", "manual_approval", 0), ("reconciling", "quarantined", "checks_failed", 1),
        ("quarantined", "reconciling", "manual_approval", 0), ("reconciling", "verified", "checks_passed", 1)]
    approvals = [e for e in r.rec.history(r.tid) if e.trigger == "manual_approval"]
    assert [(e.actor, e.detail) for e in approvals] == [("yash", "looked fine to me"),
                                                        ("yash", "vendor backfilled 2022-06-03")]
    assert all(e.at == datetime(2026, 12, 3, 15, 0) for e in approvals)
    # The bars held in quarantine stay there as evidence; they were not what got appended.
    assert session.query(AliasQuarantinedBar).count() == 2 * (29 + 30)


def test_approval_that_meets_a_not_ready_vendor_waits_and_does_not_release(rig):
    r = rig(policy=RetryPolicy(max_attempts=1))
    r.fake.empty_symbols = {"ELV"}
    assert r.rec.advance(r.tid).state is State.QUARANTINED     # one attempt allowed, mapping not there
    r.rec.policy = RetryPolicy()
    waiting = r.rec.approve(r.tid, approved_by="ops", reason="vendor says tomorrow")
    assert waiting.state is State.RECONCILING and r.bars() == []


def test_there_is_no_way_to_skip_the_checks():
    assert list(inspect.signature(AliasReconciler.approve).parameters) == ["self", "transition_id", "approved_by",
                                                                           "reason"]
    assert list(inspect.signature(AliasReconciler.advance).parameters) == ["self", "transition_id"]
    assert list(inspect.signature(AliasReconciler.advance_due).parameters) == ["self", "limit", "commit"]
    assert list(inspect.signature(AliasReconciler.run_checks).parameters) == ["self", "t"]
    source = Path(ar.__file__).read_text()
    code = "\n".join(line for line in source.split('"""')[2::2])            # everything outside docstrings
    assert not re.search(r"\b(force|bypass|skip_checks|override|unsafe)\b", code)
    # VERIFIED is written in exactly one place, and append_bars is called in exactly one place: _attempt,
    # after "every check passed".
    assert code.count("State.VERIFIED, \"checks_passed\"") == 1 and code.count("self._event(t.id, State.VERIFIED") == 1
    assert code.count(".append_bars(") == 1
    body = inspect.getsource(AliasReconciler._attempt)
    assert body.index("any(c.outcome == FAIL") < body.index("any(c.outcome != PASS") < body.index(".append_bars(")


def test_approval_requires_a_person_a_reason_and_a_quarantined_transition(rig):
    r = rig()
    with pytest.raises(IllegalTransition):
        r.rec.approve(r.tid, approved_by="ops", reason="x")    # PENDING cannot be approved into anything
    assert r.rec.state(r.tid) is State.PENDING and r.bars() == []
    r.fake.empty_symbols = {"ELV"}
    r.rec.policy = RetryPolicy(max_attempts=1)
    r.rec.advance(r.tid)
    for who, why in (("", "reason"), ("ops", " ")):
        with pytest.raises(ValueError):
            r.rec.approve(r.tid, approved_by=who, reason=why)
    with pytest.raises(KeyError):
        r.rec.approve(999, approved_by="ops", reason="x")


# ---------------------------------------------------------------------------
# State machine and audit trail
# ---------------------------------------------------------------------------

def test_illegal_transitions_raise(rig):
    r = rig()
    for to in (State.VERIFIED, State.QUARANTINED, State.PENDING):
        with pytest.raises(IllegalTransition):
            r.rec._event(r.tid, to, "test")                    # PENDING can only go to RECONCILING
    r.rec.advance(r.tid)
    for to in State:
        with pytest.raises(IllegalTransition, match="verified -> "):
            r.rec._event(r.tid, to, "test")                    # nothing leaves VERIFIED
    assert set(ar.LEGAL_TRANSITIONS) == {
        (None, State.PENDING), (State.PENDING, State.RECONCILING), (State.RECONCILING, State.RECONCILING),
        (State.RECONCILING, State.VERIFIED), (State.RECONCILING, State.QUARANTINED),
        (State.QUARANTINED, State.RECONCILING)}


def test_quarantined_cannot_reach_verified_directly(rig):
    r = rig(policy=RetryPolicy(max_attempts=1))
    r.fake.empty_symbols = {"ELV"}
    r.rec.advance(r.tid)
    with pytest.raises(IllegalTransition, match="quarantined -> verified"):
        r.rec._event(r.tid, State.VERIFIED, "test")


def test_the_audit_trail_is_append_only_and_complete(rig, session):
    r = rig()
    r.fake.empty_symbols = {"ELV"}
    r.rec.advance(r.tid)
    r.clock.forward(hours=1)
    r.fake.empty_symbols = set()
    r.rec.advance(r.tid)
    session.commit()
    history = r.rec.history(r.tid)
    assert [e.seq for e in history] == [1, 2, 3, 4]
    for prev, e in zip(history, history[1:]):
        assert e.from_state == prev.to_state and e.at >= prev.at and e.trigger
    retry, verified = history[2], history[3]
    assert (retry.attempt, retry.next_attempt_not_before) == (1, datetime(2026, 12, 3, 16, 0))
    assert retry.cycle_started_at == datetime(2026, 12, 3, 15, 0) == verified.cycle_started_at
    for e in (retry, verified):
        results = json.loads(e.checks)
        assert [c["name"] for c in results] == list(ar.CHECK_NAMES)
        assert all(c["outcome"] in (PASS, FAIL, RETRY) and c["reason"] and "evidence" in c for c in results)
    assert json.loads(verified.detail)["new_inserted"] == 30

    verified.to_state = "pending"
    with pytest.raises(ImmutableRecordError):
        session.flush()
    session.rollback()
    for row in (r.rec.history(r.tid)[0], session.get(AliasTransition, r.tid)):
        session.delete(row)
        with pytest.raises(ImmutableRecordError):
            session.flush()
        session.rollback()
    assert r.rec.state(r.tid) is State.VERIFIED


def test_advance_due_runs_every_due_transition_once_and_can_commit(session):
    companies, ids = [], []
    for old, new, eff in PAIRS:
        ids.append(security_with_rename(session, old, new, eff))
        companies.append(renamed(old, new, eff))
    r = Rig(session, companies)
    dets = r.rec.detect_from_registry()
    assert len(dets) == 3 and all(d.registered for d in dets)
    assert len(r.rec.advance_due(limit=1)) == 1
    outs = r.rec.advance_due(commit=True)
    assert [o.state for o in outs] == [State.VERIFIED, State.VERIFIED]
    session.rollback()                                         # committed work survives
    assert session.query(RawPriceBar).count() == 180 and r.rec.due() == []


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------

def test_create_script_is_idempotent_and_the_models_are_not_registered_with_the_app():
    from sqlalchemy import create_engine, inspect as sa_inspect

    from app.db.database import Base
    from app.models.security_master import Security as SecurityModel
    from scripts import create_security_lifecycle_tables as script

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[SecurityModel.__table__])
    script.migrate(engine)
    script.migrate(engine)
    names = set(sa_inspect(engine).get_table_names())
    assert {"security_alias_transitions", "security_alias_transition_events",
            "security_alias_quarantined_bars"} <= names
    script.rollback(engine)
    assert "security_alias_transitions" not in set(sa_inspect(engine).get_table_names())
    engine.dispose()

    backend = Path(__file__).resolve().parents[2]
    assert "security_lifecycle" not in (backend / "app/models/__init__.py").read_text()
