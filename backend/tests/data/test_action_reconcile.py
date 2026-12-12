"""Corporate-action reconciliation: reported actions against the actions the prices imply.

Only what both agree on is verified and written; everything else is an explicit,
persisted exclusion with evidence. The adjusted series is evidence and never a stored price."""
from __future__ import annotations

import ast
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

import pit_service_fixture as fx
from alpaca_fake import FakeAlpaca, make_http, now_fn
from app.models.pit_data import ActionVerification, DataQualityEvent
from app.models.security_master import CorporateAction, RawPriceBar
from data.providers.ohlcv import alpaca_adjusted_evidence as evidence_module
from data.providers.ohlcv.alpaca import AlpacaRawProvider, NonRawRequestError
from data.providers.ohlcv.alpaca_adjusted_evidence import AdjustedCloseEvidence, AlpacaAdjustedEvidence
from data.security_master.action_reconcile import (ActionReconciler, UnresolvedKind, compare_actions,
                                                   majority_places, price_rounding_unit, rounding_unit,
                                                   step_tolerance)
from data.security_master.corporate_actions import ActionType, CorporateActionRecord, CorporateActionStore
from data.security_master.pit_policy import DEFAULT_POLICY, PitPolicy
from data.security_master.quality import CoverageKind, CoverageStatus, QualityEventType, QualityStore
from data.security_master.raw_prices import AdjustedPriceError, RawPriceStore
from data.security_master.trading_calendar import TradingCalendar

BACKEND = Path(__file__).resolve().parents[2]
CAL = TradingCalendar()
D0, D1 = date(2024, 5, 6), date(2024, 5, 24)
EX = date(2024, 5, 15)
PREV = date(2024, 5, 14)
SID, SRC = "QS000000001", "vendor:raw"


# ---------------------------------------------------------------------------
# A small exact price world for the pure comparison
# ---------------------------------------------------------------------------

def series(*, split: float = 1.0, cash: float = 0.0, ex: date = EX, price: float = 80.0, decimals: int = 4):
    """Raw closes flat at ``price`` (divided by ``split`` from ``ex``), and the adjusted
    closes a vendor would publish for a split and/or a cash dividend on ``ex``."""
    days = CAL.sessions(D0, D1)
    # Finer than cents, every value shows the precision (a last digit 1..9), as a vendor that
    # publishes to that precision does: a lone fine value no longer sets the unit of the series.
    tick = (lambda d: (1 + d.toordinal() % 9) * 10 ** -decimals) if decimals > 2 else (lambda d: 0.0)
    raw = {d: round((price / split if d >= ex else price) + tick(d), decimals) for d in days}
    factor = (1.0 / split) * (1.0 - cash * split / price)           # proportional method, pre-ex days
    adj = {d: round(raw[d] * (factor if d < ex else 1.0), decimals) for d in days}
    return raw, adj


def evidence(adj, *, complete=True, detail="ok") -> AdjustedCloseEvidence:
    return AdjustedCloseEvidence("TEST", "sip", D0, D1, D1.isoformat(), complete, 200 if complete else 500, detail,
                                 dict(adj))


def dividend(cash=0.40, ex=EX, key="div-1", source="vendor-a", known=None) -> CorporateActionRecord:
    return CorporateActionRecord(key, ActionType.CASH_DIVIDEND, ex, known or ex, source, cash_amount=cash)


def split(ratio=2.0, ex=EX, key="split-1", source="vendor-a") -> CorporateActionRecord:
    return CorporateActionRecord(key, ActionType.SPLIT, ex, ex, source, ratio=ratio)


def compare(raw, adj, reported, **kw):
    return compare_actions(SID, SRC, D0, D1, raw, evidence(adj, **kw), reported)


def kinds(result):
    return [u.kind for u in result.unresolved]


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------

def test_a_reported_dividend_that_the_prices_reproduce_is_verified():
    raw, adj = series(cash=0.40)
    result = compare(raw, adj, [dividend(0.40)])
    (fact,) = result.verified
    assert result.unresolved == [] and result.evaluated == (D0, D1)
    assert (fact.record.action_key, fact.interval_start, fact.step_date, fact.method) == (
        "div-1", PREV, EX, "proportional")
    assert fact.observed_factor == pytest.approx(1 - 0.40 / 80.0, abs=1e-5)
    assert fact.evidence["raw_close"] == pytest.approx([80.0, 80.0], abs=1e-3) and fact.evidence["tolerance"] < 1e-5
    assert result.intervals_examined == len(CAL.sessions(D0, D1)) - 1


def test_a_reported_split_is_verified_exactly_and_a_wrong_ratio_is_a_mismatch():
    raw, adj = series(split=2.0)
    ok = compare(raw, adj, [split(2.0)])
    assert [f.method for f in ok.verified] == ["exact"] and ok.unresolved == []
    assert ok.verified[0].observed_factor == pytest.approx(0.5, abs=1e-5)
    wrong = compare(raw, adj, [split(3.0)])
    (item,) = wrong.unresolved
    assert wrong.verified == [] and item.kind is UnresolvedKind.AMOUNT_MISMATCH
    assert item.evidence["implied"]["label"] == "split_like" and item.evidence["implied"]["nearest_ratio"] == "2:1"
    assert (item.start, item.end) == (PREV + timedelta(days=1), EX)


def test_a_split_and_a_dividend_on_the_same_day_are_verified_together_or_not_at_all():
    raw, adj = series(split=2.0, cash=0.25)
    both = compare(raw, adj, [split(2.0), dividend(0.25)])
    assert sorted(f.record.action_key for f in both.verified) == ["div-1", "split-1"] and both.unresolved == []
    only_split = compare(raw, adj, [split(2.0)])
    assert only_split.verified == [] and kinds(only_split) == [UnresolvedKind.AMOUNT_MISMATCH]
    # The evidence says how much cash is unexplained once the reported ratio is taken out.
    assert only_split.unresolved[0].evidence["implied"]["implied_cash_given_reported_ratio"] == pytest.approx(
        0.50, abs=0.01)                                             # 0.25 per new share = 0.50 per old share


def test_a_step_nobody_reported_is_unresolved_and_labelled_not_invented():
    """The measured MSFT case: the factor steps on an ex-date the actions endpoint did not return."""
    raw, adj = series(cash=0.40)
    result = compare(raw, adj, [])
    (item,) = result.unresolved
    assert result.verified == [] and item.kind is UnresolvedKind.IMPLIED_NOT_REPORTED and item.actions == ()
    assert item.evidence["implied"]["label"] == "dividend_like"
    assert item.evidence["implied"]["implied_cash_per_share"] == pytest.approx(0.40, abs=0.005)
    assert (item.start, item.end) == (date(2024, 5, 15), EX)


def test_a_reported_action_the_prices_do_not_show_is_unresolved():
    raw, adj = series()                                             # nothing happened
    result = compare(raw, adj, [dividend(0.40)])
    assert result.verified == [] and kinds(result) == [UnresolvedKind.REPORTED_NOT_IMPLIED]
    assert result.unresolved[0].actions[0].action_key == "div-1"


def test_an_amount_that_does_not_match_is_unresolved_and_a_two_percent_difference_is_the_limit():
    raw, adj = series(cash=0.40)
    assert kinds(compare(raw, adj, [dividend(0.50)])) == [UnresolvedKind.AMOUNT_MISMATCH]
    assert kinds(compare(raw, adj, [dividend(0.42)])) == [UnresolvedKind.AMOUNT_MISMATCH]     # 5 % off
    assert [f.record.cash_amount for f in compare(raw, adj, [dividend(0.404)]).verified] == [0.404]   # 1 % off


def test_the_right_action_on_the_wrong_date_is_a_date_mismatch_over_both_dates():
    raw, adj = series(cash=0.40)
    reported_on = date(2024, 5, 17)
    result = compare(raw, adj, [dividend(0.40, ex=reported_on)])
    (item,) = result.unresolved
    assert result.verified == [] and item.kind is UnresolvedKind.DATE_MISMATCH
    assert (item.start, item.end) == (date(2024, 5, 15), reported_on)
    assert item.evidence["step"]["interval"] == ["2024-05-14", "2024-05-15"]
    # Further away than three bars it is two separate problems.
    far = compare(raw, adj, [dividend(0.40, ex=date(2024, 5, 23))])
    assert kinds(far) == [UnresolvedKind.IMPLIED_NOT_REPORTED, UnresolvedKind.REPORTED_NOT_IMPLIED]


def test_a_dividend_too_small_to_confirm_and_contradicted_by_nothing_is_unconfirmable_not_blocking():
    raw, adj = series(cash=0.0004, price=2.0, decimals=2)           # 0.02 % of a 2.00 stock, prices in cents
    result = compare(raw, adj, [dividend(0.0004)])
    assert result.verified == [] and result.unresolved == []        # never verified, and not an exclusion
    (fact,) = result.unconfirmed
    assert result.rounding_units == {"adjusted": 0.01, "raw": 0.01}
    assert (fact.record.action_key, fact.interval_start, fact.step_date) == ("div-1", PREV, EX)
    assert fact.tolerance == pytest.approx(0.01 * 4 / 2.0)
    assert fact.return_error_bound == pytest.approx(2.0 * fact.tolerance)       # the confirmable threshold
    assert fact.reported_effect == pytest.approx(0.0004 / 2.0) and fact.reported_effect <= fact.return_error_bound
    assert fact.policy_version == DEFAULT_POLICY.version == result.policy_version
    assert result.summary()["reported_unconfirmable"] == 1
    assert result.summary()["unconfirmed_error_bound"] == pytest.approx(fact.return_error_bound)


def test_a_few_finer_prices_do_not_make_rounding_noise_of_a_cents_series_look_like_steps():
    # Found on real Alpaca data (rehearsal, 2026-12): adjusted closes are cents, raw closes
    # are cents with a few sub-penny prints. A unit taken from the finest value of the series
    # was ten times too fine and opened hundreds of false blocking intervals per security.
    days = CAL.sessions(D0, D1)
    raw = {d: round(80.0 + 0.37 * i, 2) for i, d in enumerate(days)}
    raw[days[3]] = round(raw[days[3]] + 0.005, 3)                   # one sub-penny print
    factor = 0.987654                                               # a dividend before D0, nothing in range
    adj = {d: round(c * factor, 2) for d, c in raw.items()}
    adj[days[3]] = round(raw[days[3]] * factor, 3)                 # and its adjusted value, to a tenth of a cent
    assert rounding_unit(list(raw.values())) == pytest.approx(1e-3)  # what the old rule used
    result = compare(raw, adj, [])
    assert result.unresolved == [] and result.verified == []
    assert result.rounding_units == {"adjusted": 0.01, "raw": 0.01}


def test_the_rounding_unit_is_per_price_and_never_finer_than_the_price_or_the_series_shows():
    assert majority_places([80.12, 81.5, 79.0, 80.125]) == 2
    assert majority_places([80.1234, 81.5, 79.0001, 80.0005]) == 4
    assert price_rounding_unit(80.12, 2) == pytest.approx(0.01)
    assert price_rounding_unit(80.125, 2) == pytest.approx(0.001)    # a sub-penny print shows its own precision
    assert price_rounding_unit(80.0, 4) == pytest.approx(1e-4)       # a round number in a four-decimal series
    assert price_rounding_unit(0.6128, 2) == pytest.approx(1e-4)     # below a dollar the vendor adds decimals


def test_the_confirmable_threshold_is_the_policy_value_and_sits_at_twice_the_tolerance():
    raw, adj = series()                                             # no step at all
    tol = step_tolerance(80.0, 80.0, 80.0, 80.0, 1e-4, 1e-4)
    just_under, just_over = 80.0 * 2.0 * tol * 0.99, 80.0 * 2.0 * tol * 1.01
    assert [f.record.cash_amount for f in compare(raw, adj, [dividend(just_under)]).unconfirmed] == [just_under]
    over = compare(raw, adj, [dividend(just_over)])                 # confirmable, and the prices show nothing
    assert over.unconfirmed == [] and kinds(over) == [UnresolvedKind.REPORTED_NOT_IMPLIED]
    # A stricter policy moves the line, and its version travels with the result.
    strict = PitPolicy(version="test-policy", confirmable_tolerance_multiple=1.0)
    moved = compare_actions(SID, SRC, D0, D1, raw, evidence(adj), [dividend(just_under)], policy=strict)
    assert moved.unconfirmed == [] and kinds(moved) == [UnresolvedKind.REPORTED_NOT_IMPLIED]
    assert moved.policy_version == "test-policy"
    with pytest.raises(ValueError):
        PitPolicy(confirmable_tolerance_multiple=0.5)
    assert (DEFAULT_POLICY.confirmable_tolerance_multiple, DEFAULT_POLICY.cash_relative_tolerance,
            DEFAULT_POLICY.max_unconfirmed_error_bound_per_period) == (2.0, 0.02, 0.002)


def test_a_small_dividend_stays_blocking_when_the_prices_contradict_it():
    # The prices step by a 0.40 dividend; the vendor reports 0.0004. Small, but contradicted.
    raw, adj = series(cash=0.40)
    result = compare(raw, adj, [dividend(0.0004)])
    assert result.unconfirmed == [] and result.verified == [] and kinds(result) == [UnresolvedKind.AMOUNT_MISMATCH]
    assert result.unresolved[0].evidence["implied"]["implied_cash_per_share"] == pytest.approx(0.40, abs=0.005)
    # Two sources that report different small amounts: nothing can decide between them.
    flat, flat_adj = series()
    a, b = dividend(0.0004, key="a", source="vendor-a"), dividend(0.0002, key="b", source="vendor-b")
    conflict = compare(flat, flat_adj, [a, b])
    assert conflict.unconfirmed == [] and kinds(conflict) == [UnresolvedKind.SOURCE_CONFLICT]
    # Two that agree: one fact, the other named.
    agree = compare(flat, flat_adj, [a, replace(b, cash_amount=0.0004)])
    assert [(f.record.action_key, f.corroborated_by) for f in agree.unconfirmed] == [("a", ("vendor-b",))]
    # A small dividend next to another source's large one is judged as a whole: reported, not implied.
    mixed = compare(flat, flat_adj, [a, replace(b, cash_amount=0.40)])
    assert mixed.unconfirmed == [] and kinds(mixed) == [UnresolvedKind.REPORTED_NOT_IMPLIED]
    # A split is never "small": a reported split with no step is unresolved.
    assert kinds(compare(flat, flat_adj, [split(1.00001)])) == [UnresolvedKind.REPORTED_NOT_IMPLIED]


def test_the_nvda_shaped_case_writes_the_small_dividend_as_unconfirmable_with_its_bound(pit_session):
    """Split verified; a dividend far below the rounding of the prices is in the ledger,
    marked reported-unconfirmable, with an informational event and no blocking exclusion."""
    world = fx.build_world(pit_session, fake=fx.small_dividend_world())
    sid, result = world.security_id, world.result
    assert [f.record.action_type for f in result.verified] == [ActionType.SPLIT] and result.unresolved == []
    (fact,) = result.unconfirmed
    assert (fact.record.cash_amount, fact.step_date) == (fx.SMALL_DIVIDEND, fx.DIVIDEND_EX)
    # The fixture's raw closes are cents before the split: the bound is set by cent rounding.
    assert 0 < fact.reported_effect < fact.tolerance < fact.return_error_bound < 1e-3

    rows = {r.action_key: r for r in pit_session.query(CorporateAction).all()}
    assert set(rows) == {"alpaca:fixture-split", "alpaca:fixture-dividend"}
    statuses = {a.action_key: a for a in pit_session.query(ActionVerification).all()}
    assert {k: a.status for k, a in statuses.items()} == {
        "alpaca:fixture-split": "verified", "alpaca:fixture-dividend": "reported_unconfirmable"}
    evidence_json = json.loads(statuses["alpaca:fixture-dividend"].evidence)
    assert evidence_json["return_error_bound"] == pytest.approx(fact.return_error_bound)
    assert evidence_json["policy_version"] == DEFAULT_POLICY.version
    assert (world.persisted.attestations, world.persisted.unconfirmed, world.persisted.events_opened) == (1, 1, [])

    q = QualityStore(pit_session)
    (event,) = q.events(sid)
    assert (event.event_type, event.blocking, event.start, event.end) == (
        QualityEventType.UNCONFIRMED_SMALL_ACTION, False, fx.DIVIDEND_EX, fx.DIVIDEND_EX)
    assert event.evidence["return_error_bound"] == pytest.approx(fact.return_error_bound)
    answer = q.query(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, as_of=fx.KNOWN_ON,
                     kinds=(CoverageKind.RAW_BARS, CoverageKind.ACTION_RECONCILIATION))
    assert answer.covered and [e.id for e in answer.informational_events] == [event.id]

    # Idempotent, and a later run that can no longer stand behind it revokes the status.
    rec = ActionReconciler(pit_session)
    again = rec.persist(rec.reconcile(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, reported=world.reported,
                                      adjusted=world.adjusted), known_on=fx.KNOWN_ON)
    assert (again.unconfirmed, again.attestations, again.informational_events_opened) == (0, 0, [])
    holed = replace(world.adjusted, closes={d: c for d, c in world.adjusted.closes.items() if d != fx.DIVIDEND_EX})
    later = rec.persist(rec.reconcile(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, reported=world.reported,
                                      adjusted=holed), known_on=date(2024, 7, 20))
    assert later.revoked == 1 and len(later.events_opened) == 1 and later.events_closed == [event.id]


def test_an_earlier_blocking_event_for_a_small_dividend_is_closed_by_a_run_under_the_new_rule(pit_session):
    world = fx.build_world(pit_session, fake=fx.small_dividend_world(), reconcile=False)
    sid = world.security_id
    q = QualityStore(pit_session)
    opened_on = date(2024, 6, 20)
    old, _ = q.open_event(sid, fx.SOURCE, QualityEventType.UNRESOLVED_ACTION_INTERVAL, fx.DIVIDEND_EX,
                          fx.DIVIDEND_EX, known_at=opened_on, reason="below_resolution: recorded under the first rule",
                          evidence={"items": [{"kind": "below_resolution"}]})
    rec = ActionReconciler(pit_session)
    persisted = rec.persist(rec.reconcile(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, reported=world.reported,
                                          adjusted=world.adjusted), known_on=fx.KNOWN_ON)
    assert persisted.events_closed == [old.id] and persisted.events_opened == []
    both = (CoverageKind.RAW_BARS, CoverageKind.ACTION_RECONCILIATION)
    assert q.query(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, as_of=fx.KNOWN_ON, kinds=both).covered
    # History is not rewritten: the event row is unchanged and reads as open before the run.
    (row,) = [e for e in q.events(sid) if e.id == old.id]
    assert (row.known_at, row.reason, row.resolved_on) == (
        opened_on, "below_resolution: recorded under the first rule", fx.KNOWN_ON)
    before = q.events(sid, as_of=date(2024, 6, 30), open_only=True)
    assert [e.id for e in before] == [old.id] and before[0].blocking
    assert pit_session.query(DataQualityEvent).filter_by(id=old.id).one().reason.startswith("below_resolution")
    assert UnresolvedKind.BELOW_RESOLUTION.value == "below_resolution"       # the old name still reads


def test_two_sources_that_agree_give_one_fact_and_two_that_disagree_give_none():
    raw, adj = series(cash=0.40)
    a, b = dividend(0.40, key="a-div", source="vendor-a"), dividend(0.40, key="b-div", source="vendor-b")
    agree = compare(raw, adj, [a, b])
    (fact,) = agree.verified                                        # one dividend, not two
    assert (fact.record.action_key, fact.corroborated_by) == ("a-div", ("vendor-b",)) and agree.unresolved == []
    conflict = compare(raw, adj, [a, replace(b, cash_amount=0.55)])
    assert conflict.verified == [] and kinds(conflict) == [UnresolvedKind.SOURCE_CONFLICT]
    assert "vendor-a reproduce(s) the step and vendor-b do(es) not" in conflict.unresolved[0].reason
    # A second source can supply what the first one missed: the price is the other witness.
    assert [f.record.source for f in compare(raw, adj, [b]).verified] == ["vendor-b"]


def test_missing_or_unusable_evidence_verifies_nothing():
    raw, adj = series(cash=0.40)
    failed = compare(raw, {}, [dividend(0.40)], complete=False, detail="HTTP 500")
    assert failed.verified == [] and failed.evaluated is None
    (item,) = failed.unresolved
    assert (item.kind, item.start, item.end) == (UnresolvedKind.EVIDENCE_UNAVAILABLE, D0, D1)
    assert item.evidence["adjusted_detail"] == "HTTP 500"

    # One adjusted bar missing right at the ex-date: that interval cannot be judged.
    holed = {d: c for d, c in adj.items() if d != EX}
    partial = compare(raw, holed, [dividend(0.40)])
    assert partial.verified == [] and kinds(partial) == [UnresolvedKind.EVIDENCE_INCOMPLETE]
    assert (partial.unresolved[0].start, partial.unresolved[0].end) == (date(2024, 5, 15), date(2024, 5, 16))
    assert partial.unresolved[0].evidence["only_raw"] == ["2024-05-15"]


def test_a_spin_off_and_actions_without_a_price_implication():
    raw, adj = series(cash=0.40)
    spin = CorporateActionRecord("spin-1", ActionType.SPIN_OFF, EX, EX, "vendor-a")
    assert kinds(compare(raw, adj, [spin])) == [UnresolvedKind.SPIN_OFF_VALUE_UNKNOWN]
    rename = CorporateActionRecord("ren-1", ActionType.SYMBOL_CHANGE, date(2024, 5, 20), date(2024, 5, 20), "vendor-a",
                                   new_symbol="NEW")
    outside = dividend(0.40, ex=D0, key="div-out")
    result = compare(raw, adj, [dividend(0.40), rename, outside])
    assert [f.record.action_key for f in result.verified] == ["div-1"]
    assert [(a.action_key, why.split(" ")[0]) for a, why in result.not_checked] == [
        ("ren-1", "symbol_change"), ("div-out", "effective")]


def test_the_tolerance_is_the_rounding_of_the_four_prices():
    assert rounding_unit([12.5, 80.1234, 3.0]) == pytest.approx(1e-4)
    assert rounding_unit([12.5, 80.12]) == pytest.approx(1e-2)
    assert rounding_unit([10.0, 11.0]) == pytest.approx(1e-2)      # round numbers never widen it past a cent
    assert rounding_unit([1.23456789]) == pytest.approx(1e-6)
    assert step_tolerance(80.0, 80.0, 80.0, 80.0, 1e-4, 1e-4) == pytest.approx(5e-6)
    # Rounding alone never looks like a step: a series with no action, at two and four decimals.
    for decimals in (2, 4):
        raw = {d: round(17.0 + 0.137 * i, decimals) for i, d in enumerate(CAL.sessions(D0, D1))}
        adj = {d: round(c * 0.987654, decimals) for d, c in raw.items()}
        assert compare(raw, adj, []).unresolved == []


# ---------------------------------------------------------------------------
# Through the stores, with the fake vendor
# ---------------------------------------------------------------------------

def test_only_verified_facts_reach_the_action_store_and_the_gap_becomes_an_exclusion(pit_session):
    """The vendor reports the split and not the dividend its own adjusted prices contain."""
    world = fx.build_world(pit_session, fake=fx.fake_world(report_dividend=False))
    sid, result = world.security_id, world.result
    assert [(f.record.action_type, f.record.ratio, f.step_date) for f in result.verified] == [
        (ActionType.SPLIT, 2.0, fx.SPLIT_EX)]
    (item,) = result.unresolved
    assert (item.kind, item.start, item.end) == (UnresolvedKind.IMPLIED_NOT_REPORTED, fx.DIVIDEND_EX, fx.DIVIDEND_EX)
    assert item.evidence["implied"]["implied_cash_per_share"] == pytest.approx(fx.DIVIDEND_CASH, abs=0.005)

    # Action store: the split and nothing else. No dividend was invented.
    rows = pit_session.query(CorporateAction).all()
    assert [(r.action_type, r.ratio, r.cash_amount) for r in rows] == [("split", 2.0, None)]
    (att,) = pit_session.query(ActionVerification).all()
    assert (att.action_key, att.action_version, att.status, att.verified_on, att.method) == (
        "alpaca:fixture-split", 1, "verified", fx.KNOWN_ON, "price-implied-factor")
    assert (world.persisted.actions_recorded, world.persisted.attestations) == (1, 1)

    # The unresolved interval is a persisted, blocking exclusion with the evidence.
    q = QualityStore(pit_session)
    (event,) = q.events(sid, event_type=QualityEventType.UNRESOLVED_ACTION_INTERVAL)
    assert (event.blocking, event.start, event.end, event.known_at, event.is_open) == (
        True, fx.DIVIDEND_EX, fx.DIVIDEND_EX, fx.KNOWN_ON, True)
    assert event.evidence["items"][0]["kind"] == "implied_not_reported"
    assert event.evidence["items"][0]["evidence"]["observed_factor"] == pytest.approx(0.99, abs=1e-3)
    both = (CoverageKind.RAW_BARS, CoverageKind.ACTION_RECONCILIATION)
    assert q.query(sid, fx.SOURCE, date(2024, 5, 1), date(2024, 5, 31), as_of=fx.KNOWN_ON,
                   kinds=both).status is CoverageStatus.NOT_COVERED
    assert q.query(sid, fx.SOURCE, date(2024, 4, 1), date(2024, 4, 30), as_of=fx.KNOWN_ON, kinds=both).covered

    # Running it again changes nothing.
    rec = ActionReconciler(pit_session)
    again = rec.persist(rec.reconcile(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, reported=world.reported,
                                      adjusted=world.adjusted), known_on=fx.KNOWN_ON)
    assert (again.actions_recorded, again.actions_unchanged, again.attestations, again.events_opened,
            again.coverage_recorded) == (0, 1, 0, [], False)


def test_a_later_run_with_the_missing_dividend_verifies_it_and_closes_the_exclusion(pit_session):
    world = fx.build_world(pit_session, fake=fx.fake_world(report_dividend=False))
    sid = world.security_id
    q = QualityStore(pit_session)
    (event,) = q.events(sid, open_only=True, event_type=QualityEventType.UNRESOLVED_ACTION_INTERVAL)

    # Another source now reports the dividend.
    late = CorporateActionRecord("second-source:div", ActionType.CASH_DIVIDEND, fx.DIVIDEND_EX, fx.DIVIDEND_KNOWN,
                                 "second-source", cash_amount=fx.DIVIDEND_CASH)
    rec = ActionReconciler(pit_session)
    rerun_on = date(2024, 7, 15)
    result = rec.reconcile(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, reported=world.reported + [late],
                           adjusted=world.adjusted)
    assert result.unresolved == [] and sorted(f.record.action_type.value for f in result.verified) == [
        "cash_dividend", "split"]
    persisted = rec.persist(result, known_on=rerun_on)
    assert persisted.events_closed == [event.id] and persisted.actions_recorded == 1

    both = (CoverageKind.RAW_BARS, CoverageKind.ACTION_RECONCILIATION)
    assert q.query(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, as_of=rerun_on, kinds=both).covered
    # As of the day before the re-run the exclusion still stands.
    assert q.query(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, as_of=rerun_on - timedelta(days=1),
                   kinds=both).status is CoverageStatus.NOT_COVERED
    known = CorporateActionStore(pit_session).known_as_of(sid, rerun_on)
    assert [(a.action_type, a.known_at) for a in known] == [
        (ActionType.SPLIT, fx.SPLIT_EX), (ActionType.CASH_DIVIDEND, fx.DIVIDEND_KNOWN)]


def test_a_misreported_amount_is_not_written_and_a_verified_fact_can_lose_its_attestation(pit_session):
    world = fx.build_world(pit_session, fake=fx.fake_world(dividend_rate=0.75))        # vendor says 0.75, prices say 0.50
    sid = world.security_id
    assert [u.kind for u in world.result.unresolved] == [UnresolvedKind.AMOUNT_MISMATCH]
    assert [r.action_type for r in pit_session.query(CorporateAction).all()] == ["split"]

    # The split was verified. A later run in which the evidence for it is gone revokes that.
    holed = replace(world.adjusted, closes={d: c for d, c in world.adjusted.closes.items() if d != fx.SPLIT_EX})
    rec = ActionReconciler(pit_session)
    result = rec.reconcile(sid, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, reported=world.reported, adjusted=holed)
    persisted = rec.persist(result, known_on=date(2024, 7, 20))
    assert persisted.revoked == 1
    assert [(a.status, a.verified_on) for a in pit_session.query(ActionVerification).order_by(
        ActionVerification.id).all()] == [("verified", fx.KNOWN_ON), ("revoked", date(2024, 7, 20))]


def test_no_evidence_no_verification_and_the_whole_range_is_excluded(pit_session):
    world = fx.build_world(pit_session, reconcile=False)
    failed = replace(world.adjusted, complete=False, closes={}, detail="HTTP 500: unavailable")
    rec = ActionReconciler(pit_session)
    result = rec.reconcile(world.security_id, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY, reported=world.reported,
                           adjusted=failed)
    persisted = rec.persist(result, known_on=fx.KNOWN_ON)
    assert pit_session.query(CorporateAction).count() == 0 and pit_session.query(ActionVerification).count() == 0
    assert persisted.coverage_recorded is False
    (event,) = QualityStore(pit_session).events(world.security_id, open_only=True)
    assert (event.event_type, event.start, event.end) == (
        QualityEventType.UNRESOLVED_ACTION_INTERVAL, fx.FIRST_DAY, fx.LAST_DAY)


# ---------------------------------------------------------------------------
# adjustment=all is evidence only
# ---------------------------------------------------------------------------

def test_the_evidence_path_is_the_only_adjusted_request_and_nothing_adjusted_is_stored(pit_session):
    world = fx.build_world(pit_session)
    bar_calls = [c["params"] for c in world.fake.calls if c["path"] == "/v2/stocks/bars"]
    assert [p["adjustment"] for p in bar_calls] == ["raw", "all"]
    assert bar_calls[0]["asof"] == bar_calls[1]["asof"] == fx.LAST_DAY.isoformat()      # the same company's series

    # Every stored bar is the raw series: the close of the split day is the raw close, not the adjusted one.
    rows = pit_session.query(RawPriceBar).all()
    assert {r.source for r in rows} == {"alpaca:sip:raw"} and len(rows) == len(CAL.sessions(fx.FIRST_DAY, fx.LAST_DAY))
    stored = {b.bar_date: b.close for b in RawPriceStore(pit_session).get_bars(world.security_id, fx.SOURCE)}
    before_split = date(2024, 4, 12)
    assert stored[before_split] == pytest.approx(101.01)
    assert world.adjusted.closes[before_split] == pytest.approx(101.01 / 2 * 0.99, rel=1e-3)
    assert world.adjusted.price_basis == "adjusted:all" and world.adjusted.adjustment == "all"


def test_adjusted_evidence_cannot_be_stored_as_a_price(pit_session):
    world = fx.build_world(pit_session, reconcile=False)
    ev = world.adjusted
    assert not hasattr(ev, "bars") and not hasattr(ev, "result") and set(map(type, ev.closes.values())) == {float}
    pit_session.commit()
    store = RawPriceStore(pit_session)
    before = pit_session.query(RawPriceBar).count()
    with pytest.raises(AdjustedPriceError):
        store.append_bars(world.security_id, "alpaca:sip:all", [], price_basis=ev.price_basis)
    with pytest.raises((AttributeError, TypeError)):
        store.append_bars(world.security_id, fx.SOURCE, list(ev.closes.items()), price_basis="raw")
    pit_session.rollback()
    assert pit_session.query(RawPriceBar).count() == before


def test_the_raw_provider_still_cannot_send_anything_but_raw():
    provider = AlpacaRawProvider(make_http(FakeAlpaca()), feed="sip", now=now_fn)
    with pytest.raises(NonRawRequestError):
        provider._request_pages({"adjustment": "all", "feed": "sip"})
    with pytest.raises(NonRawRequestError):
        provider.adjustment = "all"
    assert "adjustment" not in AlpacaRawProvider.fetch_raw.__code__.co_varnames
    assert evidence_module.EVIDENCE_ADJUSTMENT == "all" and not issubclass(AlpacaAdjustedEvidence, AlpacaRawProvider)


def test_the_evidence_fetch_reports_failures_instead_of_partial_series():
    from alpaca_fake import FakeResponse

    fake = fx.fake_world()
    path = AlpacaAdjustedEvidence(make_http(fake, max_retries=0), feed="sip")
    fake.queue.append(FakeResponse(403, {"message": "subscription does not permit"}))
    denied = path.fetch_adjusted_closes_for_reconciliation(fx.SYMBOL, fx.FIRST_DAY, fx.LAST_DAY)
    assert (denied.complete, denied.usable, denied.http_status, denied.closes) == (False, False, 403, {})
    assert not path.fetch_adjusted_closes_for_reconciliation("bad symbol", fx.FIRST_DAY, fx.LAST_DAY).usable
    assert len(fake.calls) == 1                                       # the malformed symbol was never requested
    fake.empty_symbols.add(fx.SYMBOL)
    empty = path.fetch_adjusted_closes_for_reconciliation(fx.SYMBOL, fx.FIRST_DAY, fx.LAST_DAY)
    assert (empty.complete, empty.usable) == (True, False)
    # Paged responses are joined; a page cap leaves the evidence unusable.
    paged_fake = fx.fake_world()
    paged_fake.page_size = 50
    full = AlpacaAdjustedEvidence(make_http(paged_fake), feed="sip").fetch_adjusted_closes_for_reconciliation(
        fx.SYMBOL, fx.FIRST_DAY, fx.LAST_DAY)
    assert full.usable and len(full.closes) == len(CAL.sessions(fx.FIRST_DAY, fx.LAST_DAY))
    capped = AlpacaAdjustedEvidence(make_http(paged_fake), feed="sip", max_pages=1)
    assert not capped.fetch_adjusted_closes_for_reconciliation(fx.SYMBOL, fx.FIRST_DAY, fx.LAST_DAY).usable


def _imports(path: Path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module


def test_only_the_reconciler_and_its_script_import_the_adjusted_evidence_path():
    name = "data.providers.ohlcv.alpaca_adjusted_evidence"
    importers = sorted(
        str(p.relative_to(BACKEND)) for root in ("app", "data", "ml", "scripts") for p in (BACKEND / root).rglob("*.py")
        if name in set(_imports(p)))
    assert importers == ["data/security_master/action_reconcile.py", "scripts/alpaca_action_reconciliation.py"]
    # The raw side does not know the evidence path exists.
    for rel in ("data/providers/ohlcv/alpaca.py", "data/ingestion/alpaca_raw.py", "data/security_master/raw_prices.py",
                "data/security_master/alias_reconcile.py"):
        text = (BACKEND / rel).read_text(encoding="utf-8")
        assert "alpaca_adjusted_evidence" not in text and "action_reconcile" not in text, rel
