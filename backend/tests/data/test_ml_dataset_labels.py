"""Labels (D) of ``ml.pit_dataset``: next eligible session close to horizon exit close.

The central test runs the research backtest ENGINE on the same securities and
asserts that a label equals the return the engine realises between the same
entry and exit fills, including across a dividend and through a delisting.
"""
from __future__ import annotations

import math
from datetime import date
from types import SimpleNamespace

import pytest

import ml_dataset_fixture as fx
from data.security_master.research_bridge import (TotalReturnBarSource, backtest_history_adapter,
                                                  exchange_calendar)
from ml.pit_dataset.labels import (FLAGGED_REASONS, LABELLED, LEGACY_LABEL_NAME, LabelDefinitionError,
                                   compare_label_definitions, execution_convention, execution_record,
                                   label_sessions, legacy_same_close_log_return, next_close_label)
from ml.research_backtest import ExecutionMode, simulate
from ml.research_backtest.config import BacktestConfig, load_config

D = date
H = fx.HORIZON


@pytest.fixture(scope="module")
def env():
    session, engine = fx.make_session()
    world = fx.build_world(session)
    yield SimpleNamespace(session=session, world=world, md=fx.service(session, world))
    session.close()
    engine.dispose()


def label(env, name: str, t: date, h: int = H):
    return next_close_label(env.md, env.world.sid(name), t, h)


def engine_run(env, signals: dict):
    """The research backtest engine on the fixture: next-session-close fills, zero cost
    (a label is a gross return), the pipeline's calendar, statuses and evidence by security ID."""
    bars = TotalReturnBarSource(env.session, fx.SOURCE, fx.KNOWLEDGE)
    history = backtest_history_adapter(env.session, fx.KNOWLEDGE, fx.SOURCE)
    cfg = load_config()
    return simulate(signals=signals, bars=bars, calendar=exchange_calendar(fx.FIRST_DAY, fx.KNOWLEDGE),
                    execution_mode=cfg.base_mode, cost_bps_per_side=0.0, status_provider=history,
                    evidence_provider=history, failure_loss=None, liquidate_at_end=False)


# ---------------------------------------------------------------------------
# Definition
# ---------------------------------------------------------------------------

def test_a_label_runs_from_the_next_session_close_to_the_close_h_sessions_after_that_entry(env):
    c = env.world.closes("PLAIN")
    out = label(env, "PLAIN", D(2024, 5, 13))
    assert (out.status, out.entry_session, out.exit_session, out.exit_bar_date) == (
        LABELLED, D(2024, 5, 14), D(2024, 5, 21), D(2024, 5, 21))
    assert out.value == pytest.approx(c[D(2024, 5, 21)] / c[D(2024, 5, 14)] - 1.0, rel=1e-12)
    assert not out.includes_terminal and out.terminal_basis is None
    # NOT the signal bar's own close:
    assert out.value != pytest.approx(c[D(2024, 5, 20)] / c[D(2024, 5, 13)] - 1.0, abs=1e-6)
    # "Next session" is the exchange's: Friday 05-24 -> Tuesday 05-28 (Memorial Day), five sessions later 06-04.
    assert label_sessions(env.md, D(2024, 5, 24), 5) == (D(2024, 5, 28), D(2024, 6, 4))
    with pytest.raises(ValueError, match="not a trading session"):
        label_sessions(env.md, D(2024, 5, 27), 5)
    with pytest.raises(ValueError, match=">= 1"):
        label_sessions(env.md, D(2024, 5, 24), 0)


def test_a_label_includes_a_dividend_that_was_announced_after_the_signal(env):
    """DIVI's dividend (ex 05-15) became known on 05-20. A signal on 05-13 could not see it;
    the holder from 05-14 to 05-21 received it, so the label has it."""
    c, ex = env.world.closes("DIVI"), fx.svc.DIVIDEND_EX
    out = label(env, "DIVI", D(2024, 5, 13))
    expected = (c[D(2024, 5, 21)] / c[D(2024, 5, 14)]) * (c[ex] + 0.50) / c[ex] - 1.0
    assert out.value == pytest.approx(expected, rel=1e-12)
    assert [a.known_at for a in out.realized.actions_applied] == [fx.svc.DIVIDEND_KNOWN]
    assert out.realized.actions_applied[0].known_at > out.signal_date


def test_the_execution_convention_and_calendar_come_from_the_research_backtest(env):
    shared = load_config()
    assert execution_convention() == shared and shared.base_mode is ExecutionMode.NEXT_CLOSE
    assert execution_record(shared) == {
        "config_version": shared.config_version, "config_hash": shared.config_hash(), "base_mode": "next_close",
        "base_cost_bps_per_side": shared.base_cost_bps_per_side, "costs_provisional": shared.costs_provisional,
        "status": shared.status}
    # A methodology whose base fill is the next OPEN is not this label: refuse, do not relabel quietly.
    at_open = BacktestConfig(base_mode=ExecutionMode.NEXT_OPEN, comparison_modes=(ExecutionMode.NEXT_CLOSE,))
    with pytest.raises(LabelDefinitionError, match="next_close"):
        next_close_label(env.md, env.world.sid("PLAIN"), D(2024, 5, 13), H, execution=at_open)
    # The label's sessions are the sessions of the calendar the backtest is filled from.
    backtest_calendar = exchange_calendar(fx.FIRST_DAY, fx.KNOWLEDGE)
    for t in fx.SIGNAL_DATES:
        entry, exit_ = label_sessions(env.md, t, H)
        assert entry == backtest_calendar.next_session(t)
        walked = entry
        for _ in range(H):
            walked = backtest_calendar.next_session(walked)
        assert exit_ == walked


# ---------------------------------------------------------------------------
# Label == what the research backtest engine realises
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name,signal", [("PLAIN", D(2024, 5, 13)), ("DIVI", D(2024, 5, 13)),
                                         ("DIVI", D(2024, 4, 9)), ("HALT", D(2024, 5, 17)),
                                         ("LATE", D(2024, 5, 24))])
def test_a_label_equals_the_return_the_backtest_engine_realises_between_the_same_fills(env, name, signal):
    sid = env.world.sid(name)
    out = label(env, name, signal)
    assert out.labelled
    # Buy everything on the signal; sell everything on the signal one session before the exit.
    sell_signal = env.md.calendar.prev_session(out.exit_session)
    sim = engine_run(env, {signal: {sid: 1.0}, sell_signal: {sid: 0.0}})
    buy, sell = [f for f in sim.fills if f.security_id == sid]
    assert (buy.signal_session, buy.fill_session) == (signal, out.entry_session)
    assert (sell.signal_session, sell.fill_session) == (sell_signal, out.exit_session)
    assert sell.price / buy.price - 1.0 == pytest.approx(out.value, rel=1e-9)
    nav = dict(zip(sim.sessions, sim.nav))
    assert nav[out.exit_session] / nav[out.entry_session] - 1.0 == pytest.approx(out.value, rel=1e-9)
    assert nav[signal] == pytest.approx(1.0) and sim.total_cost == 0.0 and sim.no_fills == []


def test_a_label_through_a_delisting_equals_the_engine_s_terminal_outcome(env):
    """FAIL: last bar 05-24, delisted, holders could sell at 4.00. Entry 05-21, planned exit 05-29."""
    sid, c = env.world.sid("FAIL"), env.world.closes("FAIL")
    out = label(env, "FAIL", D(2024, 5, 20))
    assert (out.status, out.includes_terminal, out.terminal_basis) == (LABELLED, True, "final_trading_price")
    assert (out.entry_session, out.exit_session, out.exit_bar_date) == (D(2024, 5, 21), D(2024, 5, 29), fx.LAST_BAR)
    by_hand = (c[fx.LAST_BAR] / c[D(2024, 5, 21)]) * (fx.FINAL_PRICE / c[fx.LAST_BAR]) - 1.0
    assert out.value == pytest.approx(by_hand, rel=1e-12) and out.value < -0.5

    sim = engine_run(env, {D(2024, 5, 20): {sid: 1.0}})
    (event,) = sim.terminal_events
    assert (event.security_id, event.session, event.basis, event.treatment) == (
        sid, fx.ENDED, "final_trading_price", "evidence")
    nav = dict(zip(sim.sessions, sim.nav))
    assert nav[out.exit_session] / nav[out.entry_session] - 1.0 == pytest.approx(out.value, rel=1e-9)


# ---------------------------------------------------------------------------
# Eligibility: when there is no label
# ---------------------------------------------------------------------------

def test_no_bar_or_zero_volume_on_the_entry_session_means_no_label_exactly_where_the_engine_has_no_fill(env):
    signal = D(2024, 5, 20)                                  # entry would be 05-21
    halt, gapp, plain = (env.world.sid(n) for n in ("HALT", "GAPP", "PLAIN"))
    sim = engine_run(env, {signal: {halt: 0.3, gapp: 0.3, plain: 0.3}})
    assert {(n.security_id, n.reason) for n in sim.no_fills} == {(halt, "not_tradable"), (gapp, "no_bar")}
    assert {f.security_id for f in sim.fills} == {plain}

    no_volume, no_bar, fine = label(env, "HALT", signal), label(env, "GAPP", signal), label(env, "PLAIN", signal)
    assert (no_volume.status, no_bar.status, fine.status) == ("entry_not_tradable", "entry_no_bar", LABELLED)
    for out in (no_volume, no_bar):
        # No label: not a label from the previous close, not one from the next session that trades.
        assert out.value is None and out.realized is None and out.exit_bar_date is None
        assert out.entry_session == fx.HALT_DAY and not out.flagged


def test_a_zero_volume_exit_session_means_no_label(env):
    out = label(env, "HALT", D(2024, 5, 13))                 # exit would be 05-21
    assert (out.status, out.value, out.exit_session) == ("exit_not_tradable", None, fx.HALT_DAY)
    # Holding THROUGH the halt is fine: entry 05-20, exit 05-28.
    assert label(env, "HALT", D(2024, 5, 17)).labelled


def test_a_delisting_with_no_evidenced_outcome_is_flagged_and_never_an_assumed_loss(env):
    out = label(env, "GONE", D(2024, 5, 20))
    assert (out.status, out.value, out.flagged) == ("terminal_return_unavailable", None, True)
    assert "no evidence states a terminal return" in out.detail
    assert "terminal_return_unavailable" in FLAGGED_REASONS
    # Before the delisting touches the window, GONE has an ordinary label.
    assert label(env, "GONE", D(2024, 5, 13)).labelled


def test_a_security_that_stops_trading_before_or_at_the_entry(env):
    after_last_bar = label(env, "FAIL", fx.LAST_BAR)         # entry 05-28: there is no bar
    assert (after_last_bar.status, after_last_bar.value) == ("entry_no_bar", None)
    # Entry ON the last bar (signal 05-23, entry 05-24): the engine fills at that close and the
    # next session has no bar, so the whole label is the evidenced terminal return.
    sid, c = env.world.sid("FAIL"), env.world.closes("FAIL")
    on_last_bar = label(env, "FAIL", D(2024, 5, 23))
    assert (on_last_bar.status, on_last_bar.includes_terminal, on_last_bar.terminal_basis) == (
        LABELLED, True, "final_trading_price")
    assert (on_last_bar.entry_session, on_last_bar.exit_bar_date) == (fx.LAST_BAR, fx.LAST_BAR)
    assert on_last_bar.value == pytest.approx(fx.FINAL_PRICE / c[fx.LAST_BAR] - 1.0, rel=1e-12)
    sim = engine_run(env, {D(2024, 5, 23): {sid: 1.0}})
    (buy,) = sim.fills
    (event,) = sim.terminal_events
    assert (buy.fill_session, event.session, event.basis) == (fx.LAST_BAR, fx.ENDED, "final_trading_price")
    nav = dict(zip(sim.sessions, sim.nav))
    assert nav[on_last_bar.exit_session] / nav[fx.LAST_BAR] - 1.0 == pytest.approx(on_last_bar.value, rel=1e-9)
    # With no evidenced outcome the same position has no label, flagged, never an assumed loss.
    gone = label(env, "GONE", D(2024, 5, 23))
    assert (gone.status, gone.value, gone.flagged) == ("terminal_return_unavailable", None, True)


def test_a_label_whose_window_is_not_over_at_the_knowledge_date_does_not_exist(env):
    assert fx.KNOWLEDGE == D(2024, 7, 2)
    exit_later = next_close_label(env.md, env.world.sid("PLAIN"), D(2024, 6, 25), H)       # exit 07-03
    assert (exit_later.status, exit_later.exit_session, exit_later.value) == (
        "exit_beyond_knowledge_date", D(2024, 7, 3), None)
    entry_later = next_close_label(env.md, env.world.sid("PLAIN"), fx.KNOWLEDGE, H)       # entry 07-03
    assert (entry_later.status, entry_later.value) == ("entry_beyond_knowledge_date", None)
    # The last signal date whose window is fully known:
    assert next_close_label(env.md, env.world.sid("DIVI"), D(2024, 6, 20), H).exit_session == D(2024, 6, 28)
    # The same signal under an EARLIER knowledge date has no label yet.
    early = fx.service(env.session, env.world, knowledge=D(2024, 5, 20))
    assert next_close_label(early, env.world.sid("PLAIN"), D(2024, 5, 13), H).status == "exit_beyond_knowledge_date"
    assert label(env, "PLAIN", D(2024, 5, 13)).labelled


def test_an_open_quality_exclusion_in_the_holding_period_means_no_label(env):
    out = label(env, "GAPP", D(2024, 5, 13))                 # 05-14 .. 05-21 holds the missing session
    assert (out.status, out.value) == ("open_quality_exclusion", None) and "missing_session" in out.detail
    blocked = label(env, "QEXC", D(2024, 5, 2))              # 05-03 .. 05-10 holds the fingerprint mismatch
    assert blocked.status == "open_quality_exclusion" and "fingerprint_mismatch" in blocked.detail


# ---------------------------------------------------------------------------
# Legacy same-close label: comparison only
# ---------------------------------------------------------------------------

def test_the_legacy_label_is_kept_under_an_explicit_name_and_differs_as_reported(env):
    plain, divi = env.world.sid("PLAIN"), env.world.sid("DIVI")
    c = env.world.closes("PLAIN")
    t = D(2024, 5, 13)
    value, why = legacy_same_close_log_return(env.md, plain, t, H)
    assert why == "" and value == pytest.approx(math.log(c[D(2024, 5, 20)] / c[t]), rel=1e-12)
    assert LEGACY_LABEL_NAME == "legacy_same_close_log_return"

    keys = [(s, d) for s in (plain, divi) for d in (D(2024, 5, 13), D(2024, 5, 17), D(2024, 5, 22))]
    keys += [(env.world.sid("HALT"), D(2024, 5, 20)), (env.world.sid("FAIL"), D(2024, 5, 20))]
    report = compare_label_definitions(env.md, keys, H)
    assert report["n_keys"] == 8 and "NOT executable" in report["legacy"]
    rows = {(r["security_id"], r["signal_date"]): r for r in report["rows"]}

    first = rows[(plain, "2024-05-13")]
    assert (first["canonical_entry"], first["canonical_exit"]) == ("2024-05-14", "2024-05-21")
    assert (first["legacy_entry"], first["legacy_exit"]) == ("2024-05-13", "2024-05-20")
    canonical = c[D(2024, 5, 21)] / c[D(2024, 5, 14)] - 1.0
    legacy = c[D(2024, 5, 20)] / c[D(2024, 5, 13)] - 1.0
    assert first["canonical_return"] == pytest.approx(canonical, rel=1e-12)
    assert first["legacy_simple_return"] == pytest.approx(legacy, rel=1e-12)
    assert first[LEGACY_LABEL_NAME] == pytest.approx(math.log1p(legacy), rel=1e-12)
    assert first["canonical_minus_legacy"] == pytest.approx(canonical - legacy, rel=1e-9)
    # The two windows share h-1 sessions: the difference is exactly the first legacy day
    # (signal close -> entry close) against the last canonical day.
    first_day = c[D(2024, 5, 14)] / c[D(2024, 5, 13)]
    last_day = c[D(2024, 5, 21)] / c[D(2024, 5, 20)]
    assert (1 + canonical) / (1 + legacy) == pytest.approx(last_day / first_day, rel=1e-12)

    # The halted entry: the legacy label exists (it assumes a fill nobody could get), the canonical one does not.
    halted = rows[(env.world.sid("HALT"), "2024-05-20")]
    assert halted["canonical_status"] == "entry_not_tradable" and halted["canonical_return"] is None
    assert halted["legacy_simple_return"] is not None
    # Through the delisting: the canonical label has the terminal outcome, the legacy one has no bar pair.
    failed = rows[(env.world.sid("FAIL"), "2024-05-20")]
    assert failed["canonical_return"] < -0.5 and failed["legacy_simple_return"] is None
    assert (report["n_both_defined"], report["n_legacy_only"], report["n_canonical_only"]) == (6, 1, 1)
    assert report["max_abs_difference"] >= report["mean_abs_difference"] > 0


# ---------------------------------------------------------------------------
# Labels resting on a reported dividend the prices cannot confirm
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def small():
    from data.security_master.market_data import PointInTimeMarketData
    from data.security_master.snapshot import SnapshotStore, UniverseDefinition

    session, engine = fx.make_session()
    sid = fx.build_small_dividend_world(session)
    manifest = SnapshotStore(session).create(
        knowledge_date=fx.KNOWLEDGE, price_source=fx.SOURCE,
        universe=UniverseDefinition("ml-dataset-small-dividend", (sid,), "one invented security"))
    yield SimpleNamespace(session=session, sid=sid, manifest=manifest,
                          md=PointInTimeMarketData(session, manifest), PointInTimeMarketData=PointInTimeMarketData)
    session.close()
    engine.dispose()


def test_a_label_on_an_unconfirmable_small_dividend_is_a_label_that_carries_its_bound(small):
    from data.security_master.pit_policy import DEFAULT_POLICY

    out = next_close_label(small.md, small.sid, D(2024, 5, 10), H)          # 05-13 .. 05-20 holds ex 05-15
    assert out.labelled and out.rests_on_unconfirmed_actions is True
    assert 0 < out.unconfirmed_error_bound <= DEFAULT_POLICY.max_unconfirmed_error_bound_per_period
    assert out.unconfirmed_error_bound == out.realized.unconfirmed_error_bound
    assert [a.cash_amount for a in out.realized.unconfirmed_actions] == [fx.svc.SMALL_DIVIDEND]
    clean = next_close_label(small.md, small.sid, D(2024, 6, 3), H)
    assert clean.labelled and (clean.rests_on_unconfirmed_actions, clean.unconfirmed_error_bound) == (False, 0.0)

    # Above the policy's per-period limit the realized view refuses: that is a no-label reason.
    from dataclasses import replace as dc_replace
    tight = dc_replace(DEFAULT_POLICY, version="test:tight",
                       max_unconfirmed_error_bound_per_period=out.unconfirmed_error_bound / 2)
    strict_md = small.PointInTimeMarketData(small.session, small.manifest, policy=tight)
    refused = next_close_label(strict_md, small.sid, D(2024, 5, 10), H)
    assert (refused.status, refused.value, refused.flagged) == ("unconfirmed_action_bound_exceeded", None, False)
    assert "test:tight" in refused.detail
    assert next_close_label(strict_md, small.sid, D(2024, 6, 3), H).labelled


def test_the_dataset_carries_the_unconfirmed_columns_and_the_manifest_counts_them(small):
    from ml.pit_dataset.adapter import build_dataset
    from ml.pit_dataset.integrity import evaluate_dataset_integrity

    dates = [D(2024, 5, 9), D(2024, 5, 10), D(2024, 6, 3)]
    ds = build_dataset(small.md, dates, config=fx.CONFIG, git_commit=fx.GIT_COMMIT, git_dirty=False)
    flags = dict(zip(ds.table["signal_date"], ds.table["label_rests_on_unconfirmed_actions"]))
    assert flags == {D(2024, 5, 9): True, D(2024, 5, 10): True, D(2024, 6, 3): False}
    bounds = ds.table["label_unconfirmed_error_bound"]
    assert (bounds[ds.table["label_rests_on_unconfirmed_actions"]] > 0).all()
    assert (bounds[~ds.table["label_rests_on_unconfirmed_actions"]] == 0).all()
    body = ds.manifest.body
    assert body["rows"]["n_labels_on_unconfirmed_actions"] == 2
    assert body["pit_policy"]["version"] == small.md.policy.version
    info = evaluate_dataset_integrity(ds, ds.manifest, small.md).informational["unconfirmed_action_labels"]
    assert (info["n_labels"], info["n_on_unconfirmed_actions"], info["blocking"]) == (3, 2, False)
    assert info["share"] == pytest.approx(2 / 3) and info["max_error_bound"] == pytest.approx(bounds.max())


def test_a_label_on_an_unconfirmable_dividend_equals_what_the_backtest_engine_realises(small):
    out = next_close_label(small.md, small.sid, D(2024, 5, 10), H)
    assert out.rests_on_unconfirmed_actions
    bars = TotalReturnBarSource(small.session, fx.SOURCE, fx.KNOWLEDGE)
    sell_signal = small.md.calendar.prev_session(out.exit_session)
    sim = simulate(signals={D(2024, 5, 10): {small.sid: 1.0}, sell_signal: {small.sid: 0.0}}, bars=bars,
                   calendar=exchange_calendar(fx.FIRST_DAY, fx.KNOWLEDGE), execution_mode=load_config().base_mode,
                   cost_bps_per_side=0.0, liquidate_at_end=False)
    buy, sell = sim.fills
    assert (buy.fill_session, sell.fill_session) == (out.entry_session, out.exit_session)
    assert sell.price / buy.price - 1.0 == pytest.approx(out.value, rel=1e-9)
