"""The free-model brake: sample windows, the test, the confirmation, the staged cool-off, atomic trips across
workers, fail-safe when its state cannot be read, the operator reset, and a continuous-stream simulation of the
real evaluate / staging code."""
import json
import logging

import pytest

from app.services.copilot import free_brake as fb, plan_routing as pr
from .fake_redis import FakeRedis

FREE = "claude-haiku-5-5"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    clock = [1_700_000_000.0]

    def now():
        clock[0] += 0.001                      # strictly increasing: "fresh" events are those after a moment
        return clock[0]
    monkeypatch.setattr(fb.time, "time", now)
    fb.reset_for_tests()
    monkeypatch.setattr(fb, "_run", lambda fn: fn())
    monkeypatch.setattr(fb, "_client", lambda: None)
    monkeypatch.setenv("COPILOT_FREE_MODEL", FREE)
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "25")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setattr(fb, "_clock", clock, raising=False)
    yield clock
    fb.reset_for_tests()


def _spread(i, rate):
    return int((i + 1) * rate + 1e-9) > int(i * rate + 1e-9)


def feed(bucket, n, fail_rate=0.0, error_rate=0.0, truncated_rate=0.0, applicable=True):
    for i in range(n):
        if _spread(i, error_rate):
            fb.record(bucket, answered=False, postcheck_ok=None, error=True)
        elif _spread(i, truncated_rate):
            fb.record(bucket, answered=True, postcheck_ok=True, error=False, truncated=True)
        else:
            fb.record(bucket, answered=True, postcheck_ok=None if not applicable else not _spread(i, fail_rate),
                      error=False, applicable=applicable)


def trip_it(control_rate=0.02, free_rate=0.6):
    feed(fb.CONTROL, 300, control_rate)
    feed(fb.FREE, 120, free_rate)
    assert fb.state()["cooling_off"]


# ── the condition and its confirmation ──────────────────────────────────────
def test_a_15_point_gap_trips_after_a_confirmation_and_logs_one_warning(caplog):
    feed(fb.CONTROL, 300, 0.05)
    with caplog.at_level(logging.WARNING, logger=fb.logger.name):
        feed(fb.FREE, 40, 0.25)
        assert not fb.is_open() and fb.state()["confirming"]          # first look only starts a confirmation
        feed(fb.FREE, 40, 0.25)
    assert fb.is_open() and fb.state()["cooling_off"]
    assert "confirmed on a fresh sample" in fb.state()["reason"] and "z=" in fb.state()["reason"]
    assert sum("brake OPEN" in r.getMessage() for r in caplog.records) == 1


def test_a_condition_that_fails_on_the_fresh_sample_never_trips():
    feed(fb.CONTROL, 300, 0.05)
    feed(fb.FREE, 40, 0.30)
    assert fb.state()["confirming"]
    feed(fb.FREE, 60, 0.02)                                            # the fresh answers are clean
    assert not fb.is_open() and not fb.state()["confirming"]


def test_a_confirmation_expires():
    feed(fb.CONTROL, 300, 0.05)
    feed(fb.FREE, 40, 0.30)
    assert fb.state()["confirming"]
    fb._clock[0] += fb.CONFIRM_TIMEOUT_S + 10
    feed(fb.FREE, 5, 0.0)
    assert not fb.state()["confirming"] and not fb.is_open()


def test_hard_errors_trip():
    feed(fb.CONTROL, 300, 0.10)
    feed(fb.FREE, 90, 0.0, error_rate=0.20)
    assert fb.is_open() and "hard-error" in fb.state()["reason"]


def test_error_rate_at_the_limit_does_not_trip():
    feed(fb.CONTROL, 300, 0.10)
    feed(fb.FREE, 100, 0.0, error_rate=0.10)
    assert not fb.is_open()


def test_minimum_sample():
    feed(fb.CONTROL, 300, 0.0)
    feed(fb.FREE, fb.MIN_SAMPLE - 1, 0.9)
    assert not fb.state()["confirming"]
    feed(fb.FREE, 1, 0.9)
    assert fb.state()["confirming"]


def test_a_gap_under_the_margin_or_not_significant_does_not_trip():
    feed(fb.CONTROL, 300, 0.04)
    feed(fb.FREE, 200, 0.08)
    assert not fb.is_open() and not fb.state()["confirming"]


def test_one_sided_z():
    assert fb.one_sided_z(10, 100, 10, 100) == 0.0
    assert fb.one_sided_z(20, 100, 10, 100) > 1.9 and fb.one_sided_z(5, 100, 10, 100) < 0
    assert fb.one_sided_z(0, 0, 1, 10) is None


def test_the_sample_is_the_most_recent_answers_not_all_of_them():
    feed(fb.CONTROL, 300, 0.02)
    feed(fb.FREE, 29, 1.0)                                             # 29 terrible answers: under the minimum
    feed(fb.FREE, 70, 0.02)                                            # then a long healthy stretch pushes them out
    assert not fb.is_open() and not fb.state()["confirming"]
    assert fb.stats()[fb.FREE]["requests"] == fb.FREE_WINDOW_N


def test_low_volume_still_fills_a_window_across_days():
    feed(fb.CONTROL, 300, 0.02)
    for _ in range(35):
        fb._clock[0] += 4 * 3600                                       # about 6 free answers a day for six days
        fb.record(fb.FREE, answered=True, postcheck_ok=False, error=False)
    assert fb.state()["confirming"] or fb.state()["cooling_off"]


def test_small_control_falls_back_to_the_absolute_floor_and_says_so():
    feed(fb.CONTROL, 10, 0.0)
    feed(fb.FREE, 80, 0.10)                                            # 90% pass: above the 85% floor
    assert not fb.is_open() and fb.state()["relative_skipped"] == "relative check skipped: control n=10"
    feed(fb.FREE, 120, 0.30)
    assert fb.is_open() and "absolute floor" in fb.state()["reason"] and "control n=10" in fb.state()["reason"]


def test_rollout_100_uses_the_stored_pre_rollout_baseline(monkeypatch):
    feed(fb.CONTROL, 120, 0.05)                                        # recorded while the rollout is 25
    b = fb.baseline()
    assert b and b["n"] >= fb.MIN_CONTROL_SAMPLE and 0.03 < b["fail_rate"] < 0.07 and b["at"]
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    feed(fb.PAID, 300, 0.5)                                            # paid users are not the control
    feed(fb.FREE, 120, 0.20)
    assert fb.is_open() and "vs control 5" in fb.state()["reason"]


def test_rollout_100_without_a_baseline_uses_the_floor_only(monkeypatch):
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    feed(fb.FREE, 60, 0.10)
    assert not fb.is_open() and "no stored pre-rollout baseline" in fb.state()["relative_skipped"]
    feed(fb.FREE, 120, 0.40)
    assert fb.is_open() and "absolute floor" in fb.state()["reason"]


def test_truncated_and_empty_answers_trip_but_a_correct_refusal_never_reaches_it():
    feed(fb.CONTROL, 300, 0.02)
    feed(fb.FREE, 120, 0.02, truncated_rate=0.25)
    assert fb.is_open() and fb.stats()[fb.FREE]["truncated"] == 0     # the window restarted on the trip
    fb.reset_for_tests()
    feed(fb.CONTROL, 300, 0.02)
    feed(fb.FREE, 120, 0.02)                                           # canned refusals are never recorded: nothing to see
    assert not fb.is_open()


def test_post_check_not_applicable_is_excluded_from_the_denominator():
    feed(fb.CONTROL, 300, 0.10)
    feed(fb.FREE, 80, 0.0, applicable=False)
    assert not fb.is_open() and fb.stats()[fb.FREE]["counted"] == 0
    feed(fb.FREE, 120, 0.0, error_rate=0.5, applicable=False)          # a site-help ERROR still counts
    assert fb.is_open()


# ── staged cool-off ─────────────────────────────────────────────────────────
def test_cooloff_grows_and_then_stays_off():
    for stage, secs in enumerate(fb.COOLOFF_STAGES_S, start=1):
        trip_it()
        st = fb.state()
        assert st["cooling_off"] and st["stage"] == stage and st["trips"] == stage and abs(st["seconds_left"] - secs) <= 5
        fb._clock[0] += secs - 5
        assert fb.is_open()
        fb._clock[0] += 10
        assert not fb.is_open()
    trip_it()
    st = fb.state()
    assert st["permanent"] and st["stage"] == 4 and st["until"] is None
    fb._clock[0] += 30 * 86400
    assert fb.is_open()
    uid = next(i for i in range(1000) if pr.in_rollout(pr.assignment_key(i, None), 25))
    pr_state = pr.decide("standard", user_tier="free", user_id=uid)
    assert pr_state.braked and pr_state.bucket == pr.PAID_CHAIN_FREE_USER


def test_a_permanent_hold_lifts_when_the_settings_change(monkeypatch):
    for _ in range(4):
        trip_it()
        fb._clock[0] += fb.COOLOFF_STAGES_S[-1] + 10 if not fb.state()["permanent"] else 0
    assert fb.state()["permanent"]
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "5")
    assert not fb.is_open() and not fb.state()["permanent"]


def test_trip_count_resets_after_a_healthy_day():
    trip_it()
    fb._clock[0] += fb.COOLOFF_STAGES_S[0] + fb.HEALTHY_RESET_S + 10
    trip_it()
    assert fb.state()["trips"] == 1


def test_in_flight_events_after_a_trip_are_ignored():
    trip_it()
    feed(fb.FREE, 20, 0.6)
    assert fb.stats()[fb.FREE]["requests"] == 0


def test_routing_stops_while_open_and_resumes_after():
    monkey = pytest.MonkeyPatch()
    monkey.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    try:
        assert pr.decide("standard", user_tier="free", user_id=1).bucket == pr.FREE_MODEL
        feed(fb.FREE, 120, 0.0, error_rate=0.5)
        d = pr.decide("standard", user_tier="free", user_id=1)
        assert d.braked and d.bucket == pr.PAID_CHAIN_FREE_USER
        fb._clock[0] += fb.COOLOFF_STAGES_S[0] + 5
        assert pr.decide("standard", user_tier="free", user_id=1).bucket == pr.FREE_MODEL
    finally:
        monkey.undo()


# ── fail safe, persistence, atomic trips, operator reset ────────────────────
def test_unreadable_state_routes_to_todays_chain_and_says_so(monkeypatch):
    fb.reset_for_tests(readable=False)
    assert fb.is_open() is True
    st = fb.state()
    assert st["available"] is False and st["open"] is True and st["cooling_off"] is False
    assert st["reason"] == "brake state unavailable" and st["stage_known"] is False
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    d = pr.decide("standard", user_tier="free", user_id=1)
    assert d.braked and d.bucket == pr.PAID_CHAIN_FREE_USER


def test_a_successful_read_makes_the_state_available(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(fb, "_client", lambda: r)
    fb.reset_for_tests(readable=False)
    assert fb.is_open() is True
    fb._refresh_from_shared()
    assert fb.is_open() is False and fb.state()["available"] is True


def test_state_not_read_for_a_long_time_is_unavailable_again(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(fb, "_client", lambda: r)
    fb.reset_for_tests(readable=False)
    fb._refresh_from_shared()
    assert fb.is_open() is False
    fb._clock[0] += fb.SHARED_STALE_S + 5
    assert fb.is_open() is True


def test_a_permanent_off_survives_a_restart_and_a_restart_during_an_outage(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(fb, "_client", lambda: r)
    for _ in range(4):
        trip_it()
        if not fb.state()["permanent"]:
            fb._clock[0] += fb.COOLOFF_STAGES_S[-1] + 5
    assert fb.state()["permanent"]
    fb.reset_for_tests(readable=False)                                 # restart, Redis up
    fb._refresh_from_shared()
    st = fb.state()
    assert st["permanent"] and st["stage"] == 4 and st["available"] and fb.is_open()
    fb.reset_for_tests(readable=False)                                 # restart during an outage
    monkeypatch.setattr(fb, "_client", lambda: None)
    assert fb.is_open() is True                                        # never silently re-enabled
    assert fb.state()["available"] is False


def test_two_workers_tripping_together_advance_one_stage(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(fb, "_client", lambda: r)
    now = fb.time.time()
    # worker B trips between worker A's read and A's write: A must see "already open" and not advance a second stage
    r.on_get = lambda: fb._shared_trip("worker B", now + 0.5)
    got = fb._shared_trip("worker A", now)
    assert got is not None
    state, advanced = got
    assert advanced is False and state["trips"] == 1 and state["reason"] == "worker B"
    assert json.loads(r.kv[fb._KEY_STATE])["trips"] == 1


def test_sequential_trips_in_two_processes_do_not_double_count(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(fb, "_client", lambda: r)
    now = fb.time.time()
    a = fb._shared_trip("A", now)
    b = fb._shared_trip("B", now + 1)                                  # B arrives while A's cool-off runs
    assert a[1] is True and b[1] is False and b[0]["trips"] == 1


def test_operator_reset_clears_a_permanent_hold(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(fb, "_client", lambda: r)
    for _ in range(4):
        trip_it()
        if not fb.state()["permanent"]:
            fb._clock[0] += fb.COOLOFF_STAGES_S[-1] + 5
    assert fb.state()["permanent"]
    st = fb.operator_reset()
    assert not st["permanent"] and not st["cooling_off"] and st["trips"] == 0 and not fb.is_open()
    assert json.loads(r.kv[fb._KEY_STATE])["trips"] == 0
    fb.reset_for_tests(readable=False)
    fb._refresh_from_shared()
    assert not fb.is_open()                                            # the reset persisted


# ── never raises / never blocks ─────────────────────────────────────────────
class _DeadRedis:
    def __getattr__(self, name):
        def boom(*a, **k):
            raise ConnectionError("redis down")
        return boom


def test_redis_down_never_raises_or_blocks(monkeypatch):
    monkeypatch.setattr(fb, "_client", lambda: _DeadRedis())
    trip_it()                                                          # in-process fallback still trips
    assert fb.state()["cooling_off"]
    fb.reset_for_tests()
    assert fb.is_open() is False


def test_record_with_a_broken_worker_pool_is_silent(monkeypatch):
    monkeypatch.setattr(fb, "_run", lambda fn: None)
    fb.record(fb.FREE, answered=True, postcheck_ok=True, error=False)
    assert fb.stats()[fb.FREE]["requests"] == 0
    fb.record("not-a-bucket", answered=True, postcheck_ok=True, error=False)


def test_is_open_is_in_process_and_defers_the_shared_read(monkeypatch):
    calls = []
    monkeypatch.setattr(fb, "_run", lambda fn: calls.append(fn))
    fb.is_open()
    assert len(calls) == 1
    fb.is_open()
    assert len(calls) == 1


# ── the continuous-stream simulation (the real evaluate / staging code) ─────
# Equal true failure rates over 7 days of continuous looking, three volumes (free-model answers a day / rollout):
# 20/5%, 100/25%, 500/100% (stored baseline).  The full 400-week table is in docs/copilot-plan-tiers.md
# (python tests/copilot/brake_sim.py 400); this test re-runs a smaller sample and asserts the named bounds.
P_PERMANENT_MAX = 0.01            # permanent off within a week at equal rates
P_ANY_TRIP_MAX = 0.12             # any false trip within a week at equal rates (a 30-minute pause), small-sample bound


def test_equal_rates_do_not_reach_permanent_off_within_a_week():
    from . import brake_sim
    rows = brake_sim.table(60, cells=[(100, 25), (500, 100)], rates=(0.03, 0.20))
    assert max(r["p_permanent"] for r in rows) <= P_PERMANENT_MAX, rows
    assert max(r["p_any_trip"] for r in rows) <= P_ANY_TRIP_MAX, rows


def test_a_real_gap_is_caught_within_the_week():
    from . import brake_sim
    for gap, floor in ((0.15, 0.8), (0.20, 0.8)):
        rows = brake_sim.detection(20, gap)
        assert [r["p_trip_in_week"] for r in rows if r["free_per_day"] >= 100] == [1.0, 1.0]
        assert rows[0]["p_trip_in_week"] >= (0.5 if gap >= 0.20 else 0.3)       # 20 answers a day: slow by nature


# ── the durable hold marker (admin_audit_log) ───────────────────────────────
@pytest.fixture
def audit_db(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.db import database
    from app.models.admin import AdminAuditLog
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    AdminAuditLog.__table__.create(eng)
    factory = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", factory)
    return factory


def _go_permanent():
    for _ in range(4):
        trip_it()
        if not fb.state()["permanent"]:
            fb._clock[0] += fb.COOLOFF_STAGES_S[-1] + 5
    assert fb.state()["permanent"]


def test_a_missing_state_key_after_a_permanent_off_restores_the_hold(monkeypatch, audit_db):
    from app.models.admin import AdminAuditLog
    r = FakeRedis()
    monkeypatch.setattr(fb, "_client", lambda: r)
    _go_permanent()
    s = audit_db()
    assert s.query(AdminAuditLog).filter(AdminAuditLog.action == fb.HELD_ACTION).count() == 1   # written once, at the 4th trip
    s.close()
    r.kv.pop(fb._KEY_STATE)                                            # the key is lost (flush, eviction, new Redis)
    fb.reset_for_tests(readable=False)                                 # and the process restarts
    fb._refresh_from_shared()
    st = fb.state()
    assert st["permanent"] and st["available"] and fb.is_open() and st["stage"] == 4
    assert json.loads(r.kv[fb._KEY_STATE])["permanent"] is True       # written back


def test_a_later_reset_ends_the_hold_so_a_missing_key_reads_armed(monkeypatch, audit_db):
    from app.models.admin import AdminAuditLog
    r = FakeRedis()
    monkeypatch.setattr(fb, "_client", lambda: r)
    _go_permanent()
    s = audit_db()
    s.add(AdminAuditLog(actor_user_id=1, action=fb.RESET_ACTION, reason="operator"))
    s.commit()
    s.close()
    r.kv.pop(fb._KEY_STATE)
    fb.reset_for_tests(readable=False)
    fb._refresh_from_shared()
    assert not fb.state()["permanent"] and not fb.is_open()


def test_a_fresh_install_with_no_marker_is_armed_and_the_marker_is_never_read_on_the_request_path(monkeypatch, audit_db):
    r = FakeRedis()
    monkeypatch.setattr(fb, "_client", lambda: r)
    fb.reset_for_tests(readable=False)
    fb._refresh_from_shared()
    assert not fb.state()["permanent"] and not fb.is_open()
    calls = []
    monkeypatch.setattr(fb, "_restore_from_marker", lambda: calls.append(1) or False)
    monkeypatch.setattr(fb, "_run", lambda fn: None)                   # no worker: only the request-path call remains
    for _ in range(5):
        fb.is_open()
        fb.state()
    assert calls == []                                                 # is_open / state never touch the database


def test_an_unreadable_marker_never_releases_a_hold(monkeypatch):
    from app.db import database

    def boom():
        raise ConnectionError("db down")
    r = FakeRedis()
    monkeypatch.setattr(fb, "_client", lambda: r)
    monkeypatch.setattr(database, "SessionLocal", boom)
    fb.reset_for_tests(readable=False)
    fb._refresh_from_shared()                                          # swallowed: falls to armed only because nothing says held
    assert fb.state()["permanent"] is False


# ── operator reset must not claim success when Redis cannot be written ───────
def test_operator_reset_raises_and_changes_nothing_when_redis_fails(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(fb, "_client", lambda: r)
    _go_permanent()

    def fail(*a, **k):
        raise ConnectionError("redis down")
    monkeypatch.setattr(r, "set", fail)
    with pytest.raises(fb.BrakeStoreError):
        fb.operator_reset()
    assert fb.state()["permanent"] and fb.is_open()                    # still held
    monkeypatch.setattr(fb, "_client", lambda: None)
    with pytest.raises(fb.BrakeStoreError):
        fb.operator_reset()


# ── baseline age and size ───────────────────────────────────────────────────
def test_a_stale_or_small_baseline_means_the_floor_only_and_the_card_says_so(monkeypatch):
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    now = fb.time.time()
    fb._baseline.update({"fail_rate": 0.02, "n": 300, "at": now - fb.BASELINE_MAX_AGE_S - 86400})     # 31 days old
    feed(fb.FREE, 60, 0.10)
    st = fb.state()
    assert st["baseline_stale"] and "baseline stale" in st["relative_skipped"] and not fb.is_open()
    feed(fb.FREE, 120, 0.40)                                           # below the floor: trips by the floor alone
    assert fb.is_open() and "absolute floor" in fb.state()["reason"]
    fb.reset_for_tests()
    fb._baseline.update({"fail_rate": 0.02, "n": fb.BASELINE_MIN_N - 1, "at": fb.time.time()})        # too few answers
    feed(fb.FREE, 60, 0.10)
    assert fb.state()["baseline_stale"] and "baseline stale" in fb.state()["relative_skipped"]
    fb.reset_for_tests()
    fb._baseline.update({"fail_rate": 0.02, "n": 300, "at": fb.time.time() - 29 * 86400})             # 29 days: fresh
    feed(fb.FREE, 60, 0.30)
    assert not fb.state()["baseline_stale"] and fb.state()["relative_skipped"] is None and (fb.state()["confirming"] or fb.state()["cooling_off"])


def test_a_baseline_is_only_stored_with_enough_answers(monkeypatch):
    feed(fb.CONTROL, 90, 0.05)
    assert fb.baseline() is None
    feed(fb.CONTROL, 30, 0.05)
    b = fb.baseline()
    assert b and b["n"] >= fb.BASELINE_MIN_N and b["at"] > 0


def test_every_threshold_counts_the_same_answers():
    """30 site-help answers that did not fail are `requests` but not `counted`: neither the first look nor the
    confirmation may act on them, and they cannot disagree."""
    feed(fb.CONTROL, 300, 0.05)
    feed(fb.FREE, 40, 0.0, applicable=False)
    assert fb.stats()[fb.FREE]["requests"] >= 30 and fb.stats()[fb.FREE]["counted"] == 0
    assert not fb.state()["confirming"] and not fb.is_open()
    feed(fb.FREE, 29, 0.9)                                              # 29 counted bad answers: still under the minimum
    assert not fb.state()["confirming"]
    feed(fb.FREE, 1, 0.9)
    assert fb.state()["confirming"]
    feed(fb.FREE, 40, 0.0, applicable=False)                            # a confirmation of site-help noise never confirms
    assert fb.state()["confirming"] and not fb.is_open()
    feed(fb.FREE, 40, 0.9)
    assert fb.is_open()
