"""resolve_tier returns "unknown" when a plan lookup fails.  Every consumer treats it as "free" EXCEPT plan-aware
model routing, which keeps today's chain, so a paying user is never sent to the free-user model by a billing blip."""
import logging

import pytest

from app.api import ai_quota
from app.models.user import User
from app.services import ai_guard
from app.services.agentic import bedrock_client as bc
from app.services.copilot import plan_routing as pr, router


@pytest.fixture(autouse=True)
def _fresh_warning_state():
    ai_quota._warned.clear()
    yield
    ai_quota._warned.clear()


@pytest.fixture
def subscriber(monkeypatch):
    monkeypatch.setattr(ai_quota, "is_admin_user", lambda u: False)
    from app.services import account_controls
    monkeypatch.setattr(account_controls, "get_controls", lambda db, uid: None)
    return User(id=77, email="paying@example.test", username="p", is_verified=True)


def test_billing_failure_returns_unknown_and_logs_the_exception_class(subscriber, monkeypatch, caplog):
    from app.services import billing_service

    def boom(db, uid):
        raise TimeoutError("db blip")
    monkeypatch.setattr(billing_service, "is_premium", boom)
    with caplog.at_level(logging.WARNING, logger=ai_quota.logger.name):
        assert ai_quota.resolve_tier(None, subscriber) == "unknown"
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(msgs) == 1 and "TimeoutError" in msgs[0] and "billing" in msgs[0]


def test_controls_failure_returns_unknown(subscriber, monkeypatch, caplog):
    from app.services import account_controls

    def boom(db, uid):
        raise RuntimeError("controls blip")
    monkeypatch.setattr(account_controls, "get_controls", boom)
    with caplog.at_level(logging.WARNING, logger=ai_quota.logger.name):
        assert ai_quota.resolve_tier(None, subscriber) == "unknown"
    assert any("RuntimeError" in r.getMessage() for r in caplog.records)


def test_healthy_lookups_are_unchanged(subscriber, monkeypatch):
    from app.services import billing_service
    monkeypatch.setattr(billing_service, "is_premium", lambda db, uid: True)
    assert ai_quota.resolve_tier(None, subscriber) == "pro"
    monkeypatch.setattr(billing_service, "is_premium", lambda db, uid: False)
    assert ai_quota.resolve_tier(None, subscriber) == "free"


# ── consumers: unknown == free ──────────────────────────────────────────────
def test_quotas_and_limits_are_the_free_ones():
    assert ai_guard.tier_limits("unknown") == ai_guard.tier_limits("free") != ai_guard.tier_limits("pro")
    ctx_u = ai_guard.GuardContext(feature="copilot", user_id=1, tier="unknown")
    ctx_f = ai_guard.GuardContext(feature="copilot", user_id=1, tier="free")
    assert ai_guard.limits_for(ctx_u) == ai_guard.limits_for(ctx_f)
    assert ai_guard.feature_limit("nl_screener", "unknown", {"free": 5, "pro": 50}) == 5


def test_usage_summary_and_errors_say_free():
    u = ai_guard.usage_summary(1, "unknown")
    assert u["tier"] == "free" and u["requests_limit"] == ai_guard.usage_summary(1, "free")["requests_limit"]
    assert "unknown" not in ai_guard._user_error("req_day", "unknown", 20).detail


def test_deep_tier_follows_the_free_rule(monkeypatch):
    monkeypatch.delenv("COPILOT_DEEP_MODEL_TIERS", raising=False)
    assert bc._deep_model_allowed("unknown", False) is False and bc._deep_model_allowed("free", False) is False
    monkeypatch.setenv("COPILOT_DEEP_MODEL_TIERS", "free,pro,admin")
    assert bc._deep_model_allowed("unknown", False) is True and bc._deep_model_allowed("free", False) is True
    tier, _ = router.adjust_tier("deep", router.RouteSignals(user_tier="unknown"))
    assert tier == "deep"                                   # same as free when free is allowed


def test_rerank_follows_the_free_rule(monkeypatch):
    from app.services.copilot import retrieval
    monkeypatch.setenv("COPILOT_RERANK", "haiku")
    seen = {}
    for tiers in ("free,pro,admin", "pro,admin"):
        monkeypatch.setenv("COPILOT_RERANK_TIERS", tiers)
        out = []
        for tier in ("unknown", "free"):
            with ai_guard.use_context(ai_guard.GuardContext(feature="copilot", user_id=1, tier=tier)):
                out.append(retrieval.effective_rerank_mode())
        assert out[0] == out[1], (tiers, out)
        seen[tiers] = out[0]
    assert seen["free,pro,admin"] != seen["pro,admin"]       # the check is not vacuous: the list changes the answer


def test_account_fact_says_free_for_an_unknown_plan():
    from app.services.copilot import site_tools
    fact = site_tools.load_account(None, 1, "unknown")
    assert fact.tier == "free"
    assert ai_guard.effective_tier("pro") == "pro" and ai_guard.effective_tier(None) is None


# ── routing: the one exception ──────────────────────────────────────────────
def test_routing_keeps_todays_chain_for_unknown_and_never_counts_the_free_bucket(monkeypatch):
    monkeypatch.setenv("COPILOT_BEDROCK", "0")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("COPILOT_FREE_MODEL", "claude-haiku-5-5")
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    monkeypatch.setattr(pr.free_brake, "is_open", lambda: False)
    for mt in ("fast", "standard", "deep"):
        d = pr.decide(mt, user_tier="unknown", user_id=77)
        assert d.candidates == router.tier_candidates(mt, user_tier="unknown")
        assert d.bucket is None and d.free_model is None
    assert pr.decide("standard", user_tier="free", user_id=77).bucket == pr.FREE_MODEL      # a real free user still is


def test_end_to_end_a_subscriber_whose_billing_lookup_raises(subscriber, monkeypatch):
    """resolve_tier -> GuardContext -> engine selection: today's chain, free quotas, no free_model bucket."""
    from app.services import billing_service
    monkeypatch.setattr(billing_service, "is_premium", lambda db, uid: (_ for _ in ()).throw(ConnectionError("db")))
    monkeypatch.setenv("COPILOT_BEDROCK", "0")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("COPILOT_FREE_MODEL", "claude-haiku-5-5")
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    monkeypatch.setattr(pr.free_brake, "is_open", lambda: False)
    ctx = ai_guard.GuardContext(feature="copilot", user_id=77, tier=ai_quota.resolve_tier(None, subscriber))
    assert ctx.tier == "unknown"
    assert ai_guard.limits_for(ctx) == ai_guard.tier_limits("free")
    d = pr.decide("standard", user_tier=ctx.tier, user_id=ctx.user_id)
    assert d.bucket is None and d.candidates == router.tier_candidates("standard", user_tier="pro")


# ── no user-facing text or API response can say "unknown" as a tier ──────────
def _no_unknown(obj):
    import json
    blob = json.dumps(obj, default=str).lower()
    assert "unknown" not in blob, blob[:200]


def test_every_quota_message_names_free_not_unknown():
    for reason in ai_guard._REASON_MESSAGES:
        _no_unknown(ai_guard._user_error(reason, "unknown", 20).detail)


def test_the_feature_quota_message_names_free_not_unknown():
    ai_guard.set_store(ai_guard.MemoryStore())
    try:
        ctx = ai_guard.GuardContext(feature="nl_screener", user_id=5, tier="unknown")
        ai_guard.admit_feature(ctx, "nl_screener", per_day=1, per_min=50)
        with pytest.raises(ai_guard.AIQuotaError) as e:
            ai_guard.admit_feature(ctx, "nl_screener", per_day=1, per_min=50)
        assert "free tier" in e.value.detail
        _no_unknown(e.value.detail)
    finally:
        ai_guard.set_store(None)


def test_usage_endpoints_never_report_unknown(monkeypatch):
    from types import SimpleNamespace
    from app.api import copilot as copilot_api
    monkeypatch.setattr(copilot_api, "resolve_tier", lambda db, u: "unknown")
    monkeypatch.setattr("app.services.account_controls.get_controls", lambda db, uid: None)
    out = copilot_api.copilot_usage(db=None, current_user=SimpleNamespace(id=9))
    assert out["tier"] == "free" and out["is_pro"] is False
    _no_unknown({k: v for k, v in out.items() if k not in ("paused_message",)})
    monkeypatch.setattr(ai_quota, "resolve_tier", lambda db, u: "unknown")
    mine = ai_quota.my_ai_usage(user=SimpleNamespace(id=9), db=None)
    assert mine["tier"] == "free"
    _no_unknown(mine)
    ctx = ai_guard.GuardContext(feature="copilot", user_id=9, tier="unknown")
    _no_unknown(ai_guard.usage_summary(9, ctx.tier))


def test_the_source_has_no_other_tier_in_a_user_message():
    """Grep-style: every f-string / format that puts a tier into text goes through effective_tier."""
    import re
    from pathlib import Path
    src = (Path(ai_guard.__file__)).read_text()
    for m in re.finditer(r"(?:f\"[^\"\\n]*\\{ctx\\.tier\\}[^\"\\n]*\")|(?:tier=ctx\\.tier)", src):
        raise AssertionError(f"unfiltered tier in a message: {m.group(0)}")


def test_the_warning_is_rate_limited_per_exception_class_with_a_suppressed_count(subscriber, monkeypatch, caplog):
    from app.services import billing_service
    clock = [1000.0]
    monkeypatch.setattr(ai_quota.time, "monotonic", lambda: clock[0])
    ai_quota._warned.clear()
    raising = {"exc": TimeoutError("a")}

    def boom(db, uid):
        raise raising["exc"]
    monkeypatch.setattr(billing_service, "is_premium", boom)
    with caplog.at_level(logging.WARNING, logger=ai_quota.logger.name):
        for _ in range(50):
            assert ai_quota.resolve_tier(None, subscriber) == "unknown"
            clock[0] += 0.5                                    # 25 seconds of failures
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
        raising["exc"] = ConnectionError("b")                  # another class: its own line
        ai_quota.resolve_tier(None, subscriber)
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2
        raising["exc"] = TimeoutError("a")
        clock[0] += 61
        ai_quota.resolve_tier(None, subscriber)
    last = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING][-1]
    assert "TimeoutError" in last and "49 similar lines suppressed" in last
