"""Plan-aware answer-model selection (COPILOT_FREE_MODEL / _ROLLOUT / _FALLBACK).

Everything here uses fakes: no provider is called, no key is read."""
import pytest

from app.services import ai_guard
from app.services.agentic import bedrock_client as bc
from app.services.copilot import plan_routing as pr
from app.services.copilot import router

FREE = "claude-haiku-5-5"
PAID_HEAD = bc.LLMCandidate("anthropic", bc.COPILOT_MODEL_ANTHROPIC)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("COPILOT_FREE_MODEL", "COPILOT_FREE_MODEL_ROLLOUT", "COPILOT_FREE_FALLBACK",
              "COPILOT_FREE_MODEL_DEEP", "COPILOT_MODEL_DEEP", "COPILOT_DEEP_MODEL_TIERS", "OPENAI_API_KEY",
              "COPILOT_EFFORT", "COPILOT_DEEP_EFFORT", "LLM_MAX_TOKENS_THINKING"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("COPILOT_BEDROCK", "0")                 # production shape: direct Anthropic API only
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-key")
    monkeypatch.setattr(pr.free_brake, "is_open", lambda: False)
    yield


def _on(monkeypatch, rollout="100", fallback=None):
    monkeypatch.setenv("COPILOT_FREE_MODEL", FREE)
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", rollout)
    if fallback:
        monkeypatch.setenv("COPILOT_FREE_FALLBACK", fallback)


def _chain(d):
    return [(c.provider, c.model) for c in d.candidates]


def _paid_chain(model_tier="standard", user_tier="pro"):
    return [(c.provider, c.model) for c in router.tier_candidates(model_tier, user_tier=user_tier)]


# ── settings ────────────────────────────────────────────────────────────────
def test_defaults_are_off():
    assert pr.free_model() == "" and pr.rollout_pct() == 0 and pr.fallback_mode() == "paid"
    assert not pr.feature_on()


@pytest.mark.parametrize("raw,want", [("", 0), ("  ", 0), ("abc", 0), ("-5", 0), ("0", 0), ("5", 5), ("100", 100),
                                      ("250", 100), ("12.7", 12), (" 25 ", 25)])
def test_rollout_parse_is_tolerant(monkeypatch, raw, want):
    monkeypatch.setenv("COPILOT_FREE_MODEL", FREE)
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", raw)
    assert pr.rollout_pct() == want


def test_setting_the_model_alone_changes_nothing(monkeypatch):
    monkeypatch.setenv("COPILOT_FREE_MODEL", FREE)
    assert pr.rollout_pct() == 0 and not pr.feature_on()
    d = pr.decide("standard", user_tier="free", user_id=7)
    assert _chain(d) == _paid_chain("standard", "free") and d.bucket == pr.PAID_CHAIN_FREE_USER


def test_fallback_parse(monkeypatch):
    for raw, want in (("", "paid"), ("paid", "paid"), ("NONE", "none"), (" none ", "none"), ("weird", "paid")):
        monkeypatch.setenv("COPILOT_FREE_FALLBACK", raw)
        assert pr.fallback_mode() == want


# ── feature off == today's chain exactly ────────────────────────────────────
@pytest.mark.parametrize("user_tier", ["free", "pro", "admin", None, "eval", "system"])
@pytest.mark.parametrize("model_tier", ["fast", "standard", "deep"])
def test_feature_off_equals_todays_chain(user_tier, model_tier):
    d = pr.decide(model_tier, user_tier=user_tier, user_id=3)
    assert d.candidates == router.tier_candidates(model_tier, user_tier=user_tier)
    assert d.free_model is None and not d.braked


def test_blank_model_with_rollout_is_off(monkeypatch):
    monkeypatch.setenv("COPILOT_FREE_MODEL", "  ")
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    assert not pr.feature_on()
    assert pr.decide("standard", user_tier="free", user_id=1).candidates == router.tier_candidates("standard", "free")


# ── routing truth table ─────────────────────────────────────────────────────
@pytest.mark.parametrize("user_tier", ["pro", "admin", "eval", "system", None])
def test_paid_admin_and_system_keep_todays_chain(monkeypatch, user_tier):
    _on(monkeypatch, "100")
    for mt in ("fast", "standard", "deep"):
        d = pr.decide(mt, user_tier=user_tier, user_id=9, is_eval=user_tier == "eval")
        assert d.candidates == router.tier_candidates(mt, user_tier=user_tier, is_eval=user_tier == "eval")
        assert d.bucket == (pr.PAID if user_tier in ("pro", "admin") else None)


def test_free_in_rollout_gets_free_model_first_then_paid_chain(monkeypatch):
    _on(monkeypatch, "100")
    d = pr.decide("standard", user_tier="free", user_id=42)
    assert d.bucket == pr.FREE_MODEL and d.free_model == FREE
    assert _chain(d)[0] == ("anthropic", FREE)
    assert _chain(d)[1:] == _paid_chain("standard", "free")


def test_free_out_of_rollout_is_control(monkeypatch):
    _on(monkeypatch, "0")
    d = pr.decide("standard", user_tier="free", user_id=42)
    assert d.bucket == pr.PAID_CHAIN_FREE_USER and _chain(d) == _paid_chain("standard", "free")


def test_fallback_none_leaves_only_the_free_model(monkeypatch):
    _on(monkeypatch, "100", fallback="none")
    d = pr.decide("standard", user_tier="free", user_id=42)
    assert _chain(d) == [("anthropic", FREE)]


def test_free_model_needs_the_direct_api(monkeypatch):
    _on(monkeypatch, "100")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(bc, "anthropic_configured", lambda: False)
    d = pr.decide("standard", user_tier="free", user_id=42)
    # no key: the free model cannot be called, the user is simply on the normal chain
    assert d.bucket == pr.PAID_CHAIN_FREE_USER and d.candidates == router.tier_candidates("standard", "free")


def test_signed_out_user_uses_anon_id_never_ip(monkeypatch):
    _on(monkeypatch, "100")
    d = pr.decide("standard", user_tier="anon", user_id=None, anon_id="visitor-abc")
    assert d.bucket == pr.FREE_MODEL
    assert pr.assignment_key(None, "visitor-abc") == "anon:visitor-abc"
    assert pr.assignment_key(5, "visitor-abc") == "user:5"
    assert pr.assignment_key(None, None) is None


def test_signed_out_without_any_id_is_not_assigned_unless_everyone_is(monkeypatch):
    _on(monkeypatch, "50")
    assert pr.decide("standard", user_tier="anon", user_id=None).bucket == pr.PAID_CHAIN_FREE_USER
    _on(monkeypatch, "100")
    assert pr.decide("standard", user_tier="anon", user_id=None).bucket == pr.FREE_MODEL


# ── deterministic assignment ────────────────────────────────────────────────
def test_assignment_is_stable_per_user():
    for uid in range(200):
        k = pr.assignment_key(uid, None)
        assert pr.in_rollout(k, 30) == pr.in_rollout(k, 30)
        # raising the rollout never removes a user who already had the model
        if pr.in_rollout(k, 10):
            assert pr.in_rollout(k, 25) and pr.in_rollout(k, 100)
    assert not pr.in_rollout("user:1", 0) and pr.in_rollout("user:1", 100)


@pytest.mark.parametrize("pct", [5, 25, 50])
def test_distribution_matches_percentage(pct):
    n = 20000
    hit = sum(pr.in_rollout(pr.assignment_key(i, None), pct) for i in range(1, n + 1))
    assert abs(hit / n * 100 - pct) < 1.5


def test_same_user_same_bucket_between_questions(monkeypatch):
    _on(monkeypatch, "30")
    for uid in range(60):
        buckets = {pr.decide(t, user_tier="free", user_id=uid).bucket for t in ("standard", "standard", "fast")}
        assert len(buckets) == 1


# ── tiers ───────────────────────────────────────────────────────────────────
def test_free_users_cannot_reach_deep_today(monkeypatch):
    # the router drops deep -> standard for non pro/admin, and the deep chain is the base chain for them
    _on(monkeypatch, "100")
    monkeypatch.setenv("COPILOT_MODEL_DEEP", "anthropic:claude-opus-5-5")
    tier, notes = router.adjust_tier("deep", router.RouteSignals(user_tier="free"))
    assert tier == "standard" and notes
    assert bc.copilot_deep_candidates(tier="free")[0].model != "claude-opus-5-5"


def test_deep_for_free_when_an_operator_lets_them_in(monkeypatch):
    _on(monkeypatch, "100")
    monkeypatch.setenv("COPILOT_MODEL_DEEP", "anthropic:claude-opus-5-5")
    monkeypatch.setenv("COPILOT_DEEP_MODEL_TIERS", "free,pro,admin")
    d = pr.decide("deep", user_tier="free", user_id=1)
    assert _chain(d)[0] == ("anthropic", FREE)                       # free model first on deep too
    assert ("anthropic", "claude-opus-5-5") in _chain(d)              # then the deep chain (fallback paid)
    monkeypatch.setenv("COPILOT_FREE_MODEL_DEEP", "0")
    d2 = pr.decide("deep", user_tier="free", user_id=1)
    assert _chain(d2)[0] == ("anthropic", "claude-opus-5-5")         # setting says otherwise


def test_fast_tier_free_never_dearer_than_paid(monkeypatch):
    _on(monkeypatch, "100")
    d = pr.decide("fast", user_tier="free", user_id=1)
    paid = router.tier_candidates("fast", user_tier="pro")
    assert pr.chain_cost(d.candidates[0].model) <= pr.chain_cost(paid[0].model)


def test_free_model_dearer_than_tier_head_is_skipped(monkeypatch):
    monkeypatch.setenv("COPILOT_FREE_MODEL", "claude-opus-5")      # dearer than the Sonnet 5 head
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    d = pr.decide("standard", user_tier="free", user_id=1)
    assert d.bucket == pr.PAID_CHAIN_FREE_USER and d.candidates == router.tier_candidates("standard", "free")
    assert "dearer" in d.reason


def test_free_model_equal_to_head_is_not_duplicated(monkeypatch):
    monkeypatch.setenv("COPILOT_FREE_MODEL", bc.COPILOT_MODEL_ANTHROPIC)
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    d = pr.decide("standard", user_tier="free", user_id=1)
    assert _chain(d).count(("anthropic", bc.COPILOT_MODEL_ANTHROPIC)) == 1


# ── brake ───────────────────────────────────────────────────────────────────
def test_open_brake_sends_free_users_to_the_paid_chain(monkeypatch):
    _on(monkeypatch, "100")
    monkeypatch.setattr(pr.free_brake, "is_open", lambda: True)
    d = pr.decide("standard", user_tier="free", user_id=1)
    assert d.braked and d.bucket == pr.PAID_CHAIN_FREE_USER
    assert d.candidates == router.tier_candidates("standard", "free")


def test_brake_failure_fails_safe_to_todays_chain_with_a_rate_limited_warning(monkeypatch, caplog):
    import logging
    _on(monkeypatch, "100")

    def boom():
        raise RuntimeError("redis down")
    monkeypatch.setattr(pr.free_brake, "is_open", boom)
    monkeypatch.setattr(pr, "_last_brake_warning", 0.0)
    with caplog.at_level(logging.WARNING, logger=pr.logger.name):
        for uid in range(20):
            d = pr.decide("standard", user_tier="free", user_id=uid)
            assert d.braked and d.bucket == pr.PAID_CHAIN_FREE_USER
            assert d.candidates == router.tier_candidates("standard", "free")
    assert sum("brake check failed" in r.getMessage() and "RuntimeError" in r.getMessage() for r in caplog.records) == 1
    assert pr.decide("standard", user_tier="pro", user_id=1).bucket == pr.PAID          # paid users are unaffected


# ── request shape for the free model ────────────────────────────────────────
def test_request_shape_traits_for_haiku_55():
    m = FREE
    assert not bc.accepts_sampling(m)                    # no temperature / top_p
    assert bc.copilot_effort(m) == "low" and bc.copilot_effort(m, deep=True) == "medium"
    assert bc.thinking_by_default(m) and not bc.thinking_always_on(m)
    assert bc.thinking_max_tokens(m, 1024) >= 3072       # thinking tokens are billed as output: headroom
    assert bc.thinking_max_tokens("claude-sonnet-5", 1024) == 1024


def test_build_copilot_llm_for_free_model_is_guarded_and_effortful(monkeypatch):
    seen = {}

    def fake_anthropic(model, mt, temperature, streaming=False, effort=None):
        seen.update(model=model, max_tokens=mt, temperature=temperature, effort=effort, streaming=streaming)
        return object()
    monkeypatch.setattr(bc, "_anthropic_llm", fake_anthropic)
    bc.build_copilot_llm(bc.LLMCandidate("anthropic", FREE))
    assert seen["model"] == FREE and seen["temperature"] is None and seen["effort"] == "low"
    assert seen["max_tokens"] >= 3072 and seen["streaming"] is True


def test_prompt_caching_is_per_model(monkeypatch):
    from app.services.copilot import prompt
    # caching is keyed by provider and the engine's rejected-model set: the free model gets its own breakpoints
    assert prompt.prompt_cache_enabled("anthropic")
    assert prompt.cache_call_kwargs("anthropic") == {"cache_control": {"type": "ephemeral"}} or \
        "cache_control" in prompt.cache_call_kwargs("anthropic")


# ── price table ─────────────────────────────────────────────────────────────
def test_free_model_price_is_known_to_the_guard(monkeypatch):
    assert ai_guard.price_key(FREE) == "claude-haiku-5-5"
    assert ai_guard.estimate_cost(FREE, 1_000_000, 0) == pytest.approx(0.10)
    assert ai_guard.estimate_cost(FREE, 0, 1_000_000) == pytest.approx(0.50)
    typical = ai_guard.estimate_cost(FREE, 12_000, 900)
    sonnet = ai_guard.estimate_cost("claude-sonnet-5", 12_000, 900)
    assert typical == pytest.approx(0.00165, rel=0.02) and sonnet == pytest.approx(0.033, rel=0.02)


def test_unpriced_free_model_is_reported(monkeypatch):
    monkeypatch.setenv("COPILOT_FREE_MODEL", "claude-haiku-9-9-unknown")
    assert "claude-haiku-9-9-unknown" in bc.configured_model_ids()
    assert "claude-haiku-9-9-unknown" in bc.unpriced_configured_models()
    monkeypatch.setenv("COPILOT_FREE_MODEL", FREE)
    assert FREE not in bc.unpriced_configured_models()


# ── what the user is told ───────────────────────────────────────────────────
def test_llm_status_reports_the_chain_the_caller_gets(monkeypatch):
    from types import SimpleNamespace
    from app.api import copilot as api
    monkeypatch.setattr(api, "resolve_tier", lambda db, u: u.tier)
    monkeypatch.setattr(api, "embedding_spec", lambda: SimpleNamespace(key="e"), raising=False)
    from app.services.agentic import bedrock_client as bcm
    monkeypatch.setattr(bcm, "embedding_spec", lambda: SimpleNamespace(key="e"))
    monkeypatch.setattr(bcm, "rerank_configured", lambda: False)
    monkeypatch.setattr(api, "_rerank_mode", lambda: "off")
    free, pro = SimpleNamespace(id=7, tier="free"), SimpleNamespace(id=8, tier="pro")
    off = api.llm_status(user=free, db=None)
    assert off["active_model"] == bc.COPILOT_MODEL_ANTHROPIC                      # feature off: unchanged
    assert off["answer_chain"] == [{"provider": c.provider, "model": c.model} for c in bc.copilot_llm_candidates()]
    monkeypatch.setenv("COPILOT_FREE_MODEL", FREE)
    monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", "100")
    assert api.llm_status(user=free, db=None)["active_model"] == FREE
    assert api.llm_status(user=pro, db=None)["active_model"] == bc.COPILOT_MODEL_ANTHROPIC


def test_model_label_names_haiku_55():
    assert router.model_label("claude-haiku-5-5") == "Claude Haiku 5.5"
    assert router.model_label("us.anthropic.claude-haiku-4-5-20251001-v1:0") == "Claude Haiku 4.5"


def test_deploy_wiring_has_every_new_variable():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[3] / ".github" / "workflows" / "deploy.yml").read_text()
    envs = next(l for l in text.splitlines() if l.strip().startswith("envs:")).split("envs:")[1].strip().split(",")
    for v in ("COPILOT_FREE_MODEL", "COPILOT_FREE_MODEL_ROLLOUT", "COPILOT_FREE_FALLBACK", "COPILOT_FREE_MODEL_DEEP",
              "COPILOT_FREE_MODEL_MAX_TOKENS"):
        assert f"{v}: ${{{{ vars.{v} || '' }}}}" in text          # step env, unset -> blank
        assert v in envs                                          # single-line envs list
        assert f'write_env "{v}" "${v}"' in text                  # unset writes nothing (write_env skips blanks)
    for v in ("PREFER_OPENAI", "COPILOT_BEDROCK", "COPILOT_MODEL_PRIMARY", "COPILOT_MODEL_FALLBACK", "COPILOT_MODEL_ANTHROPIC",
              "DB_DYNAMIC_CREDENTIALS", "DB_CREDENTIALS_SECRET_ID"):
        assert v in envs


def _built_cap(monkeypatch, model, free_cap=True):
    seen = {}
    monkeypatch.setattr(bc, "_anthropic_llm", lambda m, mt, t, streaming=False, effort=None: seen.update(mt=mt) or object())
    bc.build_copilot_llm(bc.LLMCandidate("anthropic", model), free_cap=free_cap)
    return seen["mt"]


def test_free_model_output_cap_is_an_exact_bounded_setting(monkeypatch, caplog):
    import logging
    monkeypatch.setenv("COPILOT_FREE_MODEL", FREE)
    monkeypatch.delenv("COPILOT_FREE_MODEL_MAX_TOKENS", raising=False)
    assert _built_cap(monkeypatch, FREE) == bc.FREE_MODEL_MAX_TOKENS_DEFAULT == 3072
    monkeypatch.setenv("COPILOT_FREE_MODEL_MAX_TOKENS", "6000")
    assert _built_cap(monkeypatch, FREE) == 6000                       # raises
    monkeypatch.setenv("COPILOT_FREE_MODEL_MAX_TOKENS", "1024")
    assert _built_cap(monkeypatch, FREE) == 1024                       # and lowers: exact, not a floor
    assert _built_cap(monkeypatch, "claude-sonnet-5", free_cap=False) != 1024      # only when the decision says so
    lo, hi = bc.FREE_MODEL_MAX_TOKENS_RANGE
    monkeypatch.setattr(bc, "_warned_free_cap", False)
    with caplog.at_level(logging.WARNING, logger=bc.logger.name):
        for junk in ("abc", "0", str(lo - 1), str(hi + 1), "-5", "1e9", "12.5"):
            monkeypatch.setenv("COPILOT_FREE_MODEL_MAX_TOKENS", junk)
            assert _built_cap(monkeypatch, FREE) == 3072, junk
    assert sum("COPILOT_FREE_MODEL_MAX_TOKENS" in r.getMessage() for r in caplog.records) == 1
    for ok in (str(lo), str(hi)):
        monkeypatch.setenv("COPILOT_FREE_MODEL_MAX_TOKENS", ok)
        assert _built_cap(monkeypatch, FREE) == int(ok)


def test_the_cap_setting_has_no_effect_with_the_feature_off(monkeypatch):
    base = {m: _built_cap(monkeypatch, m, free_cap=False) for m in ("claude-sonnet-5", "claude-haiku-5-5",
                                                                    "claude-haiku-4-5-20251001", "claude-sonnet-5-5")}
    monkeypatch.delenv("COPILOT_FREE_MODEL", raising=False)
    monkeypatch.setenv("COPILOT_FREE_MODEL_MAX_TOKENS", "700")
    assert {m: _built_cap(monkeypatch, m, free_cap=False) for m in base} == base       # every existing model keeps its cap
    monkeypatch.setenv("COPILOT_FREE_MODEL", "claude-haiku-4-5-20251001")
    assert _built_cap(monkeypatch, "claude-haiku-4-5-20251001", free_cap=False) == base["claude-haiku-4-5-20251001"]   # id alone does nothing


def test_rollout_overflow_and_garbage_are_zero_with_one_warning(monkeypatch, caplog):
    import logging
    monkeypatch.setattr(pr, "_warned_rollout", False)
    monkeypatch.setenv("COPILOT_FREE_MODEL", FREE)
    with caplog.at_level(logging.WARNING, logger=pr.logger.name):
        for raw in ("1e999", "inf", "nan", "garbage"):
            monkeypatch.setenv("COPILOT_FREE_MODEL_ROLLOUT", raw)
            assert pr.rollout_pct() == 0
    assert sum("treating it as 0" in r.getMessage() for r in caplog.records) == 1
    d = pr.decide("standard", user_tier="free", user_id=1)
    assert d.bucket == pr.PAID_CHAIN_FREE_USER


def test_llm_status_adds_no_queries_when_the_feature_is_off(monkeypatch):
    from types import SimpleNamespace
    from app.api import copilot as api
    monkeypatch.delenv("COPILOT_FREE_MODEL", raising=False)

    def no_lookup(db, u):
        raise AssertionError("resolve_tier must not run when the feature is off")
    monkeypatch.setattr(api, "resolve_tier", no_lookup)
    from app.services.agentic import bedrock_client as bcm
    monkeypatch.setattr(bcm, "embedding_spec", lambda: SimpleNamespace(key="e"))
    monkeypatch.setattr(bcm, "rerank_configured", lambda: False)
    monkeypatch.setattr(api, "_rerank_mode", lambda: "off")
    out = api.llm_status(user=SimpleNamespace(id=1), db=None)
    assert out["answer_chain"] == [{"provider": c.provider, "model": c.model} for c in bc.copilot_llm_candidates()]


def test_the_free_cap_follows_the_routing_decision_not_the_model_id(monkeypatch):
    """The same model id is the free model AND the head of the standard chain: a paid request keeps today's cap,
    a free-bucket request gets the exact cap, and only the first (free) candidate does."""
    from app.services.copilot import engine
    monkeypatch.setenv("COPILOT_MODEL_ANTHROPIC", FREE)
    monkeypatch.setattr(bc, "COPILOT_MODEL_ANTHROPIC", FREE)
    _on(monkeypatch, "100")
    monkeypatch.setenv("COPILOT_FREE_MODEL_MAX_TOKENS", "700")
    caps = []
    monkeypatch.setattr(bc, "_anthropic_llm", lambda m, mt, t, streaming=False, effort=None: caps.append((m, mt)) or object())
    assert bc.copilot_llm_candidates()[0].model == FREE                          # the id really is in the standard chain
    paid = pr.decide("standard", user_tier="pro", user_id=1)
    for h in engine.default_llm_chain(model_tier="standard", decision=paid):
        h.make()
    assert caps and all(mt != 700 for _m, mt in caps), caps                       # today's cap
    caps.clear()
    free = pr.decide("standard", user_tier="free", user_id=1)
    assert free.bucket == pr.FREE_MODEL
    handles = engine.default_llm_chain(model_tier="standard", decision=free)
    for h in handles:
        h.make()
    assert caps[0] == (FREE, 700)
    caps.clear()
    ctl = pr.decide("standard", user_tier="free", user_id=1)
    ctl.bucket = pr.PAID_CHAIN_FREE_USER                                          # a free user outside the rollout / braked
    for h in engine.default_llm_chain(model_tier="standard", decision=ctl):
        h.make()
    assert all(mt != 700 for _m, mt in caps)
