"""Natural-language screener (app.services.nl_screener): schema validation /
repair, cache, per-user cap, graceful fallbacks, endpoint. The model is a fake
returning recorded structured outputs; no paid API is called."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services import ai_guard, nl_screener as nl
from app.services import screener_service as svc
from app.services.ai_guard import AIQuotaError, GuardContext

SAMPLE = "large-cap tech with P/E under 25 and rising earnings"
SAMPLE_OUT = {
    "conditions": [{"field": "mcap", "op": "min", "value": 10}, {"field": "pe", "op": "max", "value": 25},
                   {"field": "rev_growth", "op": "min", "value": 0}],
    "sectors": ["Technology"], "sma": [], "sort": "default", "order": "default", "include_etfs": False,
    "unsupported": ["earnings growth is not a screener field; used revenue growth YoY above 0% instead"],
}


class FakeClient:
    def __init__(self, out=SAMPLE_OUT, stop="end_turn", raise_exc=None):
        self.out, self.stop, self.raise_exc = out, stop, raise_exc
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **params):
        self.calls.append(params)
        if self.raise_exc:
            raise self.raise_exc
        text = self.out if isinstance(self.out, str) else json.dumps(self.out)
        return SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
                               stop_reason=self.stop,
                               usage=SimpleNamespace(input_tokens=1800, output_tokens=300,
                                                     cache_read_input_tokens=0, cache_creation_input_tokens=0))


@pytest.fixture
def ctx(monkeypatch):
    monkeypatch.setenv("NL_SCREENER_ENABLED", "1")
    monkeypatch.setenv("LLM_FREE_TOKENS_PER_DAY", "1000000")
    return GuardContext(feature=nl.FEATURE, user_id=7, tier="free", ip="1.2.3.4")


# ── schema + prompt ──────────────────────────────────────────────────────────

def test_schema_is_the_screener_schema():
    s = nl.OUTPUT_SCHEMA
    assert s["additionalProperties"] is False and set(s["required"]) == set(s["properties"])
    cond = s["properties"]["conditions"]["items"]
    assert cond["properties"]["field"]["enum"] == [f.key for f in svc.RANGE_FILTERS]
    assert set(s["properties"]["sort"]["enum"]) == {*svc.SORT_FIELDS, "default"}
    assert set(s["properties"]["sectors"]["items"]["enum"]) == set(svc.SECTOR_ALIASES.values())


def test_request_is_strict_cached_and_few_shot_from_presets():
    p = nl.request_params("zz unique user text", "claude-haiku-5-5")
    assert p["output_config"]["format"] == {"type": "json_schema", "schema": nl.OUTPUT_SCHEMA}
    assert p["output_config"]["effort"] == "low" and "temperature" not in p
    assert p["system"][0]["cache_control"] == {"type": "ephemeral"}
    for preset in svc.PRESETS:                       # every real preset is a few-shot example
        for k, v in preset.params.items():
            if k.endswith(("_min", "_max")):
                field, op = k.rsplit("_", 1)
                assert json.dumps({"field": field, "op": op, "value": float(v)}, separators=(",", ":")) in nl.SYSTEM_PROMPT
    assert "zz unique user text" not in nl.SYSTEM_PROMPT    # user text only in the user turn
    assert "<request>" in p["messages"][0]["content"]


# ── validation / repair ──────────────────────────────────────────────────────

def test_repair_valid_output():
    params, notes = nl.repair(SAMPLE_OUT)
    assert params == {"mcap_min": "10", "pe_max": "25", "rev_growth_min": "0", "sector": "Technology"}
    assert any("revenue growth" in n for n in notes)
    sq = svc.parse_screen(params)
    assert sq.ranges["pe"] == (None, 25.0) and sq.sectors == ["Technology"]


def test_repair_clamps_swaps_and_drops_invalid():
    raw = {"conditions": [{"field": "pe", "op": "max", "value": 5000},          # > 1000 -> clamped
                          {"field": "rsi", "op": "min", "value": 70}, {"field": "rsi", "op": "max", "value": 30},
                          {"field": "eps_growth", "op": "min", "value": 10},   # not a screener field
                          {"field": "de", "op": "between", "value": 1},
                          {"field": "roe", "op": "min", "value": "abc"}],
           "sectors": ["Technology", "Crypto", "financials"], "sma": [{"field": "sma200", "direction": "above"},
                                                                   {"field": "sma20", "direction": "above"}],
           "sort": "pe", "order": "asc", "include_etfs": False, "unsupported": []}
    params, notes = nl.repair(raw)
    assert params["pe_max"] == "1000"
    assert params["rsi_min"] == "30" and params["rsi_max"] == "70"            # swapped
    assert "eps_growth_min" not in params and "de_min" not in params and "roe_min" not in params
    assert params["sector"] == "Financial Services|Technology"                # alias kept, unknown dropped
    assert params["sma200"] == "above" and "sma20" not in params
    assert params["sort"] == "pe" and params["order"] == "asc"
    assert len(notes) >= 4
    svc.parse_screen(params)


def test_repair_rejects_non_schema():
    with pytest.raises(ValueError):
        nl.repair(["not", "an", "object"])


def test_rule_parser_fallback_understands_sample():
    params, notes = nl.repair(nl.rule_parse(SAMPLE))
    assert params == {"mcap_min": "10", "pe_max": "25", "rev_growth_min": "0", "sector": "Technology"}
    p2, _ = nl.repair(nl.rule_parse("oversold small-cap banks above the 200-day with dividend yield over 3%"))
    assert p2["rsi_max"] == "30" and p2["mcap_min"] == "0.3" and p2["mcap_max"] == "2"
    assert p2["sector"] == "Financial Services" and p2["sma200"] == "above" and p2["div_yield_min"] == "3"


# ── interpret: model path, cache, caps, fallbacks ────────────────────────────

def test_interpret_model_path_reserves_and_commits(ctx):
    events = []
    ai_guard.set_persist_sink(events.append)
    cli = FakeClient()
    out = nl.interpret(SAMPLE, ctx, client=cli)
    assert out["source"] == "llm" and out["params"]["pe_max"] == "25"
    assert len(cli.calls) == 1 and cli.calls[0]["model"] == "claude-haiku-5-5"
    assert events and events[0]["feature"] == nl.FEATURE and events[0]["user_id"] == 7
    assert events[0]["cost_usd"] == pytest.approx((1800 * 0.10 + 300 * 0.50) / 1e6, rel=1e-3)
    assert ai_guard.feature_used(7, nl.FEATURE) == 1


def test_identical_queries_hit_cache_without_quota(ctx):
    cli = FakeClient()
    nl.interpret(SAMPLE, ctx, client=cli)
    again = nl.interpret("  Large-cap TECH with P/E under 25   and rising earnings ", ctx, client=cli)
    assert again["source"] == "cache" and again["params"]["sector"] == "Technology"
    assert len(cli.calls) == 1 and ai_guard.feature_used(7, nl.FEATURE) == 1


def test_free_tier_daily_cap(ctx, monkeypatch):
    monkeypatch.setenv("NL_SCREENER_FREE_PER_DAY", "3")
    cli = FakeClient()
    for i in range(3):
        nl.interpret(f"P/E under {10 + i}", ctx, client=cli)
    with pytest.raises(AIQuotaError) as e:
        nl.interpret("P/E under 50", ctx, client=cli)
    assert e.value.status_code == 429 and e.value.reason == "feature_day"
    # a cached query still works after the cap
    assert nl.interpret("P/E under 10", ctx, client=cli)["source"] == "cache"
    # pro tier has its own, larger cap
    pro = GuardContext(feature=nl.FEATURE, user_id=8, tier="pro")
    assert nl.per_day("pro") == 100 and nl.interpret("P/E under 50", pro, client=cli)["source"] == "llm"


def test_budget_paused_falls_back_to_rules(ctx, monkeypatch):
    monkeypatch.setenv("LLM_DAILY_BUDGET_USD", "0")
    cli = FakeClient()
    out = nl.interpret(SAMPLE, ctx, client=cli)
    assert out["source"] == "rules" and "budget" in out["fallback_reason"] and cli.calls == []
    assert out["params"]["pe_max"] == "25"


def test_disabled_and_no_key_fall_back(ctx, monkeypatch):
    monkeypatch.setenv("NL_SCREENER_ENABLED", "0")
    out = nl.interpret(SAMPLE, ctx, client=FakeClient())
    assert out["source"] == "rules" and "off" in out["fallback_reason"]
    monkeypatch.setenv("NL_SCREENER_ENABLED", "1")
    import app.services.agentic.bedrock_client as bc
    monkeypatch.setattr(bc, "anthropic_configured", lambda: False)
    out = nl.interpret(SAMPLE, ctx)                       # no client, no key
    assert out["source"] == "rules" and "not configured" in out["fallback_reason"]


@pytest.mark.parametrize("client", [
    FakeClient(out="{not json"),
    FakeClient(out=["wrong"]),
    FakeClient(stop="refusal"),
    FakeClient(raise_exc=RuntimeError("provider 500")),
])
def test_invalid_model_output_falls_back_and_is_not_cached(ctx, client):
    out = nl.interpret(SAMPLE, ctx, client=client)
    assert out["source"] == "rules" and out["params"]["sector"] == "Technology"
    key = ai_guard.cache_key("nl_screener", nl.CACHE_VERSION, nl.model_id(), nl.normalize_query(SAMPLE))
    assert ai_guard.cache_get(key) is None


def test_provider_error_refunds_reservation(ctx):
    nl.interpret(SAMPLE, ctx, client=FakeClient(raise_exc=RuntimeError("boom")))
    assert ai_guard.global_summary()["today_spent_usd"] == 0


def test_unmappable_query_is_honest(ctx):
    out = nl.interpret("what is the meaning of life", ctx, client=FakeClient(out={
        "conditions": [], "sectors": [], "sma": [], "sort": "default", "order": "default", "include_etfs": False,
        "unsupported": ["not a stock screen"]}))
    assert out["status"] == "empty" and out["params"] == {}


# ── endpoint ─────────────────────────────────────────────────────────────────

def test_endpoint(monkeypatch, ctx):
    from app.api import ai_quota, screener
    from app.api.auth import require_auth
    from app.db.database import get_db

    app = FastAPI()
    app.include_router(screener.router, prefix="/api/v1")
    app.dependency_overrides[require_auth] = lambda: SimpleNamespace(id=7, is_active=True, is_verified=True)
    app.dependency_overrides[get_db] = lambda: None
    monkeypatch.setattr(ai_quota, "build_context", lambda request, user, db, feature: ctx)
    # No injected client: the call goes through app.services.llm (fake Bedrock, no network).
    from app.services.llm import bedrock
    from app.services.llm.breaker import breaker

    class _Bedrock:
        def converse(self, **req):
            return {"output": {"message": {"content": [{"text": json.dumps(SAMPLE_OUT)}]}},
                    "stopReason": "end_turn", "usage": {"inputTokens": 1800, "outputTokens": 300}}

    breaker.reset()
    monkeypatch.setattr(bedrock, "credentials_available", lambda: True)
    monkeypatch.setattr(bedrock, "runtime_client", lambda bucket, settings=None: _Bedrock())
    c = TestClient(app)
    r = c.post("/api/v1/screener/nl", json={"query": SAMPLE})
    body = r.json()
    assert r.status_code == 200 and body["params"]["mcap_min"] == "10"
    assert body["limit_per_day"] == 10 and body["remaining_today"] == 9
    assert r.headers["cache-control"] == "no-store"
    assert c.post("/api/v1/screener/nl", json={"query": "x" * 400}).status_code == 422
