"""Brake on the cheaper free-user model, and the per-answer telemetry that feeds it."""
import asyncio
import contextlib
import json
import logging

import pytest

from app.services import ai_guard
from app.services.copilot import evalkit, free_brake as fb, plan_routing as pr, route_log
from app.services.copilot.engine import CopilotEngine, CopilotRequest, LLMHandle

FREE = "claude-haiku-5-5"


@contextlib.contextmanager
def _trace_capture(caplog):
    """The trace logger owns its handler and does not propagate (app.logging_setup), so caplog's
    root handler never sees it. Attach caplog's handler to the trace logger itself."""
    lg = logging.getLogger("copilot.trace")
    lg.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger="copilot.trace"):
            yield
    finally:
        lg.removeHandler(caplog.handler)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    fb.reset_for_tests()
    monkeypatch.setattr(fb, "_run", lambda fn: fn())          # no worker thread: deterministic
    monkeypatch.setattr(fb, "_client", lambda: None)          # in-process fallback unless a test says otherwise
    monkeypatch.setenv("COPILOT_FREE_MODEL", FREE)
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "25")
    yield
    fb.reset_for_tests()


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
    monkeypatch.setattr(bc, "build_copilot_llm", lambda cand, max_tokens=None, deep=False, **kw: models[cand.model])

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
    with _trace_capture(caplog):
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
    with _trace_capture(caplog):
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
    monkeypatch.setattr(bc, "build_copilot_llm", lambda cand, max_tokens=None, deep=False, **kw: evalkit.ScriptedLLM(case["script"]))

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

    def fake_build(cand, max_tokens=None, deep=False, **kw):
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


# ── the real PostgreSQL error shape (no database needed) ────────────────────
def _pg_undefined_column():
    import psycopg.errors as pgerr
    from sqlalchemy.exc import ProgrammingError
    orig = pgerr.UndefinedColumn('column "plan_bucket" of relation "copilot_route_events" does not exist')
    return ProgrammingError("INSERT INTO copilot_route_events (...) VALUES (...)", {}, orig)


def test_postgres_undefined_column_is_recognised_by_class_and_sqlstate_first():
    exc = _pg_undefined_column()
    assert type(exc.orig).__name__ == "UndefinedColumn" and exc.orig.sqlstate == "42703"
    assert route_log._missing_plan_column(exc) is True

    class Bare(Exception):                                   # SQLSTATE alone, message says nothing useful
        sqlstate = "42703"
    assert route_log._missing_plan_column(Bare("boom")) is True

    class Pg2Style(Exception):                               # psycopg2 exposes pgcode
        pgcode = "42703"
    assert route_log._missing_plan_column(Pg2Style("boom")) is True


def test_other_database_errors_are_not_mistaken_for_missing_columns():
    import psycopg.errors as pgerr
    from sqlalchemy.exc import OperationalError, ProgrammingError
    assert route_log._missing_plan_column(ProgrammingError("x", {}, pgerr.UndefinedTable("relation does not exist"))) is False
    assert route_log._missing_plan_column(OperationalError("x", {}, pgerr.OperationalError("connection refused"))) is False
    assert route_log._missing_plan_column(RuntimeError("plan_bucket is None")) is False


def test_the_sink_retries_once_without_the_plan_fields_on_a_postgres_undefined_column(monkeypatch, caplog):
    from app.db import database
    inserts = []

    class Sess:
        def execute(self, stmt):
            cols = sorted(stmt.compile().params)
            inserts.append(cols)
            if "plan_bucket" in cols:
                raise _pg_undefined_column()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass
    monkeypatch.setattr(database, "SessionLocal", lambda: Sess())
    monkeypatch.setattr(route_log, "_warned_missing_columns", False)
    monkeypatch.setattr(route_log, "_pool", type("P", (), {"submit": staticmethod(lambda fn: fn())})())
    ev = {"lane": "analysis", "input_tokens": 1, "output_tokens": 1, "cache_status": "none",
          "plan_bucket": "free_model", "fallback_used": False, "truncated": False}
    with caplog.at_level(logging.WARNING, logger=route_log.logger.name):
        route_log._default_sink(dict(ev))
        route_log._default_sink(dict(ev))
    assert len(inserts) == 4                                          # each event: one failed insert, one retry
    assert "plan_bucket" in inserts[0] and all("plan_bucket" not in c and "truncated" not in c for c in inserts[1::2])
    assert sum("has no" in r.getMessage() for r in caplog.records) == 1
