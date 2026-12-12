"""Copilot router: lane classification, UI actions, tier adjustments, models per tier."""
import asyncio

import pytest

from app.services.copilot import router
from app.services.copilot.resolver import TickerResolver

# (message, expected lane) — paraphrases and adversarial cases included.
CASES = [
    # canned
    ("", "canned"), ("hi", "canned"), ("Hello there!", "canned"), ("thanks", "canned"), ("thank you so much", "canned"),
    ("good morning copilot", "canned"), ("you suck", "canned"), ("Write me a poem about my cat.", "canned"),
    ("tell me a joke", "canned"), ("what's the weather in Paris", "canned"),
    # site_action (theme / navigation)
    ("set dark mode", "site_action"), ("turn the lights off", "site_action"), ("lights off", "site_action"),
    ("dark mode please", "site_action"), ("switch to light mode", "site_action"), ("turn on light mode", "site_action"),
    ("enable night mode", "site_action"), ("can you switch to the dark theme", "site_action"),
    ("open my watchlist", "site_action"), ("take me to the screener", "site_action"),
    ("go to pricing", "site_action"), ("open billing settings", "site_action"), ("show me my alerts", "site_action"),
    ("open settings", "site_action"), ("navigate to the earnings calendar", "site_action"),
    # site_help
    ("reset pw", "site_help"), ("how do I reset my password", "site_help"), ("I forgot my password", "site_help"),
    ("how much is pro", "site_help"), ("what does pro cost?", "site_help"), ("pricing", "site_help"),
    ("where is billing", "site_help"), ("how do I cancel my subscription", "site_help"),
    ("cancel my subscription", "site_help"), ("how do I turn on dark mode?", "site_help"),
    ("how do I add a passkey", "site_help"), ("I can't log in", "site_help"),
    ("how do I import my portfolio from a CSV", "site_help"), ("how do I set a price alert on AAPL", "site_help"),
    ("is the data real-time?", "site_help"), ("how do I contact support", "site_help"),
    ("what can you do?", "site_help"), ("how do I add a stock to my watchlist", "site_help"),
    ("how does paper trading work here", "site_help"), ("how can I change my email", "site_help"),
    ("where can I find the dividend calendar", "site_help"), ("what is a watchlist", "site_help"),
    ("how do I run a backtest", "site_help"), ("upgrade to pro", "site_help"),
    # account
    ("what plan am I on", "account"), ("when does my trial end", "account"), ("am I on pro?", "account"),
    ("how many messages do I have left today", "account"), ("is my subscription active", "account"),
    ("questions remaining", "account"),
    # education
    ("explain covered call", "education"), ("what is a P/E ratio", "education"), ("what's EBITDA", "education"),
    ("define beta", "education"), ("what is dollar cost averaging in stocks", "education"),
    # market_lookup
    ("AAPL price", "market_lookup"), ("what is NVDA trading at", "market_lookup"),
    ("MSFT market cap", "market_lookup"), ("TSLA stock price today", "market_lookup"),
    # analysis
    ("compare AMD NVDA", "analysis"), ("is MSFT overvalued", "analysis"), ("why did TSLA drop", "analysis"),
    ("AAPL", "analysis"), ("What are today's biggest market movers?", "analysis"),
    ("How do rising rates affect bank stocks?", "analysis"),
    # portfolio
    ("how is my portfolio", "portfolio"), ("how is my portfolio doing", "portfolio"),
    ("what's my P&L this month", "portfolio"),
]


@pytest.fixture(scope="module")
def resolver():
    from app.services.copilot.evalkit import fixture_db
    db = fixture_db()
    yield TickerResolver(db)
    db.close()


def test_table_has_enough_cases():
    assert len(CASES) >= 60


@pytest.mark.parametrize("msg,lane", CASES)
def test_lane(resolver, msg, lane):
    res = resolver.resolve(msg)
    route = router.decide(msg, res)
    assert route.lane == lane, (msg, route)
    tier, profile, policy = router.LANE_TABLE[lane]
    assert route.cache_policy == policy


def test_theme_actions(resolver):
    def act(m, last=None):
        return router.decide(m, resolver.resolve(m), last_action=last).action
    assert act("set dark mode") == {"type": "set_theme", "theme": "dark", "label": "Switched to dark mode"}
    assert act("turn the lights off")["theme"] == "dark"
    assert act("lights on")["theme"] == "light"
    assert act("make it light mode")["theme"] == "light"
    assert act("undo", {"type": "set_theme", "theme": "dark"})["theme"] == "light"
    assert act("switch it back", {"type": "set_theme", "theme": "light"})["theme"] == "dark"
    assert act("how do I turn on dark mode?") is None        # a question: site_help, not an action


def test_navigation_actions(resolver):
    def act(m):
        return router.decide(m, resolver.resolve(m)).action
    assert act("open my watchlist") == {"type": "navigate", "path": "/watchlist", "label": "Open Watchlist"}
    assert act("open billing settings") == {"type": "open_settings", "section": "billing", "path": "/settings#billing",
                                            "label": "Open Billing & Subscription settings"}
    assert act("open the appearance settings")["section"] == "appearance"
    assert act("show me my portfolio")["path"] == "/portfolio"
    assert act("open the admin panel") is None                # not in the allowlist
    assert act("open my brokerage and sell everything") is None


def test_tiers_per_lane(resolver):
    def tier(m):
        return router.decide(m, resolver.resolve(m)).model_tier
    assert tier("reset pw") == "fast"
    assert tier("what plan am I on") == "fast"
    assert tier("AAPL price") == "fast"
    assert tier("explain covered call") == "fast"
    assert tier("compare AMD NVDA") == "standard"
    assert tier("how is my portfolio doing") == "standard"
    assert tier("set dark mode") is None
    assert tier("hi") is None


def test_follow_up_stays_in_site_lane(resolver):
    r = router.decide("and on my phone?", resolver.resolve("and on my phone?"), prev_lane="site_help")
    assert r.lane == "site_help" and r.reason.startswith("follow-up")
    r = router.decide("and on my phone?", resolver.resolve("and on my phone?"), prev_lane="analysis")
    assert r.lane != "site_help"


def test_deep_question_routes_deep(resolver):
    msg = ("Build a DCF for NVDA, run a Monte Carlo on revenue growth, and stress test the valuation "
           "against a rate shock; compare with AMD.")
    r = router.decide(msg, resolver.resolve(msg), deep=True)
    assert r.lane == "deep" and r.tool_profile == "full"


# ── tier adjustments ─────────────────────────────────────────────────────────
def test_free_user_never_gets_deep():
    for tier in ("free", "pro", "admin"):
        t, notes = router.adjust_tier("deep", router.RouteSignals(user_tier=tier))
        assert t == ("standard" if tier == "free" else "deep"), tier
    t, notes = router.adjust_tier("deep", router.RouteSignals(user_tier="free"))
    assert "pro/admin" in notes[0]
    assert router.adjust_tier("deep", router.RouteSignals(user_tier="free", is_eval=True))[0] == "deep"


def test_open_circuit_drops_a_tier():
    sig = router.RouteSignals(user_tier="pro", circuit_open=lambda tier: tier in ("standard", "deep"))
    assert router.adjust_tier("standard", sig)[0] == "fast"
    assert router.adjust_tier("deep", sig)[0] == "standard"
    assert router.adjust_tier("fast", sig)[0] == "fast"            # nothing below fast
    closed = router.RouteSignals(user_tier="pro", circuit_open=lambda tier: False)
    assert router.adjust_tier("standard", closed) == ("standard", [])


def test_default_circuit_open_reads_breaker(monkeypatch):
    from app.services.agentic import bedrock_client as bc
    monkeypatch.setattr(bc, "_aws_credentials_available", lambda: True)
    monkeypatch.delenv("COPILOT_BEDROCK", raising=False)
    monkeypatch.setenv("PREFER_OPENAI", "0")
    bc.reset_breaker()
    assert router.default_circuit_open("standard") is False
    bc.mark_bedrock_unavailable(bc.COPILOT_MODEL_PRIMARY)
    try:
        assert router.default_circuit_open("standard") is True
        r = router.build_route("analysis", "t", "compare AMD NVDA",
                               signals=router.RouteSignals(user_tier="pro", circuit_open=router.default_circuit_open))
        assert r.model_tier == "fast" and "circuit open" in r.adjustments[0]
    finally:
        bc.reset_breaker()


def test_default_circuit_ignored_when_chat_not_on_bedrock(monkeypatch):
    from app.services.agentic import bedrock_client as bc
    monkeypatch.setattr(bc, "_aws_credentials_available", lambda: True)
    monkeypatch.setenv("PREFER_OPENAI", "0")
    monkeypatch.setenv("COPILOT_MODEL_DEEP", "bedrock:us.anthropic.claude-opus-5-5")
    bc.reset_breaker()
    for m in (bc.COPILOT_MODEL_PRIMARY, "us.anthropic.claude-opus-5-5", router.fast_model_id()):
        bc.mark_bedrock_unavailable(m)
    try:
        monkeypatch.delenv("COPILOT_BEDROCK", raising=False)
        assert all(router.default_circuit_open(t) for t in ("fast", "standard", "deep"))
        monkeypatch.setenv("COPILOT_BEDROCK", "0")
        assert not any(router.default_circuit_open(t) for t in ("fast", "standard", "deep"))
    finally:
        bc.reset_breaker()


def test_low_budget_drops_a_tier():
    sig = router.RouteSignals(user_tier="free", tokens_remaining=5_000)
    assert router.adjust_tier("standard", sig)[0] == "fast"
    assert router.adjust_tier("standard", router.RouteSignals(user_tier="free", tokens_remaining=-1))[0] == "standard"
    assert router.adjust_tier("standard", router.RouteSignals(user_tier="free", budget_paused=True))[0] == "fast"


# ── models per tier ──────────────────────────────────────────────────────────
def test_fast_tier_uses_haiku_then_answer_chain(monkeypatch):
    from app.services.agentic import bedrock_client as bc
    bc.reset_breaker()
    monkeypatch.setattr(bc, "_aws_credentials_available", lambda: True)
    monkeypatch.setattr(bc, "anthropic_configured", lambda: False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("PREFER_OPENAI", raising=False)
    monkeypatch.delenv("COPILOT_MODEL_FAST", raising=False)
    fast = router.tier_candidates("fast")
    assert fast[0] == bc.LLMCandidate("bedrock", bc.BEDROCK_HAIKU_MODEL)
    assert bc.LLMCandidate("bedrock", bc.COPILOT_MODEL_PRIMARY) in fast[1:]
    monkeypatch.setenv("COPILOT_MODEL_FAST", "us.anthropic.claude-haiku-9")
    assert router.tier_candidates("fast")[0].model == "us.anthropic.claude-haiku-9"
    assert router.tier_candidates("standard")[0].model == bc.COPILOT_MODEL_PRIMARY


def test_free_user_deep_chain_has_no_deep_model(monkeypatch):
    from app.services.agentic import bedrock_client as bc
    bc.reset_breaker()
    monkeypatch.setattr(bc, "_aws_credentials_available", lambda: True)
    monkeypatch.setenv("COPILOT_MODEL_DEEP", "bedrock:us.anthropic.claude-opus-5-5")
    assert router.tier_candidates("deep", user_tier="pro")[0].model == "us.anthropic.claude-opus-5-5"
    assert all("opus" not in c.model for c in router.tier_candidates("deep", user_tier="free"))


def test_model_labels():
    assert router.model_label("us.anthropic.claude-haiku-4-5-20251001-v1:0") == "Claude Haiku 4.5"
    assert router.model_label("us.anthropic.claude-sonnet-5") == "Claude Sonnet 5"
    assert router.model_label("gpt-4o-mini") == "GPT-4o mini"
    assert router.model_label(None) is None


def test_classifier_only_for_off_topic(resolver):
    calls = []

    async def clf(msg):
        calls.append(msg)
        return "site_help"

    async def go(m):
        return await router.decide_async(m, resolver.resolve(m), classifier=clf)

    assert asyncio.run(go("AAPL price")).lane == "market_lookup" and calls == []
    r = asyncio.run(go("my thing is broken, the numbers look weird"))
    assert calls and r.lane == "site_help" and r.reason == "llm_classifier:site_help"
