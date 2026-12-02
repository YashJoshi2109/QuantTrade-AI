"""Brake on the cheaper free-user model, and the per-answer telemetry that feeds it."""
import asyncio
import json
import logging
import random

import pytest

from app.services import ai_guard
from app.services.copilot import evalkit, free_brake as fb, plan_routing as pr, route_log
from app.services.copilot.engine import CopilotEngine, CopilotRequest, LLMHandle

FREE = "claude-haiku-5-5"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    fb.reset_for_tests()
    monkeypatch.setattr(fb, "_run", lambda fn: fn())          # no worker thread: deterministic
    monkeypatch.setattr(fb, "_client", lambda: None)          # in-process fallback unless a test says otherwise
    monkeypatch.setenv("COPILOT_FREE_MODEL", FREE)
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "25")
    yield
    fb.reset_for_tests()


def _spread(i, rate):
    """True for ``rate`` of the indices, evenly spread (a burst of failures at the front would trip early)."""
    return int((i + 1) * rate + 1e-9) > int(i * rate + 1e-9)


def _feed_rates(bucket, n, fail_rate, error_rate=0.0, truncated_rate=0.0, applicable=True):
    for i in range(n):
        if _spread(i, error_rate):
            fb.record(bucket, answered=False, postcheck_ok=None, error=True)
        elif _spread(i, truncated_rate):
            fb.record(bucket, answered=True, postcheck_ok=True, error=False, truncated=True)
        else:
            fb.record(bucket, answered=True, postcheck_ok=None if not applicable else not _spread(i, fail_rate),
                      error=False, applicable=applicable)


class FakeRedis:
    """Just enough Redis for the brake: string keys and sorted sets."""
    def __init__(self):
        self.kv, self.z = {}, {}

    def get(self, k):
        return self.kv.get(k)

    def set(self, k, v, **kw):
        self.kv[k] = v
        return True

    def delete(self, k):
        self.kv.pop(k, None)
        self.z.pop(k, None)

    def zadd(self, k, m):
        self.z.setdefault(k, {}).update(m)

    def zrangebyscore(self, k, lo, hi):
        return [m for m, sc in self.z.get(k, {}).items() if sc >= lo]

    def zremrangebyscore(self, k, lo, hi):
        self.z[k] = {m: sc for m, sc in self.z.get(k, {}).items() if not lo <= sc <= hi}

    def expire(self, *a):
        pass


# ── trips ───────────────────────────────────────────────────────────────────
def test_a_15_point_gap_trips(caplog):
    _feed_rates(fb.CONTROL, 200, 0.05)
    with caplog.at_level(logging.WARNING, logger=fb.logger.name):
        _feed_rates(fb.FREE, 60, 0.20)
    assert fb.is_open()
    assert "free-model failure rate" in fb.state()["reason"] and "z=" in fb.state()["reason"]
    assert sum("brake OPEN" in r.getMessage() for r in caplog.records) == 1      # one WARNING, not one per answer


def test_trips_on_error_rate():
    _feed_rates(fb.CONTROL, 100, 0.0)
    _feed_rates(fb.FREE, 40, 0.0, error_rate=0.15)
    assert fb.is_open() and "hard-error" in fb.state()["reason"]


def test_error_rate_at_the_limit_does_not_trip():
    _feed_rates(fb.CONTROL, 100, 0.10)
    _feed_rates(fb.FREE, 40, 0.0, error_rate=0.10)
    assert not fb.is_open()


def test_does_not_trip_under_the_minimum_sample():
    _feed_rates(fb.CONTROL, 200, 0.0)
    _feed_rates(fb.FREE, fb.MIN_SAMPLE - 1, 0.9)
    assert not fb.is_open()
    fb.record(fb.FREE, answered=True, postcheck_ok=False, error=False)
    assert fb.is_open()


def test_an_insignificant_or_small_gap_does_not_trip():
    _feed_rates(fb.CONTROL, 200, 0.04)
    _feed_rates(fb.FREE, 60, 0.08)                         # 4 points: under the margin
    assert not fb.is_open()


def test_one_sided_z():
    assert fb.one_sided_z(10, 100, 10, 100) == 0.0
    assert fb.one_sided_z(20, 100, 10, 100) > 1.9
    assert fb.one_sided_z(5, 100, 10, 100) < 0
    assert fb.one_sided_z(0, 0, 1, 10) is None


def _simulate(trials, n_free, n_control, p_free, p_control, seed):
    rng = random.Random(seed)
    trips = 0
    for _ in range(trials):
        fb.reset_for_tests()
        for _i in range(n_control):
            fb.record(fb.CONTROL, answered=True, postcheck_ok=rng.random() > p_control, error=False)
        for _i in range(n_free):
            fb.record(fb.FREE, answered=True, postcheck_ok=rng.random() > p_free, error=False)
        trips += fb.is_open()
    return trips / trials


@pytest.mark.parametrize("p", [0.03, 0.10, 0.20])
def test_equal_true_rates_rarely_trip(p):
    """Seeded simulation, evaluated after EVERY free event from n=30 to 60 (many looks), control n=40-200."""
    rate = max(_simulate(300, 60, 200, p, p, seed=7), _simulate(300, 60, 40, p, p, seed=8))
    assert rate <= 0.04, f"false-trip rate {rate:.3f} at equal true failure rate {p}"


def test_a_real_15_point_gap_almost_always_trips():
    assert _simulate(200, 60, 200, 0.25, 0.10, seed=3) >= 0.65     # measured power ~0.76 within one 60-answer window


def test_a_20_point_gap_with_a_small_control_still_trips_by_the_floor():
    assert _simulate(100, 60, 20, 0.30, 0.10, seed=5) >= 0.9


def test_small_control_falls_back_to_the_absolute_floor_and_says_so():
    _feed_rates(fb.CONTROL, 10, 0.0)
    _feed_rates(fb.FREE, 40, 0.10)                         # 90% pass: above the 85% floor, relative check skipped
    assert not fb.is_open()
    assert fb.state()["relative_skipped"] == "relative check skipped: control n=10"
    _feed_rates(fb.FREE, 40, 0.30)                         # now below the floor
    assert fb.is_open() and "absolute floor" in fb.state()["reason"] and "control n=10" in fb.state()["reason"]


def test_rollout_100_uses_the_stored_pre_rollout_baseline(monkeypatch):
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "25")
    _feed_rates(fb.CONTROL, 120, 0.05)                      # recorded while the rollout is below 100
    b = fb.baseline()
    assert b and b["n"] >= fb.MIN_CONTROL_SAMPLE and 0.03 < b["fail_rate"] < 0.07 and b["at"]
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    _feed_rates(fb.PAID, 300, 0.5)                          # paid users must NOT be the control
    _feed_rates(fb.FREE, 60, 0.20)
    assert fb.is_open() and "vs control 5" in fb.state()["reason"]


def test_rollout_100_without_a_baseline_uses_the_floor_only(monkeypatch):
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    _feed_rates(fb.FREE, 40, 0.10)
    assert not fb.is_open() and "no stored pre-rollout baseline" in fb.state()["relative_skipped"]
    _feed_rates(fb.FREE, 40, 0.40)
    assert fb.is_open() and "absolute floor" in fb.state()["reason"]


def test_truncated_and_empty_answers_trip():
    _feed_rates(fb.CONTROL, 200, 0.02)
    _feed_rates(fb.FREE, 60, 0.02, truncated_rate=0.25)
    assert fb.is_open()


def test_post_check_not_applicable_is_excluded_from_the_denominator():
    _feed_rates(fb.CONTROL, 200, 0.10)
    _feed_rates(fb.FREE, 60, 0.0, applicable=False)          # site help: nothing counted at all
    assert not fb.is_open() and fb.stats()[fb.FREE]["counted"] == 0
    for _ in range(40):                                       # ...but a site-help ERROR is still a failure
        fb.record(fb.FREE, answered=False, postcheck_ok=None, error=True, applicable=False)
    assert fb.is_open()


# ── cool-off stages ─────────────────────────────────────────────────────────
def test_cooloff_grows_and_then_stays_off(monkeypatch):
    t = [1_000_000.0]
    monkeypatch.setattr(fb.time, "time", lambda: t[0])
    expected = [1800, 7200, 21600]
    for stage, secs in enumerate(expected, start=1):
        _feed_rates(fb.CONTROL, 100, 0.0)
        _feed_rates(fb.FREE, 40, 0.6)
        st = fb.state()
        assert st["open"] and st["stage"] == stage and st["trips"] == stage
        assert abs(st["seconds_left"] - secs) <= 1
        t[0] += secs - 1
        assert fb.is_open()
        t[0] += 2
        assert not fb.is_open()                                # trial period: evaluated again on fresh answers
    _feed_rates(fb.CONTROL, 100, 0.0)
    _feed_rates(fb.FREE, 40, 0.6)                              # fourth trip
    st = fb.state()
    assert st["open"] and st["permanent"] and st["stage"] == 4 and st["until"] is None
    t[0] += 10 * 86400
    assert fb.is_open()                                        # stays off until an operator changes the settings
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "5")      # operator re-enables (settings changed, redeployed)
    assert not fb.is_open() and not fb.state()["permanent"]


def test_trip_count_resets_after_a_healthy_day(monkeypatch):
    t = [2_000_000.0]
    monkeypatch.setattr(fb.time, "time", lambda: t[0])
    _feed_rates(fb.CONTROL, 100, 0.0)
    _feed_rates(fb.FREE, 40, 0.6)
    assert fb.state()["trips"] == 1
    t[0] += 1800 + fb.HEALTHY_RESET_S + 5
    fb.evaluate()
    assert fb.state()["trips"] == 0


def test_in_flight_events_after_a_trip_are_ignored(monkeypatch):
    t = [3_000_000.0]
    monkeypatch.setattr(fb.time, "time", lambda: t[0])
    _feed_rates(fb.CONTROL, 100, 0.0)
    _feed_rates(fb.FREE, 40, 0.6)
    _feed_rates(fb.FREE, 20, 0.6)
    assert fb.stats()[fb.FREE]["requests"] == 0


def test_old_events_age_out_of_the_window(monkeypatch):
    t = [2_500_000.0]
    monkeypatch.setattr(fb.time, "time", lambda: t[0])
    _feed_rates(fb.CONTROL, 100, 0.0)
    _feed_rates(fb.FREE, 29, 0.9)
    t[0] += fb.WINDOW_S + 5
    _feed_rates(fb.FREE, 29, 0.9)
    assert not fb.is_open()


def test_routing_stops_while_open_and_resumes_after(monkeypatch):
    t = [4_000_000.0]
    monkeypatch.setattr(fb.time, "time", lambda: t[0])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    assert pr.decide("standard", user_tier="free", user_id=1).bucket == pr.FREE_MODEL
    _feed_rates(fb.FREE, 40, 0.0, error_rate=0.5)
    d = pr.decide("standard", user_tier="free", user_id=1)
    assert d.braked and d.bucket == pr.PAID_CHAIN_FREE_USER
    t[0] += fb.COOLOFF_STAGES_S[0] + 1
    assert pr.decide("standard", user_tier="free", user_id=1).bucket == pr.FREE_MODEL


# ── restart persistence ─────────────────────────────────────────────────────
def test_trip_state_survives_a_restart(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(fb, "_client", lambda: r)
    _feed_rates(fb.CONTROL, 100, 0.0)
    _feed_rates(fb.FREE, 40, 0.6)
    assert fb.state()["open"] and fb.state()["trips"] == 1
    fb.reset_for_tests()                                       # the process restarts; Redis keeps the state
    assert fb.state()["open"] is False                         # before the first shared read
    fb._refresh_from_shared()
    st = fb.state()
    assert st["open"] and st["trips"] == 1 and st["stage"] == 1 and st["stage_known"] is True and st["seconds_left"] > 1700


def test_restart_with_redis_down_starts_closed_and_says_the_stage_is_unknown(monkeypatch):
    monkeypatch.setattr(fb, "_client", lambda: None)
    fb.reset_for_tests()
    assert fb.is_open() is False
    st = fb.state()
    assert st["stage_known"] is False and st["open"] is False


# ── never raises / never blocks ─────────────────────────────────────────────
class _DeadRedis:
    def __getattr__(self, name):
        def boom(*a, **k):
            raise ConnectionError("redis down")
        return boom


def test_redis_down_never_raises_or_blocks(monkeypatch):
    monkeypatch.setattr(fb, "_client", lambda: _DeadRedis())
    _feed_rates(fb.CONTROL, 100, 0.0)
    _feed_rates(fb.FREE, 40, 0.5)                           # in-process fallback still trips
    assert fb.is_open()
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
    assert fb.is_open() is False
    assert len(calls) == 1
    assert fb.is_open() is False and len(calls) == 1


# ── telemetry: engine writes plan bucket / fallback / post-check per answer ──
def _run_engine(monkeypatch, models, decision, user_tier="free", user_id=7):
    """One golden question through the real engine on the DEFAULT chain path (plan_routing.decide ->
    default_llm_chain); ``models`` is {model id: scripted LLM}, ``decision`` what routing returns."""
    from app.services.agentic import bedrock_client as bc
    from app.services.copilot.memory import InMemoryStore
    case = next(c for c in evalkit.load_golden() if c["id"] == "Q03")
    events = []
    route_log.set_sink(events.append)
    monkeypatch.setattr(pr, "decide", lambda *a, **k: decision)
    monkeypatch.setattr(bc, "build_copilot_llm", lambda cand, max_tokens=None, deep=False: models[cand.model])

    async def go():
        ai_guard.set_context(ai_guard.GuardContext(feature="copilot", user_id=user_id, tier=user_tier))
        eng = CopilotEngine(evalkit.fixture_db(), sources=evalkit.FixtureSources(),
                            memory_store=InMemoryStore(), use_pack_cache=False)
        out = [ev async for ev in eng.run(CopilotRequest(message=case["question"], user_id=user_id))]
        return eng, out
    eng, out = asyncio.run(go())
    return case, eng, out, events


def _cands(*models):
    from app.services.agentic import bedrock_client as bc
    return [bc.LLMCandidate("anthropic", m) for m in models]


def test_engine_records_plan_bucket_and_fallback(monkeypatch):
    """A free-model answer that failed over: bucket, answered_by, fallback and post-check land on the
    trace and the route event, and the brake sees a hard error (a failover)."""
    seen = []
    monkeypatch.setattr(fb, "record", lambda bucket, **kw: seen.append((bucket, kw)))
    case = next(c for c in evalkit.load_golden() if c["id"] == "Q03")
    models = {FREE: evalkit.ScriptedLLM([], fail_first=True), "claude-sonnet-5": evalkit.ScriptedLLM(case["script"])}
    dec = pr.ChainDecision(_cands(FREE, "claude-sonnet-5"), pr.FREE_MODEL, free_model=FREE)
    _case, eng, out, events = _run_engine(monkeypatch, models, dec)
    tr = eng.last_trace
    assert tr["plan_bucket"] == "free_model" and tr["chain_head"] == FREE and tr["free_model"] == FREE
    assert tr["answered_by"] == "claude-sonnet-5" and tr["fallback"] is True and tr["postcheck_ok"] is True
    ev = events[-1]
    assert ev["plan_bucket"] == "free_model" and ev["fallback_used"] is True and ev["model"] == "claude-sonnet-5"
    assert ev["postcheck_ok"] is True
    assert seen == [("free_model", {"answered": False, "postcheck_ok": True, "error": True,
                                    "truncated": False, "applicable": True})]


def test_engine_free_model_answer_is_counted_as_answered(monkeypatch):
    seen = []
    monkeypatch.setattr(fb, "record", lambda bucket, **kw: seen.append((bucket, kw)))
    case = next(c for c in evalkit.load_golden() if c["id"] == "Q03")
    models = {FREE: evalkit.ScriptedLLM(case["script"])}
    dec = pr.ChainDecision(_cands(FREE), pr.FREE_MODEL, free_model=FREE)
    _case, eng, out, events = _run_engine(monkeypatch, models, dec)
    assert eng.last_trace["fallback"] is False and events[-1]["fallback_used"] is False
    assert seen == [("free_model", {"answered": True, "postcheck_ok": True, "error": False,
                                    "truncated": False, "applicable": True})]


def test_engine_trace_log_line_carries_the_fields_when_on(monkeypatch, caplog):
    case = next(c for c in evalkit.load_golden() if c["id"] == "Q03")
    dec = pr.ChainDecision(_cands("claude-sonnet-5"), pr.PAID, reason="t")
    with caplog.at_level(logging.INFO, logger="copilot.trace"):
        _run_engine(monkeypatch, {"claude-sonnet-5": evalkit.ScriptedLLM(case["script"])}, dec,
                    user_tier="pro", user_id=2)
    data = json.loads(next(r.getMessage() for r in caplog.records if r.name == "copilot.trace"))
    assert data["plan_bucket"] == "paid" and data["fallback"] is False and data["postcheck_ok"] is True
    assert data["truncated"] is False


def test_feature_off_writes_nothing_new(monkeypatch, caplog):
    """COPILOT_FREE_MODEL unset: no new trace fields, no plan keys in the route event, no brake recording."""
    monkeypatch.delenv("COPILOT_FREE_MODEL", raising=False)
    seen = []
    monkeypatch.setattr(fb, "record", lambda *a, **k: seen.append(1))
    case = next(c for c in evalkit.load_golden() if c["id"] == "Q03")
    dec = pr.ChainDecision(_cands("claude-sonnet-5"), pr.PAID, reason="t")
    with caplog.at_level(logging.INFO, logger="copilot.trace"):
        _case, eng, out, events = _run_engine(monkeypatch, {"claude-sonnet-5": evalkit.ScriptedLLM(case["script"])},
                                              dec, user_tier="pro", user_id=2)
    data = json.loads(next(r.getMessage() for r in caplog.records if r.name == "copilot.trace"))
    for k in ("plan_bucket", "free_model", "free_brake_open", "chain_head", "answered_by", "fallback", "truncated",
              "postcheck_ok"):
        assert k not in data, k
    assert seen == []
    assert set(events[-1]) == set(route_log.FIELDS)          # exactly the columns main writes


def test_empty_answer_is_recorded_as_truncated(monkeypatch):
    seen = []
    monkeypatch.setattr(fb, "record", lambda bucket, **kw: seen.append((bucket, kw)))
    models = {FREE: evalkit.ScriptedLLM([{"text": ""}])}
    dec = pr.ChainDecision(_cands(FREE), pr.FREE_MODEL, free_model=FREE)
    _case, eng, out, events = _run_engine(monkeypatch, models, dec)
    assert eng.last_trace["truncated"] is True and events[-1]["truncated"] is True
    assert seen[0][1]["truncated"] is True


def test_answer_cut_by_the_token_cap_is_recorded_as_truncated(monkeypatch):
    from langchain_core.messages import AIMessageChunk

    class Cut(evalkit.ScriptedLLM):
        async def astream(self, messages, **kw):
            yield AIMessageChunk(content="Apple traded at $236.48 [quote:AAPL] and the")
            yield AIMessageChunk(content="", response_metadata={"stop_reason": "max_tokens"})
    dec = pr.ChainDecision(_cands(FREE), pr.FREE_MODEL, free_model=FREE)
    _case, eng, out, events = _run_engine(monkeypatch, {FREE: Cut([])}, dec)
    assert eng.last_trace["truncated"] is True and events[-1]["truncated"] is True


def test_routing_exception_falls_back_to_todays_chain(monkeypatch, caplog):
    from app.services.agentic import bedrock_client as bc
    from app.services.copilot.memory import InMemoryStore
    case = next(c for c in evalkit.load_golden() if c["id"] == "Q03")
    monkeypatch.setattr(pr, "decide", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setenv("COPILOT_BEDROCK", "0")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setattr(bc, "build_copilot_llm", lambda cand, max_tokens=None, deep=False: evalkit.ScriptedLLM(case["script"]))

    async def go():
        ai_guard.set_context(ai_guard.GuardContext(feature="copilot", user_id=3, tier="free"))
        eng = CopilotEngine(evalkit.fixture_db(), sources=evalkit.FixtureSources(), memory_store=InMemoryStore(),
                            use_pack_cache=False)
        return [e async for e in eng.run(CopilotRequest(message=case["question"], user_id=3))], eng
    evs, eng = asyncio.run(go())
    assert any(n == "done" for n, _ in evs) and not any(n == "error" for n, _ in evs)
    assert not eng.last_trace.get("plan_bucket")


def test_route_event_sink_survives_a_table_without_the_new_columns(monkeypatch, caplog):
    """The startup hook failed / has not run: the event is written without the plan columns, once warned."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.db import database
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with eng.begin() as c:
        c.execute(text("CREATE TABLE copilot_route_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
                       "user_id INTEGER, conversation_id VARCHAR(64), request_id VARCHAR(64), lane VARCHAR(32) NOT NULL, "
                       "tier VARCHAR(16), model VARCHAR(120), provider VARCHAR(32), reason VARCHAR(200), latency_ms INTEGER, "
                       "input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, cost_usd FLOAT, "
                       "postcheck_ok BOOLEAN, cache_status VARCHAR(16) NOT NULL DEFAULT 'none', refusal VARCHAR(32), error VARCHAR(64))"))
    factory = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(route_log, "_warned_missing_columns", False)
    monkeypatch.setattr(route_log, "_pool", type("P", (), {"submit": staticmethod(lambda fn: fn())})())
    ev = {"user_id": 5, "conversation_id": "c", "request_id": "r", "lane": "analysis", "tier": "standard", "model": "m",
          "provider": "anthropic", "reason": "x", "latency_ms": 5, "input_tokens": 1, "output_tokens": 1, "cost_usd": 0.1,
          "postcheck_ok": True, "cache_status": "none", "refusal": None, "error": None,
          "plan_bucket": "free_model", "fallback_used": False, "truncated": False}
    with caplog.at_level(logging.WARNING, logger=route_log.logger.name):
        route_log._default_sink(dict(ev))
        route_log._default_sink(dict(ev))
    with eng.begin() as c:
        n = c.execute(text("SELECT COUNT(*) FROM copilot_route_events")).scalar()
    assert n == 2                                                           # never lost
    assert sum("has no plan_bucket" in r.getMessage() for r in caplog.records) == 1     # one WARNING per process


def test_route_event_columns_exist_and_migrate():
    from sqlalchemy import create_engine, inspect, text
    from app.models.copilot_route_event import CopilotRouteEvent, ensure_copilot_route_event_columns
    eng = create_engine("sqlite://")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE copilot_route_events (id INTEGER PRIMARY KEY, lane VARCHAR(32))"))
    assert ensure_copilot_route_event_columns(eng) == ["plan_bucket", "fallback_used", "truncated"]
    assert ensure_copilot_route_event_columns(eng) == []                     # idempotent
    assert {"plan_bucket", "fallback_used", "truncated"} <= {c["name"] for c in inspect(eng).get_columns("copilot_route_events")}
    assert {"plan_bucket", "fallback_used", "truncated"} <= set(CopilotRouteEvent.__table__.columns.keys())
    assert ensure_copilot_route_event_columns(create_engine("sqlite://")) == []   # no table: nothing to do


def test_route_log_event_fields_for_unrouted_requests():
    from app.services.copilot import router
    ev = route_log.build_event(router.build_route("education", "t"), {"request_id": "r"}, model="m")
    assert "plan_bucket" not in ev and "fallback_used" not in ev and "truncated" not in ev


def test_real_selection_path_only_the_model_client_is_faked(monkeypatch):
    """Real plan_routing.decide -> real router.tier_candidates -> real copilot_llm_candidates -> default_llm_chain;
    only build_copilot_llm (the provider client) is replaced."""
    from app.services.agentic import bedrock_client as bc
    from app.services.copilot.memory import InMemoryStore
    monkeypatch.setenv("COPILOT_BEDROCK", "0")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    monkeypatch.setattr(fb, "record", lambda *a, **k: None)
    case = next(c for c in evalkit.load_golden() if c["id"] == "Q03")
    built = []

    def fake_build(cand, max_tokens=None, deep=False):
        built.append(cand.model)
        return evalkit.ScriptedLLM(case["script"])
    monkeypatch.setattr(bc, "build_copilot_llm", fake_build)

    def go(tier, uid):
        async def _r():
            ai_guard.set_context(ai_guard.GuardContext(feature="copilot", user_id=uid, tier=tier))
            eng = CopilotEngine(evalkit.fixture_db(), sources=evalkit.FixtureSources(),
                                memory_store=InMemoryStore(), use_pack_cache=False)
            _ = [e async for e in eng.run(CopilotRequest(message=case["question"], user_id=uid))]
            return eng.last_trace
        return asyncio.run(_r())

    free = go("free", 11)
    assert built[0] == FREE and free["plan_bucket"] == "free_model" and free["model"] == FREE
    built.clear()
    pro = go("pro", 12)
    assert built[0] == bc.COPILOT_MODEL_ANTHROPIC and pro["plan_bucket"] == "paid"
