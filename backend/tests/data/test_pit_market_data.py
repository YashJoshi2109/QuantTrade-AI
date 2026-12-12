"""The point-in-time market data service: a predictive view for features, a realized
return for labels, and why the two must differ.

Worked example (``test_a_dividend_announced_after_the_signal_...``): DIVI pays a
0.50 dividend with ex-date 2024-05-15 that became known on 2024-05-20. A signal
is formed on 2024-05-10 and held to 2024-05-24. At the signal date the dividend
is invisible to the predictive view; the realized return of the holding period
includes it."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

import pit_service_fixture as fx
from data.security_master.corporate_actions import ActionType, CorporateActionRecord, CorporateActionStore
from data.security_master.market_data import (ADJUSTED_COLUMNS, DerivedFrameCache, LookaheadError,
                                              PointInTimeMarketData, PredictiveView, RealizedReturn,
                                              RealizedReturnRefused, require_predictive, require_realized)
from data.security_master.quality import CoverageKind, CoverageStatus, QualityEventType, QualityStore
from data.security_master.raw_prices import RawBar, RawPriceStore
from data.security_master.snapshot import SnapshotStore, UniverseDefinition
from data.security_master.status import HistoryStatus, StatusEvidence, StatusStore, TerminalReturnBasis
from data.security_master.trading_calendar import TradingCalendar

CAL = TradingCalendar()
KNOWLEDGE = date(2024, 7, 2)
SIGNAL, HOLD_END = date(2024, 5, 10), date(2024, 5, 24)
EX, KNOWN = fx.DIVIDEND_EX, fx.DIVIDEND_KNOWN


def service(session, world, *, knowledge: date = KNOWLEDGE, cache=None) -> PointInTimeMarketData:
    manifest = SnapshotStore(session).create(
        knowledge_date=knowledge, price_source=fx.SOURCE,
        universe=UniverseDefinition("fixture", (world.security_id,), "the fixture security"))
    return PointInTimeMarketData(session, manifest, cache=cache)


def closes(session, world) -> dict:
    return {b.bar_date: b.close for b in RawPriceStore(session).get_bars(world.security_id, fx.SOURCE)}


# ---------------------------------------------------------------------------
# The worked example
# ---------------------------------------------------------------------------

def test_a_dividend_announced_after_the_signal_is_invisible_to_features_and_included_in_the_label(pit_session):
    world = fx.build_world(pit_session)
    sid, c = world.security_id, closes(pit_session, world)
    md = service(pit_session, world)

    # Predictive view at the signal date: the split (known since its ex-date) and no dividend.
    at_signal = md.predictive(sid, SIGNAL)
    assert [a.action_type for a in at_signal.actions] == [ActionType.SPLIT]
    assert max(b.bar_date for b in at_signal.bars) == SIGNAL
    # Still invisible after the ex-date, until the day it became known.
    after_ex = md.predictive(sid, date(2024, 5, 17))
    assert [a.action_type for a in after_ex.actions] == [ActionType.SPLIT]
    ex_row = after_ex.adjusted().set_index("date").loc[EX]
    assert ex_row["total_return"] == pytest.approx(c[EX] / c[date(2024, 5, 14)] - 1.0)        # price only
    assert [a.action_type for a in md.predictive(sid, KNOWN).actions] == [ActionType.SPLIT, ActionType.CASH_DIVIDEND]
    assert [a.action_type for a in md.predictive(sid, KNOWN - timedelta(days=1)).actions] == [ActionType.SPLIT]

    # Realized return of the holding period: the dividend was paid inside it, so it is in.
    realized = md.realized(sid, SIGNAL, HOLD_END)
    price_only = c[HOLD_END] / c[SIGNAL] - 1.0
    with_dividend = (c[HOLD_END] / c[SIGNAL]) * (c[EX] + fx.DIVIDEND_CASH) / c[EX] - 1.0
    assert realized.value == pytest.approx(with_dividend, rel=1e-12)
    assert realized.value - price_only == pytest.approx(0.0099, abs=2e-4)                    # 0.50 on about 50.6
    assert [(a.action_type, a.known_at) for a in realized.actions_applied] == [(ActionType.CASH_DIVIDEND, KNOWN)]
    assert realized.actions_applied[0].known_at > SIGNAL                                     # later knowledge, on purpose
    assert (realized.start_bar_date, realized.end_bar_date, realized.includes_terminal) == (SIGNAL, HOLD_END, False)
    assert realized.snapshot_id == md.snapshot_id == at_signal.snapshot_id

    # The same period computed from what was knowable at the signal date would have been wrong as a label.
    naive = at_signal.adjusted()
    assert EX not in set(naive["date"]) and not any(a.cash_amount for a in at_signal.actions)
    # A period that crosses the split uses it too: the realized return is not -50 %.
    across_split = md.realized(sid, date(2024, 4, 12), date(2024, 4, 16))
    assert across_split.value == pytest.approx(2.0 * c[date(2024, 4, 16)] / c[date(2024, 4, 12)] - 1.0)
    assert abs(across_split.value) < 0.01


# ---------------------------------------------------------------------------
# No look-ahead through the predictive view
# ---------------------------------------------------------------------------

def test_the_predictive_view_never_holds_anything_past_its_cutoff(pit_session):
    world = fx.build_world(pit_session)
    sid = world.security_id
    md = service(pit_session, world)
    for cutoff in CAL.sessions(fx.FIRST_DAY, fx.LAST_DAY)[::7] + [date(2024, 5, 18), date(2023, 12, 1)]:
        view = md.predictive(sid, cutoff)
        assert all(b.bar_date <= cutoff for b in view.bars)
        assert all(a.known_at <= cutoff for a in view.actions)
        frame = view.adjusted()
        assert list(frame.columns) == ADJUSTED_COLUMNS and (frame.empty or max(frame["date"]) <= cutoff)
    assert md.predictive(sid, date(2023, 12, 1)).bars == ()


def test_asking_the_predictive_view_for_a_later_date_is_an_error(pit_session):
    world = fx.build_world(pit_session)
    sid = world.security_id
    md = service(pit_session, world)
    view = md.predictive(sid, SIGNAL)
    later = SIGNAL + timedelta(days=3)
    for call in (lambda: view.raw_bars(end=later), lambda: view.raw_bars(start=later), lambda: view.bar(later)):
        with pytest.raises(LookaheadError, match="after the cutoff"):
            call()
    assert view.bar(SIGNAL).bar_date == SIGNAL and len(view.raw_bars(start=date(2024, 5, 6))) == 5
    # The view cannot be built around later data either, and it cannot be mutated.
    late_bar = RawBar(later, 1.0, 1.0, 1.0, 1.0, 1.0)
    with pytest.raises(LookaheadError, match="bar dated"):
        replace(view, bars=view.bars + (late_bar,))
    late_action = CorporateActionRecord("x", ActionType.CASH_DIVIDEND, date(2024, 5, 8), later, "s", cash_amount=1.0)
    with pytest.raises(LookaheadError, match="became known"):
        replace(view, actions=view.actions + (late_action,))
    with pytest.raises(AttributeError):
        view.cutoff = later
    # The snapshot itself is the outer bound.
    with pytest.raises(LookaheadError, match="knowledge date"):
        md.predictive(sid, KNOWLEDGE + timedelta(days=1))
    with pytest.raises(LookaheadError, match="knowledge date"):
        md.quality(sid, fx.FIRST_DAY, fx.LAST_DAY, as_of=KNOWLEDGE + timedelta(days=1))
    with pytest.raises(KeyError):
        md.predictive("QS000000099", SIGNAL)


def test_data_stored_after_the_snapshot_never_reaches_either_view(pit_session):
    world = fx.build_world(pit_session)
    sid = world.security_id
    md = service(pit_session, world)
    before_view = md.predictive(sid, HOLD_END)
    before_label = md.realized(sid, SIGNAL, HOLD_END)

    RawPriceStore(pit_session).append_bars(
        sid, fx.SOURCE, [RawBar(HOLD_END, 9.0, 9.0, 9.0, 9.0, 9.0)], price_basis="raw",
        recorded_at=datetime(2026, 12, 3, 16))
    CorporateActionStore(pit_session).record(sid, CorporateActionRecord(
        "late", ActionType.CASH_DIVIDEND, date(2024, 5, 22), date(2024, 5, 1), "late", cash_amount=5.0))
    QualityStore(pit_session).open_event(sid, fx.SOURCE, QualityEventType.FINGERPRINT_MISMATCH, fx.FIRST_DAY,
                                         fx.LAST_DAY, known_at=date(2024, 1, 3), reason="opened after the snapshot")
    assert md.predictive(sid, HOLD_END) == before_view
    assert md.realized(sid, SIGNAL, HOLD_END) == before_label
    # A snapshot taken now does see them, and refuses the label.
    with pytest.raises(RealizedReturnRefused):
        service(pit_session, world).realized(sid, SIGNAL, HOLD_END)


# ---------------------------------------------------------------------------
# Two types that cannot stand in for each other
# ---------------------------------------------------------------------------

def test_the_two_views_are_unrelated_types(pit_session):
    world = fx.build_world(pit_session)
    md = service(pit_session, world)
    view = md.predictive(world.security_id, SIGNAL)
    label = md.realized(world.security_id, SIGNAL, HOLD_END)
    assert type(view) is PredictiveView and type(label) is RealizedReturn
    assert PredictiveView.__mro__ == (PredictiveView, object) and RealizedReturn.__mro__ == (RealizedReturn, object)
    assert not isinstance(label, PredictiveView) and not isinstance(view, RealizedReturn)
    assert PredictiveView.__final__ and RealizedReturn.__final__
    assert require_predictive(view) is view and require_realized(label) is label
    with pytest.raises(TypeError, match="features take a PredictiveView, not RealizedReturn"):
        require_predictive(label)
    with pytest.raises(TypeError, match="labels take a RealizedReturn"):
        require_realized(view)
    # The derived-frame entry point takes the predictive view only.
    with pytest.raises(TypeError):
        md.adjusted_ohlcv(label)
    # Nothing on the predictive view offers a realized return, and the label carries no price series.
    assert not any("realized" in name for name in dir(view))
    assert not hasattr(label, "bars") and not hasattr(label, "adjusted")


# ---------------------------------------------------------------------------
# The realized view refuses instead of guessing
# ---------------------------------------------------------------------------

def refusal(md, sid, start, end) -> RealizedReturnRefused:
    with pytest.raises(RealizedReturnRefused) as err:
        md.realized(sid, start, end)
    return err.value


def test_a_period_past_the_knowledge_date_is_refused(pit_session):
    world = fx.build_world(pit_session)
    md = service(pit_session, world, knowledge=date(2024, 7, 2))
    r = refusal(md, world.security_id, date(2024, 6, 20), date(2024, 7, 3))
    assert r.codes == ("beyond_knowledge_date",) and "after the snapshot's knowledge date 2024-07-02" in str(r)
    assert md.realized(world.security_id, date(2024, 6, 20), date(2024, 6, 28)).value > 0


def test_a_period_over_an_unresolved_action_interval_is_refused_and_its_neighbours_are_not(pit_session):
    """The vendor's prices contain a dividend its actions endpoint does not report."""
    world = fx.build_world(pit_session, fake=fx.fake_world(report_dividend=False))
    sid, c = world.security_id, closes(pit_session, world)
    md = service(pit_session, world)
    r = refusal(md, sid, SIGNAL, HOLD_END)
    assert r.codes == ("open_quality_exclusion",)
    assert "unresolved_action_interval 2024-05-15..2024-05-15" in str(r) and "implied_not_reported" in str(r)
    # Up to the close before the ex-date, and from the ex-date close on, the return is a known fact.
    assert md.realized(sid, SIGNAL, date(2024, 5, 14)).value == pytest.approx(c[date(2024, 5, 14)] / c[SIGNAL] - 1.0)
    assert md.realized(sid, EX, HOLD_END).value == pytest.approx(c[HOLD_END] / c[EX] - 1.0)
    # One session either way overlaps it.
    assert refusal(md, sid, date(2024, 5, 14), HOLD_END).codes == ("open_quality_exclusion",)
    assert refusal(md, sid, SIGNAL, EX).codes == ("open_quality_exclusion",)
    # The predictive view is unaffected: it reports what was known, and the exclusion is there to read.
    assert md.predictive(sid, HOLD_END).bar(EX) is not None
    assert md.quality(sid, SIGNAL, HOLD_END, kinds=(CoverageKind.RAW_BARS,)).status is CoverageStatus.NOT_COVERED


def test_a_period_whose_actions_were_never_reconciled_is_refused(pit_session):
    world = fx.build_world(pit_session, reconcile=False)
    r = refusal(service(pit_session, world), world.security_id, SIGNAL, HOLD_END)
    assert r.codes == ("not_covered",) and "action_reconciliation" in str(r) and "Unknown is not covered" in str(r)


def test_a_period_with_an_action_nobody_verified_is_refused(pit_session):
    world = fx.build_world(pit_session)
    CorporateActionStore(pit_session).record(world.security_id, CorporateActionRecord(
        "manual:special", ActionType.CASH_DIVIDEND, date(2024, 5, 21), date(2024, 5, 21), "typed in by hand",
        cash_amount=1.0))
    md = service(pit_session, world)
    r = refusal(md, world.security_id, SIGNAL, HOLD_END)
    assert r.codes == ("unverified_action",) and "manual:special" in str(r)
    assert md.realized(world.security_id, SIGNAL, date(2024, 5, 20)).actions_applied[0].action_key == (
        "alpaca:fixture-dividend")
    # A symbol change has no effect on a return and needs no verification.
    CorporateActionStore(pit_session).record(world.security_id, CorporateActionRecord(
        "manual:rename", ActionType.SYMBOL_CHANGE, date(2024, 6, 12), date(2024, 6, 12), "by hand", new_symbol="DIVX"))
    assert service(pit_session, world).realized(world.security_id, date(2024, 6, 3), date(2024, 6, 20)).value > 0


def test_missing_coverage_other_exclusions_and_degenerate_periods_are_refused(pit_session):
    world = fx.build_world(pit_session)
    sid = world.security_id
    md = service(pit_session, world)
    before_data = refusal(md, sid, date(2023, 12, 28), date(2024, 1, 10))
    assert set(before_data.codes) == {"not_covered", "missing_bar"}
    assert refusal(md, sid, HOLD_END, HOLD_END).codes == ("no_holding_period",)
    assert refusal(md, sid, HOLD_END, SIGNAL).codes == ("no_holding_period",)
    assert refusal(md, sid, date(2024, 5, 24), date(2024, 5, 27)).codes == ("no_holding_period",)   # Memorial Day weekend

    # Coverage and verifications that were not yet known at the snapshot's knowledge date do not count
    # (the ingest and the reconciliation of this fixture ran on 2024-07-01).
    early = service(pit_session, world, knowledge=date(2024, 6, 30))
    assert refusal(early, sid, SIGNAL, HOLD_END).codes == ("not_covered", "unverified_action")

    # Any open blocking event over the period, here a fingerprint mismatch on the base day's bar.
    q = QualityStore(pit_session)
    event, _ = q.open_event(sid, fx.SOURCE, QualityEventType.FINGERPRINT_MISMATCH, SIGNAL, SIGNAL,
                            known_at=date(2024, 6, 1), reason="series changed")
    blocked = service(pit_session, world)
    assert refusal(blocked, sid, SIGNAL, HOLD_END).codes == ("open_quality_exclusion",)
    assert blocked.realized(sid, date(2024, 5, 13), HOLD_END).value > 0
    # Closed with a new row: a snapshot taken after that states the return again.
    q.resolve(event.id, resolved_on=date(2024, 7, 2), reason="vendor confirmed the series", actor="reviewer:test")
    assert service(pit_session, world).realized(sid, SIGNAL, HOLD_END).value > 0
    # An informational event (a halted session) does not block.
    q.open_event(sid, fx.SOURCE, QualityEventType.HALTED_NO_VOLUME, date(2024, 5, 16), date(2024, 5, 16),
                 known_at=date(2024, 6, 1), reason="no volume")
    assert service(pit_session, world).realized(sid, SIGNAL, HOLD_END).value > 0


def test_a_security_that_ended_inside_the_period(pit_session):
    last_bar, gone = date(2024, 6, 14), date(2024, 6, 17)
    world = fx.build_world(pit_session, end=last_bar)
    sid, c = world.security_id, closes(pit_session, world)
    statuses = StatusStore(pit_session)
    statuses.record(sid, StatusEvidence(HistoryStatus.DELISTED, "fixture:form-25", gone, effective_date=gone))

    # Delisted, and nothing says what holders received: no number, never 0 and never -100 %.
    unknown = refusal(service(pit_session, world), sid, date(2024, 6, 3), date(2024, 6, 28))
    assert unknown.codes == ("terminal_return_unavailable",)

    statuses.record(sid, StatusEvidence(
        HistoryStatus.DELISTED, "fixture:last-otc-trade", date(2024, 6, 20), effective_date=gone,
        terminal_basis=TerminalReturnBasis.FINAL_TRADING_PRICE, terminal_value_per_share=10.0))
    md = service(pit_session, world)
    ended = md.realized(sid, date(2024, 6, 3), date(2024, 6, 28))
    assert (ended.includes_terminal, ended.terminal_basis, ended.end_bar_date) == (
        True, TerminalReturnBasis.FINAL_TRADING_PRICE, last_bar)
    assert ended.value == pytest.approx(10.0 / c[date(2024, 6, 3)] - 1.0)
    # Before the end it is an ordinary period; after it there is nothing to hold.
    assert md.realized(sid, date(2024, 6, 3), date(2024, 6, 12)).includes_terminal is False
    assert refusal(md, sid, date(2024, 6, 18), date(2024, 6, 28)).codes == ("ended_before_period",)


# ---------------------------------------------------------------------------
# L3 is derived; the cache is never authoritative
# ---------------------------------------------------------------------------

def test_adjusted_ohlcv_is_derived_from_raw_bars_and_known_actions(pit_session):
    world = fx.build_world(pit_session)
    md = service(pit_session, world)
    view = md.predictive(world.security_id, fx.LAST_DAY)
    frame = md.adjusted_ohlcv(view)
    assert list(frame.columns) == ADJUSTED_COLUMNS and len(frame) == len(view.bars)
    last, first = frame.iloc[-1], frame.iloc[0]
    assert (last["adj_close"], last["adj_open"]) == (last["close"], last["open"])       # back-adjusted to the last bar
    # Before the split and the dividend the adjusted price is about half the raw one, less the dividend.
    assert first["adj_close"] / first["close"] == pytest.approx(0.5 * (1 - 0.0099), rel=1e-3)
    for col in ("open", "high", "low"):
        assert (frame[f"adj_{col}"] / frame[col]).tolist() == pytest.approx((frame["adj_close"] / frame["close"]).tolist())
    assert frame["volume"].tolist() == [b.volume for b in view.bars]                     # volume stays raw
    # With the actions known at an earlier cutoff the same raw bars give another, equally valid, series.
    early = md.adjusted_ohlcv(md.predictive(world.security_id, date(2024, 5, 17)))
    assert early.iloc[0]["adj_close"] / early.iloc[0]["close"] == pytest.approx(0.5)


def test_the_cache_is_used_when_it_matches_and_ignored_when_it_does_not(pit_session):
    world = fx.build_world(pit_session)
    sid = world.security_id
    cache = DerivedFrameCache()
    md = service(pit_session, world, cache=cache)
    view = md.predictive(sid, fx.LAST_DAY)
    truth = view.adjusted()

    first = md.adjusted_ohlcv(view)
    assert (cache.misses, cache.hits, cache.rejected) == (1, 0, 0) and len(cache.backend) == 1
    second = md.adjusted_ohlcv(view)
    assert (cache.misses, cache.hits, cache.rejected) == (1, 1, 0)
    pd.testing.assert_frame_equal(first, truth)
    pd.testing.assert_frame_equal(second, truth)                    # exact round trip, not approximately equal
    (key,) = cache.backend

    def corrupted(mutate) -> pd.DataFrame:
        entry = json.loads(cache.backend[key])
        mutate(entry)
        cache.backend[key] = json.dumps(entry)
        rejected = cache.rejected
        out = md.adjusted_ohlcv(view)
        assert cache.rejected == rejected + 1                       # the entry was not trusted
        return out

    def flip_prices(entry):
        body = json.loads(entry["payload"])
        for row in body["rows"]:
            row[9] = row[9] * 3.0                                   # adj_close
        entry["payload"] = json.dumps(body)

    def forge_consistently(entry):
        # Wrong numbers with a checksum that matches them, as if written for other inputs.
        flip_prices(entry)
        entry["input_hash"] = "f" * 64
        entry["checksum"] = DerivedFrameCache._checksum(entry["snapshot_id"], entry["input_hash"], entry["payload"])

    def other_snapshot(entry):
        entry["snapshot_id"] = "0" * 64
        entry["checksum"] = DerivedFrameCache._checksum(entry["snapshot_id"], entry["input_hash"], entry["payload"])

    for mutate in (flip_prices, forge_consistently, other_snapshot,
                   lambda e: e.pop("checksum"), lambda e: e.update(payload="not json")):
        pd.testing.assert_frame_equal(corrupted(mutate), truth)     # results are unaffected
        pd.testing.assert_frame_equal(md.adjusted_ohlcv(view), truth)   # and the entry was rewritten correctly
    cache.backend[key] = "garbage"
    pd.testing.assert_frame_equal(md.adjusted_ohlcv(view), truth)

    # Another cutoff and another snapshot are other keys; a view of another snapshot is refused outright.
    md.adjusted_ohlcv(md.predictive(sid, SIGNAL))
    assert len(cache.backend) == 2
    other = service(pit_session, world, knowledge=date(2024, 7, 3), cache=cache)
    other.adjusted_ohlcv(other.predictive(sid, fx.LAST_DAY))
    assert len(cache.backend) == 3
    with pytest.raises(ValueError, match="another snapshot"):
        other.adjusted_ohlcv(view)
    # Without a cache the answer is the same.
    pd.testing.assert_frame_equal(service(pit_session, world).adjusted_ohlcv(view), truth)
