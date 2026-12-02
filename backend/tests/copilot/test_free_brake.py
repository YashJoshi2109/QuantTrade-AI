"""Brake on the cheaper free-user model, and the per-answer telemetry that feeds it."""
import asyncio
import json
import logging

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


def _feed_rates(bucket, n, fail_rate, error_rate=0.0):
    for i in range(n):
        if _spread(i, error_rate):
            fb.record(bucket, answered=False, postcheck_ok=None, error=True)
        else:
            fb.record(bucket, answered=True, postcheck_ok=not _spread(i, fail_rate), error=False)


# ── trips ───────────────────────────────────────────────────────────────────
def test_trips_on_postcheck_gap(caplog):
    _feed_rates(fb.CONTROL, 200, 0.02)
    with caplog.at_level(logging.WARNING, logger=fb.logger.name):
        _feed_rates(fb.FREE, 40, 0.12)                      # 12% vs 2%: a 10-point gap
    assert fb.is_open()
    assert "post-check" in fb.state()["reason"]
    assert sum("brake OPEN" in r.getMessage() for r in caplog.records) == 1      # one WARNING, not one per answer


def test_trips_on_error_rate():
    _feed_rates(fb.CONTROL, 100, 0.0)
    _feed_rates(fb.FREE, 40, 0.0, error_rate=0.15)
    assert fb.is_open() and "hard-error" in fb.state()["reason"]


def test_does_not_trip_under_the_minimum_sample():
    _feed_rates(fb.CONTROL, 200, 0.0)
    _feed_rates(fb.FREE, fb.MIN_SAMPLE - 1, 0.9, error_rate=0.0)
    assert not fb.is_open()
    fb.record(fb.FREE, answered=True, postcheck_ok=False, error=False)           # the 30th
    assert fb.is_open()


def test_does_not_trip_within_the_margin():
    _feed_rates(fb.CONTROL, 200, 0.04)
    _feed_rates(fb.FREE, 100, 0.08)                         # 4 points above: inside the 5-point margin
    assert not fb.is_open()


def test_error_rate_at_the_limit_does_not_trip():
    _feed_rates(fb.CONTROL, 100, 0.0)
    _feed_rates(fb.FREE, 40, 0.0, error_rate=0.10)           # exactly 10%: "exceeds" means strictly above
    assert not fb.is_open()


def test_control_is_paid_users_when_rollout_is_100(monkeypatch):
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    _feed_rates(fb.PAID, 100, 0.01)
    _feed_rates(fb.CONTROL, 100, 0.50)                      # must be ignored at rollout 100
    _feed_rates(fb.FREE, 40, 0.10)
    assert fb.is_open()


def test_small_control_sample_skips_the_gap_check_only():
    _feed_rates(fb.CONTROL, 10, 0.0)
    _feed_rates(fb.FREE, 40, 0.5)
    assert not fb.is_open()
    _feed_rates(fb.FREE, 40, 0.0, error_rate=1.0)            # the error-rate check does not need a control
    assert fb.is_open()


# ── cool-off ────────────────────────────────────────────────────────────────
def test_cooloff_then_fresh_window(monkeypatch):
    t = [1_000_000.0]
    monkeypatch.setattr(fb.time, "time", lambda: t[0])
    _feed_rates(fb.CONTROL, 100, 0.0)
    _feed_rates(fb.FREE, 40, 0.5)
    assert fb.is_open()
    t[0] += fb.COOLOFF_S - 1
    assert fb.is_open()
    t[0] += 2
    assert not fb.is_open()                                  # cool-off over
    assert fb.evaluate() is None                             # old bad events were dropped: needs fresh samples
    _feed_rates(fb.FREE, 40, 0.0)
    assert not fb.is_open()
    _feed_rates(fb.FREE, 40, 0.9)                            # bad again: trips again
    assert fb.is_open()


def test_old_events_age_out_of_the_window(monkeypatch):
    t = [2_000_000.0]
    monkeypatch.setattr(fb.time, "time", lambda: t[0])
    _feed_rates(fb.CONTROL, 100, 0.0)
    _feed_rates(fb.FREE, 29, 0.9)
    t[0] += fb.WINDOW_S + 5
    _feed_rates(fb.FREE, 29, 0.9)                            # 29 + 29 but only 29 inside the window
    assert not fb.is_open()


def test_routing_stops_while_open_and_resumes_after(monkeypatch):
    t = [3_000_000.0]
    monkeypatch.setattr(fb.time, "time", lambda: t[0])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    assert pr.decide("standard", user_tier="free", user_id=1).bucket == pr.FREE_MODEL
    _feed_rates(fb.FREE, 40, 0.0, error_rate=0.5)
    d = pr.decide("standard", user_tier="free", user_id=1)
    assert d.braked and d.bucket == pr.PAID_CHAIN_FREE_USER
    t[0] += fb.COOLOFF_S + 1
    assert pr.decide("standard", user_tier="free", user_id=1).bucket == pr.FREE_MODEL


# ── never blocks / never raises ─────────────────────────────────────────────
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
    assert fb.state()["open"] and fb.stats()[fb.FREE]["requests"] == 0     # window was reset by the trip
    fb.reset_for_tests()
    assert fb.is_open() is False


def test_record_with_a_broken_worker_pool_is_silent(monkeypatch):
    monkeypatch.setattr(fb, "_run", lambda fn: None)
    fb.record(fb.FREE, answered=True, postcheck_ok=True, error=False)     # no worker ran: nothing recorded, no raise
    assert fb.stats()[fb.FREE]["requests"] == 0
    fb.record("not-a-bucket", answered=True, postcheck_ok=True, error=False)


def test_is_open_is_in_process_and_defers_the_shared_read(monkeypatch):
    calls = []
    monkeypatch.setattr(fb, "_run", lambda fn: calls.append(fn))
    assert fb.is_open() is False
    assert len(calls) == 1                                    # the shared read is queued, not run inline
    assert fb.is_open() is False and len(calls) == 1          # and not repeated within REFRESH_S


def test_shared_redis_state_opens_the_brake_for_other_workers(monkeypatch):
    class R:
        def __init__(self):
            self.kv = {}

        def get(self, k):
            return self.kv.get(k)

    r = R()
    r.kv[fb._KEY_OPEN] = json.dumps({"until": fb.time.time() + 600, "reason": "other worker", "at": fb.time.time()})
    monkeypatch.setattr(fb, "_client", lambda: r)
    fb._refresh_from_shared()
    assert fb.is_open() and fb.state()["reason"] == "other worker"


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
    assert seen == [("free_model", {"answered": False, "postcheck_ok": True, "error": True})]


def test_engine_free_model_answer_is_counted_as_answered(monkeypatch):
    seen = []
    monkeypatch.setattr(fb, "record", lambda bucket, **kw: seen.append((bucket, kw)))
    case = next(c for c in evalkit.load_golden() if c["id"] == "Q03")
    models = {FREE: evalkit.ScriptedLLM(case["script"])}
    dec = pr.ChainDecision(_cands(FREE), pr.FREE_MODEL, free_model=FREE)
    _case, eng, out, events = _run_engine(monkeypatch, models, dec)
    assert eng.last_trace["fallback"] is False and events[-1]["fallback_used"] is False
    assert seen == [("free_model", {"answered": True, "postcheck_ok": True, "error": False})]


def test_engine_trace_log_line_carries_the_fields(monkeypatch, caplog):
    monkeypatch.setattr(pr, "free_model", lambda: "")        # brake recording off
    case = next(c for c in evalkit.load_golden() if c["id"] == "Q03")
    dec = pr.ChainDecision(_cands("claude-sonnet-5"), pr.PAID, reason="t")
    with caplog.at_level(logging.INFO, logger="copilot.trace"):
        _run_engine(monkeypatch, {"claude-sonnet-5": evalkit.ScriptedLLM(case["script"])}, dec,
                    user_tier="pro", user_id=2)
    line = next(r.getMessage() for r in caplog.records if r.name == "copilot.trace")
    data = json.loads(line)
    assert data["plan_bucket"] == "paid" and data["fallback"] is False and data["postcheck_ok"] is True


def test_route_event_columns_exist_and_migrate():
    from sqlalchemy import create_engine, inspect, text
    from app.models.copilot_route_event import CopilotRouteEvent, ensure_copilot_route_event_columns
    eng = create_engine("sqlite://")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE copilot_route_events (id INTEGER PRIMARY KEY, lane VARCHAR(32))"))
    assert ensure_copilot_route_event_columns(eng) == ["plan_bucket", "fallback_used"]
    assert ensure_copilot_route_event_columns(eng) == []                     # idempotent
    assert {"plan_bucket", "fallback_used"} <= {c["name"] for c in inspect(eng).get_columns("copilot_route_events")}
    assert {"plan_bucket", "fallback_used"} <= set(CopilotRouteEvent.__table__.columns.keys())
    assert ensure_copilot_route_event_columns(create_engine("sqlite://")) == []   # no table: nothing to do


def test_route_log_event_fields_for_unrouted_requests():
    from app.services.copilot import router
    ev = route_log.build_event(router.build_route("education", "t"), {"request_id": "r"}, model="m")
    assert ev["plan_bucket"] is None and ev["fallback_used"] is None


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
