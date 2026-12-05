"""Point-in-time universe (A) and features at the signal cutoff (C) of ``ml.pit_dataset``.

World: ``ml_dataset_fixture`` (ten invented securities, no network). The tests
state the rule they prove in their name; expected values are derived here from
the raw bars, never read back from the code under test.
"""
from __future__ import annotations

import math
from datetime import date, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

import ml_dataset_fixture as fx
from data.security_master.market_data import LookaheadError
from ml import gate_pipeline as legacy_gate
from ml import pit_features as pf
from ml.pit_dataset import timing
from ml.pit_dataset.config import (DEFAULT_CONFIG_PATH, DatasetConfig, LabelConfig, UniverseConfig,
                                   load_dataset_config)
from ml.pit_dataset.features import (FEATURE_SPECS, PRICE_VOLUME_FEATURES, SEC_FUNDAMENTAL_FEATURES,
                                     SecFilingSource, feature_specs, price_volume_features, sec_filing_features)
from ml.pit_dataset.universe import PointInTimeUniverse

D = date
UNIVERSE = UniverseConfig(min_history_sessions=60)


@pytest.fixture(scope="module")
def env():
    session, engine = fx.make_session()
    world = fx.build_world(session)
    yield SimpleNamespace(session=session, world=world, md=fx.service(session, world))
    session.close()
    engine.dispose()


def names(env, ids) -> set:
    return {env.world.name(s) for s in ids}


# ---------------------------------------------------------------------------
# A. Universe
# ---------------------------------------------------------------------------

def test_members_on_a_date_include_securities_that_were_delisted_afterwards(env):
    on = PointInTimeUniverse(env.md, UNIVERSE).on(D(2024, 5, 20))
    # FAIL and GONE stop trading four sessions later. On the signal date nothing says so: they are members.
    assert names(env, on.member_ids) == {"DIVI", "PLAIN", "HALT", "GAPP", "FAIL", "GONE", "QEXC"}
    assert all(sid.startswith("QS") for sid in on.member_ids)
    by_name = {env.world.name(m.security_id): m for m in on.members}
    assert by_name["FAIL"].identifiers == (("cusip", fx.CUSIP["FAIL"]),)
    # No status evidence is dated on or before the signal date, so every member is 'unresolved' THEN.
    assert on.status_counts == {"active": 0, "missing_data": 0, "delisted": 0, "acquired_merged": 0,
                                "bankrupt": 0, "unresolved": 7}


def test_what_became_of_the_members_is_reported_separately_for_the_survivorship_gate(env):
    universe = PointInTimeUniverse(env.md, UNIVERSE)
    later = universe.outcome_snapshot(D(2024, 5, 20))
    assert (later.membership_date, later.status_as_of) == (D(2024, 5, 20), fx.KNOWLEDGE)
    assert later.status_counts == {"active": 4, "missing_data": 0, "delisted": 2, "acquired_merged": 0,
                                   "bankrupt": 0, "unresolved": 1}
    assert later.includes_delisted and later.n_terminal == 2
    assert {env.world.name(m.security_id) for m in later.members if m.is_terminal} == {"FAIL", "GONE"}
    with pytest.raises(ValueError, match="before the membership date"):
        universe.outcome_snapshot(D(2024, 5, 20), status_as_of=D(2024, 5, 1))


def test_ambiguous_and_unresolved_identities_are_excluded_with_a_reason_never_guessed_in(env):
    on = PointInTimeUniverse(env.md, UNIVERSE).on(D(2024, 5, 20))
    reasons = {env.world.name(e.security_id): e for e in on.excluded}
    assert {n: e.reason for n, e in reasons.items()} == {
        "AMB1": "identity_ambiguous", "AMB2": "identity_ambiguous", "UNRS": "identity_unresolved",
        "LATE": "identity_not_known_on_date"}
    assert env.world.sid("AMB2") in reasons["AMB1"].detail and fx.CUSIP["AMB"] in reasons["AMB1"].detail
    assert "none validated" in reasons["UNRS"].detail
    assert on.excluded_counts == {"identity_ambiguous": 2, "identity_not_known_on_date": 1, "identity_unresolved": 1}
    # Every candidate of the snapshot is either a member or listed with a reason.
    assert len(on.members) + len(on.excluded) == len(env.world.ids)


def test_a_mapping_that_became_known_later_does_not_make_a_member_earlier(env):
    universe = PointInTimeUniverse(env.md, UNIVERSE)
    late = env.world.sid("LATE")
    day_before = D(2024, 5, 21)
    assert universe.on(day_before).reason_for(late) == "identity_not_known_on_date"
    assert late in universe.on(fx.LATE_KNOWN).member_ids          # the mapping is valid since January, known 05-22


def test_a_security_leaves_the_universe_when_its_bars_stop_and_when_its_ending_is_known(env):
    universe = PointInTimeUniverse(env.md, UNIVERSE)
    fail = env.world.sid("FAIL")
    assert fail in universe.on(fx.LAST_BAR).member_ids
    assert universe.on(D(2024, 5, 28)).reason_for(fail) == "no_bar_on_signal_date"      # the filing is dated 05-29
    assert universe.on(D(2024, 5, 29)).reason_for(fail) == "history_ended"


def test_membership_on_a_date_does_not_depend_on_anything_recorded_after_it(env):
    """The universe of t from a snapshot whose knowledge date IS t equals the
    universe of t from the snapshot taken six weeks later."""
    late = PointInTimeUniverse(env.md, UNIVERSE)
    for t in (D(2024, 5, 13), D(2024, 5, 22), D(2024, 5, 24), D(2024, 5, 28)):
        early = PointInTimeUniverse(fx.service(env.session, env.world, knowledge=t), UNIVERSE)
        assert early.on(t).member_ids == late.on(t).member_ids, t
        assert early.on(t).excluded == late.on(t).excluded, t
        assert early.on(t).status_counts == late.on(t).status_counts, t
    with pytest.raises(ValueError, match="after the snapshot's knowledge date"):
        late.on(D(2024, 7, 3))


def test_eligibility_filters_are_explicit_config_evaluated_on_the_signal_date(env):
    t = D(2024, 5, 20)
    plain, closes = env.world.sid("PLAIN"), env.world.closes("PLAIN")
    n_bars = len([d for d in closes if d <= t])

    exact = PointInTimeUniverse(env.md, UniverseConfig(min_history_sessions=n_bars)).on(t)
    one_more = PointInTimeUniverse(env.md, UniverseConfig(min_history_sessions=n_bars + 1)).on(t)
    assert plain in exact.member_ids and one_more.reason_for(plain) == "insufficient_history"

    floor = closes[t]
    assert plain in PointInTimeUniverse(env.md, UniverseConfig(min_price=floor)).on(t).member_ids
    assert PointInTimeUniverse(env.md, UniverseConfig(min_price=floor + 0.01)).on(t).reason_for(plain) \
        == "below_min_price"

    bars = [b for b in env.md.predictive(plain, t).bars][-20:]
    median = sorted(b.close * b.volume for b in bars)
    median = (median[9] + median[10]) / 2
    ok = PointInTimeUniverse(env.md, UniverseConfig(min_median_dollar_volume=median)).on(t)
    high = PointInTimeUniverse(env.md, UniverseConfig(min_median_dollar_volume=median * 1.0001)).on(t)
    assert plain in ok.member_ids and high.reason_for(plain) == "below_min_dollar_volume"


def test_a_security_class_filter_needs_a_point_in_time_classifier_and_never_guesses(env):
    t = D(2024, 5, 20)
    cfg = UniverseConfig(security_classes=("equity",))
    with pytest.raises(ValueError, match="stores no security class"):
        PointInTimeUniverse(env.md, cfg)
    known = {env.world.sid("PLAIN"): "equity", env.world.sid("DIVI"): "fund"}
    asked = []

    def classifier(security_id, as_of):
        asked.append(as_of)
        return known.get(security_id)

    on = PointInTimeUniverse(env.md, cfg, classifier=classifier).on(t)
    assert names(env, on.member_ids) == {"PLAIN"}
    assert on.reason_for(env.world.sid("DIVI")) == "security_class_not_eligible"
    assert on.reason_for(env.world.sid("HALT")) == "security_class_unknown"
    assert set(asked) == {t}


def test_membership_can_be_restricted_to_named_mapping_sources(env):
    t = D(2024, 5, 20)
    on = PointInTimeUniverse(env.md, UniverseConfig(identifier_sources=("sec_13f_list",))).on(t)
    assert on.members == () and set(on.excluded_counts) == {"identity_not_known_on_date"}
    assert PointInTimeUniverse(env.md, UniverseConfig(identifier_sources=("fixture:listing",))).on(t).members


def test_the_yaml_config_equals_the_defaults_and_refuses_what_would_weaken_the_rule():
    import yaml

    assert load_dataset_config() == DatasetConfig()
    raw = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text())
    assert DatasetConfig.from_dict(raw).to_dict() == DatasetConfig().to_dict()
    assert DatasetConfig().universe.to_dict()["membership"] == {
        "identifier_types": ["cusip", "figi"], "identifier_sources": None, "require_validated": True,
        "knowledge_cutoff": "signal_date"}
    with pytest.raises(ValueError, match="identifies an issuer"):
        UniverseConfig(identifier_types=("cik",))
    with pytest.raises(ValueError, match="ticker is reused"):
        UniverseConfig(identifier_types=("cusip", "ticker"))
    with pytest.raises(ValueError, match="cannot be turned off"):
        UniverseConfig.from_dict({"membership": {"require_validated": False}})
    with pytest.raises(ValueError, match="must be 'signal_date'"):
        UniverseConfig.from_dict({"membership": {"knowledge_cutoff": "today"}})
    with pytest.raises(ValueError, match="unknown"):
        DatasetConfig.from_dict({"labels": {}})
    with pytest.raises(ValueError, match=">= 1"):
        LabelConfig(horizon_sessions=0)
    assert DatasetConfig(label=LabelConfig(horizon_sessions=7)).config_hash() != DatasetConfig().config_hash()
    assert LabelConfig(horizon_sessions=20).column == "fwd_total_return_next_close_h20"


# ---------------------------------------------------------------------------
# C. Features
# ---------------------------------------------------------------------------

def test_feature_builders_refuse_the_realized_view(env):
    plain = env.world.sid("PLAIN")
    realized = env.md.realized(plain, D(2024, 5, 14), D(2024, 5, 21))
    with pytest.raises(TypeError, match="features take a PredictiveView"):
        price_volume_features(realized, env.md.calendar)
    with pytest.raises(TypeError, match="features take a PredictiveView"):
        sec_filing_features([realized], {}, SecFilingSource(pd.DataFrame()), env.md.calendar)
    with pytest.raises(TypeError):
        price_volume_features({"security_id": plain}, env.md.calendar)


def test_ported_price_volume_features_equal_the_legacy_formulas_on_the_same_series(env):
    """PLAIN has no corporate action, so its adjusted series is its raw series and the
    legacy panel function can be fed the same bars. Every ported feature must agree."""
    t = D(2024, 5, 22)
    view = env.md.predictive(env.world.sid("PLAIN"), t)
    got = price_volume_features(view, env.md.calendar)
    ohlcv = pd.DataFrame([{"symbol": "PLAIN", "date": pd.Timestamp(b.bar_date), "open": b.open, "high": b.high,
                           "low": b.low, "close": b.close, "volume": b.volume} for b in view.bars])
    legacy = legacy_gate.compute_features(ohlcv, {}, horizon=5)
    row = legacy[legacy["date"] == pd.Timestamp(t)].iloc[0]
    defined = 0
    for name in PRICE_VOLUME_FEATURES:
        assert got.values[name] == pytest.approx(float(row[name]), rel=1e-9, abs=1e-12, nan_ok=True), name
        defined += 0 if math.isnan(got.values[name]) else 1
    assert defined >= 14                                   # the long look-backs are NaN in a five-month fixture
    assert got.window_start == fx.FIRST_DAY and set(got.values) == set(PRICE_VOLUME_FEATURES)


def test_features_use_only_the_corporate_actions_known_at_the_cutoff(env):
    """DIVI: 0.50 dividend, ex 05-15, known 05-20. A 5-session momentum that spans the
    ex-date is price-only on 05-17 and includes the dividend from 05-20."""
    divi, c = env.world.sid("DIVI"), env.world.closes("DIVI")
    ex = fx.svc.DIVIDEND_EX
    before = price_volume_features(env.md.predictive(divi, D(2024, 5, 17)), env.md.calendar)
    assert before.values["momentum_5d"] == pytest.approx(math.log(c[D(2024, 5, 17)] / c[D(2024, 5, 10)]), rel=1e-12)
    after = price_volume_features(env.md.predictive(divi, D(2024, 5, 20)), env.md.calendar)
    with_dividend = math.log(c[D(2024, 5, 20)] / c[D(2024, 5, 13)]) + math.log((c[ex] + 0.50) / c[ex])
    assert after.values["momentum_5d"] == pytest.approx(with_dividend, rel=1e-12)
    # The split (known before its ex-date) never shows as a -50 % day.
    across = price_volume_features(env.md.predictive(divi, D(2024, 4, 16)), env.md.calendar)
    assert abs(across.values["momentum_5d"]) < 0.01 and across.values["realized_vol_20d"] < 0.05


def test_every_feature_value_carries_the_time_it_became_knowable(env):
    cal = env.md.calendar
    divi = env.world.sid("DIVI")
    for t in (D(2024, 5, 17), D(2024, 5, 20), D(2024, 5, 22)):
        fv = price_volume_features(env.md.predictive(divi, t), cal)
        close = timing.session_close(cal, t)
        for name, value in fv.values.items():
            assert (fv.available_at[name] is None) == math.isnan(value), name
            if fv.available_at[name] is not None:
                assert fv.available_at[name] == close       # the signal bar's own close; nothing later
    assert timing.iso(timing.session_close(cal, D(2024, 5, 20))) == "2024-05-20T20:00:00+00:00"
    assert timing.iso(timing.pre_open(D(2024, 1, 16))) == "2024-01-16T14:30:00+00:00"       # winter time
    assert timing.iso(timing.session_close(cal, D(2026, 11, 27))) == "2026-11-27T18:00:00+00:00"   # 13:00 early close
    with pytest.raises(ValueError, match="not a trading session"):
        timing.session_close(cal, D(2024, 5, 27))


def test_features_at_a_cutoff_do_not_change_when_later_data_exists(env):
    """No look-ahead, shown on the data: the features of t from a snapshot that ends at t
    are identical to those from the snapshot that knows six more weeks."""
    cal = env.md.calendar
    for name in ("DIVI", "PLAIN", "HALT", "FAIL"):
        sid = env.world.sid(name)
        for t in (D(2024, 5, 13), D(2024, 5, 17), D(2024, 5, 22)):
            early_md = fx.service(env.session, env.world, knowledge=t)
            early = price_volume_features(early_md.predictive(sid, t), cal)
            late = price_volume_features(env.md.predictive(sid, t), cal)
            assert early.available_at == late.available_at, (name, t)
            for f in PRICE_VOLUME_FEATURES:
                assert early.values[f] == pytest.approx(late.values[f], rel=0, abs=0, nan_ok=True), (name, t, f)
            with pytest.raises(LookaheadError):
                early_md.predictive(sid, cal.next_session(t))


def test_a_view_without_a_bar_on_its_cutoff_yields_no_feature_from_a_stale_bar(env):
    fv = price_volume_features(env.md.predictive(env.world.sid("FAIL"), D(2024, 5, 28)), env.md.calendar)
    assert all(math.isnan(v) for v in fv.values.values()) and set(fv.available_at.values()) == {None}
    assert fv.window_start is None


def test_sec_filing_features_join_through_the_security_id_with_their_availability_times(env):
    cal, universe = env.md.calendar, PointInTimeUniverse(env.md, UNIVERSE)
    source = SecFilingSource(fx.filing_snapshots({fx.CIK["DIVI"]: 1.0, fx.CIK["PLAIN"]: 2.0}))
    names_ = ("DIVI", "PLAIN", "HALT")

    def features(t):
        views = [env.md.predictive(env.world.sid(n), t) for n in names_]
        ciks = {(v.security_id, t): universe.identity.issuer_cik(v.security_id, t)[0] for v in views}
        return dict(zip(names_, sec_filing_features(views, ciks, source, cal))), views, ciks

    # The latest filing was accepted on 05-20 at 17:00 ET, after the close.
    same_day, views, ciks = features(D(2024, 5, 20))
    next_day, _, _ = features(D(2024, 5, 21))
    accepted = fx.LAST_FILING_ACCEPTED.to_pydatetime()
    assert same_day["PLAIN"].available_at["accruals"] < accepted          # the filing before it
    assert next_day["PLAIN"].available_at["accruals"] == accepted
    assert math.isnan(same_day["PLAIN"].values["sue"]) and not math.isnan(next_day["PLAIN"].values["sue"])
    assert next_day["PLAIN"].values["days_since_earn"] == pytest.approx(16.5 / 24 * 252 / 365.25)   # 17:00 -> 09:30

    for t, result in ((D(2024, 5, 20), same_day), (D(2024, 5, 21), next_day)):
        for n in ("DIVI", "PLAIN"):
            fv = result[n]
            for f in SEC_FUNDAMENTAL_FEATURES:
                when, spec = fv.available_at[f], FEATURE_SPECS[f]
                assert (when is None) == math.isnan(fv.values[f]), (n, f)
                if when is None:
                    continue
                assert when.tzinfo is timezone.utc
                assert when <= timing.cutoff_time(cal, t, spec.cutoff), (n, f)
                if spec.cutoff == timing.CUTOFF_PRE_OPEN:
                    assert when <= timing.pre_open(t)
                else:                                      # valuation ratios use the signal day's raw close
                    assert when == timing.session_close(cal, t)
    # A security with no CIK mapped to its ID gets no SEC value; nothing is matched by name or ticker.
    assert ciks[(env.world.sid("HALT"), D(2024, 5, 20))] is None
    assert all(math.isnan(v) for v in same_day["HALT"].values.values())

    # Same numbers as the existing function on a hand-built CIK grid: the connection adds no logic.
    by_sid = {v.security_id: v for v in views}
    grid = pd.DataFrame([{"symbol": n, "cik": fx.CIK[n], "date": pd.Timestamp(D(2024, 5, 20)),
                          "raw_close": by_sid[env.world.sid(n)].bar(D(2024, 5, 20)).close}
                         for n in ("DIVI", "PLAIN")])
    direct = pf.fundamental_features(grid, source.filing_snapshots)
    for i, n in enumerate(("DIVI", "PLAIN")):
        for f in SEC_FUNDAMENTAL_FEATURES:
            assert same_day[n].values[f] == pytest.approx(float(direct[f].iloc[i]), nan_ok=True), (n, f)
    assert not math.isnan(same_day["DIVI"].values["ep"]) and not math.isnan(same_day["PLAIN"].values["accruals"])


def test_the_issuer_cik_of_a_security_is_resolved_as_known_on_the_signal_date(env):
    identity = PointInTimeUniverse(env.md, UNIVERSE).identity
    plain = env.world.sid("PLAIN")
    assert identity.issuer_cik(plain, D(2024, 5, 20)) == (fx.CIK["PLAIN"], "")
    assert identity.issuer_cik(plain, D(2023, 12, 19)) == (None, "no validated CIK known on the date")
    assert identity.issuer_cik(env.world.sid("HALT"), D(2024, 5, 20))[0] is None


def test_every_feature_states_its_availability_rule_and_cutoff():
    for name, spec in FEATURE_SPECS.items():
        assert spec.availability_rule and spec.version and spec.origin, name
        assert spec.cutoff in (timing.CUTOFF_SESSION_CLOSE, timing.CUTOFF_PRE_OPEN)
    assert {s.cutoff for s in feature_specs(list(PRICE_VOLUME_FEATURES))} == {timing.CUTOFF_SESSION_CLOSE}
    assert FEATURE_SPECS["accruals"].cutoff == timing.CUTOFF_PRE_OPEN
    assert FEATURE_SPECS["ep"].cutoff == timing.CUTOFF_SESSION_CLOSE and "raw close" in FEATURE_SPECS["ep"].availability_rule
    with pytest.raises(KeyError, match="unknown feature"):
        feature_specs(["close_tomorrow"])
