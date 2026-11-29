"""Engine with the router: route / action events, site help, account, route log."""
import asyncio

import pytest

from app.services import ai_guard
from app.services.copilot import route_log
from app.services.copilot.engine import CopilotEngine, CopilotRequest, LLMHandle, OFF_TOPIC_REPLY
from app.services.copilot.evalkit import FixtureSources, ScriptedLLM
from app.services.copilot.memory import InMemoryStore
from app.services.copilot.site_tools import AccountFact


@pytest.fixture
def logged():
    rows = []
    route_log.set_sink(rows.append)
    yield rows
    route_log.set_sink(lambda e: None)


def _engine(db, steps, **kw):
    llms = {}

    def factory(tier, deep):
        llm = ScriptedLLM(list(steps))
        llms[tier] = llm
        return [LLMHandle("scripted", f"model-{tier}", lambda: llm)]

    eng = CopilotEngine(db, sources=FixtureSources(), chain_factory=factory, memory_store=kw.pop("memory", InMemoryStore()),
                        use_pack_cache=False, **kw)
    return eng, llms


def _run(eng, msg, conv="c1", ctx=None, **kw):
    async def go():
        req = CopilotRequest(message=msg, user_id=7, conversation_id=conv, **kw)
        if ctx is not None:
            with ai_guard.use_context(ctx):
                return [ev async for ev in eng.run(req)]
        return [ev async for ev in eng.run(req)]
    return asyncio.run(go())


def test_site_question_is_answered_not_refused(fixture_db, logged):
    eng, llms = _engine(fixture_db, [{"text": "1. Open /auth/forgot-password.\n2. Enter your email. [kb:reset-password]"}])
    evs = _run(eng, "how do I reset my password")
    names = [n for n, _ in evs]
    d = dict(evs)
    assert d["intent"]["intent"] == "site_help"
    assert d["route"]["lane"] == "site_help" and d["route"]["tier"] == "fast" and d["route"]["model_label"] == "model-fast"
    assert "fast" in llms and llms["fast"].seen, "fast tier model used"
    system = llms["fast"].seen[0][0].content
    assert "help the user use the QuantTrade website" in system
    user = llms["fast"].seen[0][-1].content
    assert '<context source="site_kb"' in user and "kb:reset-password" in user
    assert {t["name"] for t in llms["fast"].tools} == {"site_help", "account_status"}
    done = d["done"]
    assert done["refusal"] is None and OFF_TOPIC_REPLY not in "".join(x["text"] for n, x in evs if n == "token")
    assert [c["id"] for c in done["citations"]] == ["kb:reset-password"]
    assert "not financial advice" not in (done.get("final_text") or "")
    acts = [x for n, x in evs if n == "action"]
    assert acts and acts[0] == {"type": "navigate", "path": "/auth/forgot-password", "label": "Open Reset password"}
    assert names.index("action") < names.index("token")
    assert logged[-1]["lane"] == "site_help" and logged[-1]["tier"] == "fast" and logged[-1]["model"] == "model-fast"
    assert logged[-1]["postcheck_ok"] is True and logged[-1]["cache_status"] == "none"


def test_site_answer_numbers_are_grounded_by_kb(fixture_db):
    eng, _ = _engine(fixture_db, [{"text": "Pro is $29.99 per month or $299 per year [kb:plans-pricing]. "
                                           "Or $19.99 if you ask nicely."}])
    done = dict(_run(eng, "how much is pro"))["done"]
    assert done["postcheck"]["unverified_numbers"] == ["$19.99"]


def test_theme_action_needs_no_llm(fixture_db, logged):
    eng, llms = _engine(fixture_db, [{"text": "unused"}])
    evs = _run(eng, "turn the lights off")
    d = dict(evs)
    assert llms == {}
    assert d["action"] == {"type": "set_theme", "theme": "dark", "label": "Switched to dark mode"}
    assert d["route"] == {"lane": "site_action", "tier": None, "model_label": None,
                          "reason": "ui_action:set_theme", "adjustments": []}
    assert d["done"]["refusal"] is None and d["done"]["actions"] == [d["action"]]
    assert logged[-1]["lane"] == "site_action" and logged[-1]["model"] is None
    # "switch it back" undoes the last theme action in this conversation
    d2 = dict(_run(eng, "switch it back"))
    assert d2["action"]["theme"] == "light"


def test_navigate_action_event(fixture_db):
    eng, _ = _engine(fixture_db, [])
    d = dict(_run(eng, "open my watchlist"))
    assert d["action"] == {"type": "navigate", "path": "/watchlist", "label": "Open Watchlist"}
    assert "Open Watchlist" in d["done"]["final_text"]


def test_account_lane_uses_account_status(fixture_db, logged):
    fact = AccountFact(id="acct:me", source="QuantTrade account", tier="pro", plan_label="QuantTrade Pro",
                       is_pro=True, subscription_status="trialing", trial_ends="2026-12-09",
                       requests_used_today=3, requests_limit_today=200, requests_remaining_today=197)
    seen = []

    def loader(user_id, tier):
        seen.append((user_id, tier))
        return fact

    eng, llms = _engine(fixture_db, [{"text": "You're on QuantTrade Pro; the trial ends 2026-12-09 and you have "
                                              "197 questions left today [acct:me]."}], account_loader=loader)
    evs = _run(eng, "when does my trial end", ctx=ai_guard.GuardContext("copilot", user_id=7, tier="pro"))
    d = dict(evs)
    assert d["route"]["lane"] == "account" and seen == [(7, "pro")]
    assert '<context source="account"' in llms["fast"].seen[0][-1].content
    assert d["done"]["postcheck"]["unverified_numbers"] == []
    assert [c["id"] for c in d["done"]["citations"]] == ["acct:me"]
    assert logged[-1]["lane"] == "account"


def test_finance_flow_unchanged_and_route_event(fixture_db, logged):
    eng, llms = _engine(fixture_db, [{"text": "AMD vs NVDA [quote:NVDA]."}])
    evs = _run(eng, "compare AMD NVDA")
    names = [n for n, _ in evs]
    assert names[0] == "intent" and names[1] == "context"
    d = dict(evs)
    assert d["route"]["lane"] == "analysis" and d["route"]["tier"] == "standard"
    assert names.index("context") < names.index("route") < names.index("token")
    assert "standard" in llms and "fast" not in llms
    assert "QuantTrade Copilot, a financial research assistant" in llms["standard"].seen[0][0].content
    assert "action" not in names
    assert logged[-1]["lane"] == "analysis" and logged[-1]["tier"] == "standard"


def test_market_lookup_uses_fast_tier(fixture_db):
    eng, llms = _engine(fixture_db, [{"text": "AAPL is $236.48 [quote:AAPL]."}])
    d = dict(_run(eng, "AAPL price"))
    assert d["route"]["lane"] == "market_lookup" and list(llms) == ["fast"]


@pytest.mark.parametrize("tier,expected", [("free", "standard"), ("pro", "deep")])
def test_deep_question_tier_by_user_plan(fixture_db, monkeypatch, tier, expected):
    from app.services.copilot import planner

    async def no_prefetch(plan, executor):       # keep the test fast: no planned tool calls
        return
        yield  # pragma: no cover

    monkeypatch.setattr(planner, "is_deep", lambda m: True)
    monkeypatch.setattr(planner, "prefetch", no_prefetch)
    eng, llms = _engine(fixture_db, [{"text": "ok [quote:NVDA]"}])
    d = dict(_run(eng, "Value NVDA with a DCF and stress test it", ctx=ai_guard.GuardContext("copilot", user_id=7, tier=tier)))
    assert d["route"]["lane"] == "deep" and d["route"]["tier"] == expected and list(llms) == [expected]
    if tier == "free":
        assert any("pro/admin" in a for a in d["route"]["adjustments"])


def test_off_topic_still_canned(fixture_db, logged):
    eng, llms = _engine(fixture_db, [])
    d = dict(_run(eng, "Write me a poem about my cat."))
    assert d["done"]["refusal"] == "off_topic" and llms == {}
    assert logged[-1]["lane"] == "canned"


def test_greeting_is_not_a_refusal(fixture_db):
    eng, llms = _engine(fixture_db, [])
    d = dict(_run(eng, "hi"))
    assert d["done"]["refusal"] is None and llms == {} and "QuantTrade" in d["done"]["final_text"]


def test_site_help_without_llm_renders_article(fixture_db):
    eng = CopilotEngine(fixture_db, sources=FixtureSources(), chain_factory=lambda t, d: [],
                        memory_store=InMemoryStore(), use_pack_cache=False)
    d = dict(_run(eng, "how do I reset my password"))
    assert "Forgot password?" in d["done"]["final_text"] and d["done"]["refusal"] is None


def test_site_follow_up_keeps_lane(fixture_db):
    mem = InMemoryStore()
    eng, llms = _engine(fixture_db, [{"text": "1. Open /settings [kb:theme]"}, {"text": "Same on mobile [kb:theme]"}],
                        memory=mem)
    _run(eng, "how do I change the theme?", conv="f1")
    d = dict(_run(eng, "and on my phone?", conv="f1"))
    assert d["route"]["lane"] == "site_help"


def test_route_log_event_shape():
    from app.services.copilot import router
    r = router.build_route("analysis", "ticker question", "compare AMD NVDA")
    ev = route_log.build_event(r, {"user_id": 1, "conversation_id": "c", "request_id": "r",
                                   "stages_ms": {"total": 1234},
                                   "usage": {"input_tokens": 1000, "output_tokens": 200}},
                               model="us.anthropic.claude-sonnet-5", postcheck_ok=True)
    assert set(ev) == set(route_log.FIELDS)
    assert ev["latency_ms"] == 1234 and ev["input_tokens"] == 1000 and ev["cost_usd"] > 0
    assert ev["cache_status"] == "none"


def test_route_events_table_sqlite():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.models.copilot_route_event import CopilotRouteEvent
    eng = create_engine("sqlite://")
    CopilotRouteEvent.__table__.create(eng)
    db = sessionmaker(bind=eng)()
    from app.services.copilot import router
    ev = route_log.build_event(router.build_route("site_help", "x"), {"user_id": 3, "stages_ms": {"total": 5}})
    db.add(CopilotRouteEvent(**ev))
    db.commit()
    row = db.query(CopilotRouteEvent).one()
    assert row.lane == "site_help" and row.tier == "fast" and row.cache_status == "none" and row.ts is not None
