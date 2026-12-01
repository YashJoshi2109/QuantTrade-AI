"""Review fixes (PR 210): grounding direction / period / range, advice filter,
failure backoff, single flight, real spend guard, signed-in API mappings."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.models.edgar import CompanyEDGAR, FinancialStatement
from app.models.symbol import Symbol
from app.services import ai_guard
from app.services.copilot.postcheck import advice_flags, ground_numbers
from app.services.stock_insights import service as si
from app.services.stock_insights.inputs import build_inputs, excerpts_from_chunks
from app.services.stock_insights.validate import check_point, _metric_registry
from si_helpers import COMPANY, sample_rows
from test_stock_insights import GOOD, FakeLLM, RISK_TEXT, _events, _get, _loader, chunk, run  # noqa: F401

R, RV, RP = "revenue_yoy:2026-Q3", "revenue:2026-Q3", "revenue:2025-Q3"


@pytest.fixture
def inp():
    return build_inputs("EXM", sample_rows(), COMPANY)


@pytest.fixture
def rows():
    return sample_rows()


@pytest.fixture
def cache(monkeypatch):
    store, ttls = {}, {}
    monkeypatch.setattr(ai_guard, "cache_get", lambda k, persistent=False: store.get(k))

    def put(k, v, ttl=None, persistent=False):
        store[k] = v
        ttls[k] = ttl
    monkeypatch.setattr(ai_guard, "cache_set", put)
    monkeypatch.setattr(ai_guard, "_redis_client", lambda: None)
    si._flights.clear()
    store["_ttls"] = ttls
    return store


# ── I1 grounding ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,ids", [
    ("Revenue fell 16.4% in Q3 FY2026.", [R]),                              # wrong direction
    ("Revenue declined 16.4% year over year.", [R]),
    ("Net income was a loss of $27.00B in Q3 FY2026.", ["net_income:2026-Q3"]),
    ("Revenue was $94.04 billion in Q3 FY2026.", [RV, RP]),                 # figure of another period
    ("Revenue was $109.42B in Q3 FY2024.", [RV]),                           # period not in the metric
    ("Revenue was $109.42B in FY2025.", [RV]),                              # full year vs quarter
    ("Revenue between $100-$120 billion.", [RV]),                           # range bypass
    ("Revenue between $100 - $120 billion.", [RV]),
    ("Revenue rose in Q3 FY2026.", []),                                     # period without metrics
])
def test_i1_wrong_claims_dropped(inp, text, ids):
    p, err = check_point("growth", {"text": text, "metric_ids": ids}, inp)
    assert p is None and err, text


@pytest.mark.parametrize("text,ids", [
    ("Revenue grew 16.4% year over year.", [R]),
    ("Revenue was $109.42B in Q3 FY2026, up +16.4% from Q3 FY2025.", [RV, R]),
    ("Revenue of $109.42B in Q3 FY2026 compares with $94.04B a year earlier.", [RV, RP]),
    ("Net margin narrowed 0.2 pp in Q3 FY2026 versus Q3 FY2025.", ["net_margin_change:2026-Q3"]),
    ("Net income was $27.00B in Q3 FY2026.", ["net_income:2026-Q3"]),
])
def test_i1_legitimate_claims_survive(inp, text, ids):
    p, err = check_point("growth", {"text": text, "metric_ids": ids}, inp)
    assert p is not None, err


def test_i1_negative_value_not_called_profit():
    rows = [r for r in sample_rows()]
    rows[0] = dict(rows[0], net_income=json.dumps({"value": -2e9, "pv": 5}))
    i = build_inputs("NEG", rows, COMPANY)
    assert check_point("growth", {"text": "Net income was a profit of -$2.00B in Q3 FY2026.",
                                  "metric_ids": ["net_income:2026-Q3"]}, i)[0] is None
    assert check_point("growth", {"text": "Net income was a loss of -$2.00B in Q3 FY2026.",
                                  "metric_ids": ["net_income:2026-Q3"]}, i)[0] is not None


def test_i1_hyphenated_range_checks_both_figures(inp):
    _, checked, bad = ground_numbers("Revenue between $100-$120 billion.", _metric_registry(inp, [RV]), strict=True)
    assert checked == 2 and len(bad) == 2
    _, checked, bad = ground_numbers("Growth of 20-30%.", _metric_registry(inp, [R]), strict=True)
    assert checked == 2 and bad
    assert ground_numbers("See Form 10-K and A1-5.", _metric_registry(inp, [RV]), strict=True)[1] == 0


# ── I2 / I3 advice filter ────────────────────────────────────────────────────

ADVICE = ["This looks like an attractive entry point.", "Analysts expect revenue to grow 10% next year.",
          "Investors may want to consider adding shares.", "It looks cheap.", "The stock is a screaming buy.",
          "Consider buying on weakness.", "Looks like a strong buy.", "The stock may rally.",
          "Margins should expand next year.", "Revenue will grow next quarter.", "Shares are poised to climb.",
          "The stock is expected to rise."]
LEGIT = ["Revenue grew 16.4% year over year.", "Net margin narrowed 0.2 pp versus the year earlier.",
         "Whether gross margin holds above 75% in the next filing.", "Cash was $50.00B as of 2026-06-28."]
RISK_LEGIT = ["The company has guaranteed senior notes issued by its subsidiaries.",
              "The trading price of our common stock will decline if results miss.",
              "Our stock price could decline significantly and you could lose your investment.",
              "Outstanding debt is guaranteed by the parent."]


@pytest.mark.parametrize("t", ADVICE)
def test_i2_advice_and_forecasts_flagged(t):
    assert advice_flags(t)


@pytest.mark.parametrize("t", LEGIT)
def test_i2_neutral_statements_pass(t):
    assert not advice_flags(t)


@pytest.mark.parametrize("t", RISK_LEGIT)
def test_i3_risk_disclosures_pass_in_risk_sections(t):
    assert not advice_flags(t, risk=True)


@pytest.mark.parametrize("t", ["We recommend buying shares.", "A strong buy.", "Price target of $300.",
                               "Consider buying this stock."])
def test_i3_risk_points_still_reject_calls(t):
    assert advice_flags(t, risk=True)


def test_i3_risk_point_with_guaranteed_notes_survives(inp):
    inp.excerpts = excerpts_from_chunks([chunk("The company has guaranteed senior notes issued by its subsidiaries, "
                                               "and the trading price of our common stock will decline if results miss.")],
                                        inp.cik)
    p, err = check_point("risks", {"text": "Guaranteed senior notes were issued by its subsidiaries, and the trading "
                                           "price of our common stock will decline if results miss.",
                                   "excerpt_id": "risk:1"}, inp)
    assert p is not None, err


def test_forward_fundamentals_rejected_in_every_non_risk_section(inp):
    for sid in ("summary", "changes", "growth", "margins", "cash_flow", "balance_sheet"):
        assert check_point(sid, {"text": "Margins should expand next year.", "metric_ids": []}, inp)[0] is None


@pytest.mark.parametrize("text,ok", [
    ("Whether gross margin holds in the next filing.", True),
    ("How operating margin moves in the next filing.", True),
    ("Margins should expand.", False),
    ("Revenue will keep growing.", False),
    ("Expect higher margins.", False),
])
def test_watch_items_are_things_to_observe(inp, text, ok):
    p, _ = check_point("watch", {"text": text, "metric_ids": []}, inp)
    assert (p is not None) == ok


@pytest.mark.parametrize("text", ["See https://example.com for more.", "Email me at a@b.co", "Visit www.x.com"])
def test_m5_links_and_addresses_dropped(inp, text):
    assert check_point("growth", {"text": text, "metric_ids": []}, inp)[0] is None


def test_deterministic_watch_text_is_observational(rows, cache):
    doc = _get(rows, signed_in=True, llm_factory=lambda: None)
    w = next(s for s in doc["sections"] if s["id"] == "watch")
    from app.services.stock_insights.validate import _WATCH_OK
    for p in w["points"]:
        assert _WATCH_OK.match(p["text"]) or p["text"].startswith("The next earnings"), p["text"]
        assert not advice_flags(p["text"])


# ── I4 failure backoff ───────────────────────────────────────────────────────

class Clock:
    t = 1_000_000.0


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    c.t = 1_000_000.0
    monkeypatch.setattr(si.time, "time", lambda: c.t)
    return c


def test_i4_invalid_output_cached_24h_and_stops_after_three(rows, cache, clock):
    llm = FakeLLM("not json")
    kw = dict(signed_in=True, before_llm=lambda: True, llm_factory=lambda: llm)
    _get(rows, **kw)
    assert llm.calls == 1
    clock.t += 3600 * 23
    d = _get(rows, **kw)
    assert llm.calls == 1 and d["generator"]["fallback_reason"] == "invalid_output"
    for attempt in (2, 3):
        clock.t += 3600 * 25
        _get(rows, **kw)
        assert llm.calls == attempt
    clock.t += 3600 * 24 * 10
    _get(rows, **kw)
    assert llm.calls == 3                                  # stopped until the fingerprint changes
    key = next(k for k in cache if k.endswith(":fail"))
    assert json.loads(cache[key])["invalid"] == 3
    newer = [dict(rows[0], filed_date="2026-09-01")] + rows[1:]
    _get(newer, **kw)
    assert llm.calls == 4                                  # new filing: allowed again


def test_i4_model_error_backs_off_15m_15m_then_6h(rows, cache, clock):
    llm = FakeLLM(RuntimeError("boom"))
    kw = dict(signed_in=True, before_llm=lambda: True, llm_factory=lambda: llm)
    _get(rows, **kw)
    clock.t += 14 * 60
    _get(rows, **kw)
    assert llm.calls == 1
    clock.t += 2 * 60
    _get(rows, **kw)
    assert llm.calls == 2
    clock.t += 16 * 60
    _get(rows, **kw)
    assert llm.calls == 3
    clock.t += 3 * 3600
    _get(rows, **kw)
    assert llm.calls == 3                                  # third failure: 6 hours
    clock.t += 3 * 3600 + 60
    _get(rows, **kw)
    assert llm.calls == 4


# ── I6 single flight ─────────────────────────────────────────────────────────

class SlowLLM(FakeLLM):
    async def ainvoke(self, messages):
        self.calls += 1
        await asyncio.sleep(0.05)
        return SimpleNamespace(content=json.dumps(GOOD))


def test_i6_concurrent_requests_make_one_model_call(rows, cache):
    llm = SlowLLM(GOOD)

    async def go():
        return await asyncio.gather(*[
            si.get_insights("EXM", rows, COMPANY, signed_in=True, before_llm=lambda: True, llm_factory=lambda: llm,
                            risk_loader=_loader, events_loader=_events) for _ in range(4)])
    docs = run(go())
    assert llm.calls == 1 and all(d["generator"]["kind"] == "ai" for d in docs)
    assert si._flights == {}                                # no leaked locks


def test_i6_lock_survives_while_waiters_exist():
    async def go():
        seen = []

        async def user(i):
            async with si._flight("k"):
                seen.append(len(si._flights))
                await asyncio.sleep(0.01)
        await asyncio.gather(*[user(i) for i in range(5)])
        return seen
    seen = run(go())
    assert all(n == 1 for n in seen) and si._flights == {}


def test_i6_redis_lease_held_by_other_worker_means_no_second_call(rows, cache, monkeypatch):
    class Cli:
        def __init__(self):
            self.kv = {}

        def set(self, k, v, nx=False, ex=None):
            if nx and k in self.kv:
                return False
            self.kv[k] = v
            return True

        def get(self, k):
            return self.kv.get(k)

        def delete(self, k):
            self.kv.pop(k, None)
    cli = Cli()
    monkeypatch.setattr(ai_guard, "_redis_client", lambda: cli)
    monkeypatch.setattr(si, "LEASE_WAIT_S", 0.05)

    async def nosleep(_):
        return None
    monkeypatch.setattr(si.asyncio, "sleep", nosleep)
    inp = build_inputs("EXM", rows, COMPANY)
    cli.kv[ai_guard._k("lease", si.cache_key(inp))] = "other-worker"
    llm = FakeLLM(GOOD)
    doc = _get(rows, signed_in=True, before_llm=lambda: True, llm_factory=lambda: llm)
    assert llm.calls == 0 and doc["generator"]["kind"] == "data"
    cli.kv.clear()
    _get(rows, signed_in=True, before_llm=lambda: True, llm_factory=lambda: llm)
    assert llm.calls == 1 and not cli.kv                    # lease released after the call


# ── M2 / M12 / M1 ────────────────────────────────────────────────────────────

def test_m2_risk_index_outage_is_not_pinned_for_days(rows, cache):
    async def down(sym):
        raise RuntimeError("index down")
    llm = FakeLLM(GOOD)
    _get(rows, signed_in=True, before_llm=lambda: True, llm_factory=lambda: llm, risk_loader=down)
    key = next(k for k in cache if k.startswith("stock_insights:v"))
    assert cache["_ttls"][key] == si.RISK_FAILED_TTL_S


def test_m12_preview_has_no_validation_counts(rows, cache):
    llm = FakeLLM(GOOD)
    _get(rows, signed_in=True, before_llm=lambda: True, llm_factory=lambda: llm)
    pre = _get(rows, signed_in=False, llm_factory=lambda: llm)
    assert "validation" not in pre["generator"]
    full = _get(rows, signed_in=True, before_llm=lambda: True, llm_factory=lambda: llm)
    assert "validation" in full["generator"]


def test_m1_client_built_once_per_generation(rows, cache):
    built = []

    def factory():
        built.append(1)
        return FakeLLM(GOOD)
    _get(rows, signed_in=True, before_llm=lambda: True, llm_factory=factory)
    assert len(built) == 1


# ── real spend guard ─────────────────────────────────────────────────────────

class GuardedChat(BaseChatModel):
    model: str = "claude-haiku-4-5-20251001"

    @property
    def _llm_type(self):
        return "fake"

    def _generate(self, messages, stop=None, run_manager=None, **kw):
        msg = AIMessage(content=json.dumps(GOOD),
                        usage_metadata={"input_tokens": 3000, "output_tokens": 600, "total_tokens": 3600})
        return ChatResult(generations=[ChatGeneration(message=msg)])


def test_spend_guard_records_one_event_for_the_requesting_user(rows, cache):
    events = []
    ai_guard.set_persist_sink(events.append)
    ctxs = []

    def before():
        ctx = ai_guard.GuardContext(feature=si.FEATURE, user_id=42, tier="free", ip="10.0.0.9")
        ai_guard.admit_request(ctx)
        ai_guard.set_context(ctx)
        ctxs.append(ctx)
        return True

    def factory():       # context is resolved at call time (callback with ctx=None), like the real factory
        return GuardedChat(callbacks=[ai_guard.GuardCallbackHandler("anthropic", "claude-haiku-4-5-20251001", 1024)])
    d1 = _get(rows, signed_in=True, before_llm=before, llm_factory=factory)
    d2 = _get(rows, signed_in=True, before_llm=before, llm_factory=factory)
    assert d1["generator"]["kind"] == "ai" and d2["generator"]["kind"] == "ai"
    mine = [e for e in events if e["feature"] == "sec_insights"]
    assert len(mine) == 1 and mine[0]["user_id"] == 42 and mine[0]["input_tokens"] == 3000
    assert len(ctxs) == 1                                   # second view hit the cache: no admission


# ── signed-in API: 403 / 429 / 503 map to the deterministic document ─────────

@pytest.fixture
def api(monkeypatch, cache):
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng, tables=[Symbol.__table__, CompanyEDGAR.__table__, FinancialStatement.__table__])
    db = sessionmaker(bind=eng)()
    db.add(Symbol(id=1, symbol="EXM", name="Example Corp", asset_type="Equity"))
    fields = {c.name for c in FinancialStatement.__table__.columns}
    for r in sample_rows():
        db.add(FinancialStatement(symbol_id=1, cik="320193", **{k: v for k, v in r.items() if k in fields}))
    db.commit()
    from app.api import research
    from app.api.auth import get_current_user
    from app.db.database import get_db
    user = SimpleNamespace(id=7, is_active=True, is_verified=True)
    app = FastAPI()
    app.include_router(research.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    monkeypatch.setattr("app.api.ai_quota.resolve_tier", lambda db, u: "free")
    monkeypatch.setattr("app.services.account_controls.get_controls", lambda db, uid: None)
    monkeypatch.setattr("app.api.ai_quota._require_verified", lambda: True)

    async def no_risks(sym):
        return []
    monkeypatch.setattr(si, "load_risk_chunks", no_risks)
    monkeypatch.setattr(si, "load_events", _events)
    monkeypatch.setattr(si, "default_llm_factory", lambda: FakeLLM(GOOD))
    return SimpleNamespace(client=TestClient(app), user=user, db=db)


def _call(api):
    r = api.client.get("/api/v1/research/EXM/ai-insights")
    assert r.status_code == 200
    return r.json()


def test_api_unverified_user_gets_deterministic_document(api, monkeypatch):
    api.user.is_verified = False
    d = _call(api)
    assert d["generator"]["kind"] == "data" and d["generator"]["fallback_reason"] == "not_verified"
    assert d["access"]["level"] == "full" and d["requires_login"] is False


@pytest.mark.parametrize("code,reason", [(429, "rpm"), (503, "budget")])
def test_api_quota_errors_get_deterministic_document(api, monkeypatch, code, reason):
    def deny(ctx):
        raise ai_guard.AIQuotaError(code, "nope", reason)
    monkeypatch.setattr(ai_guard, "admit_request", deny)
    d = _call(api)
    assert d["generator"]["kind"] == "data" and d["generator"]["fallback_reason"] == "ai_limit"
    assert all(s["status"] != "locked" for s in d["sections"])


def test_api_verified_user_with_quota_generates_once(api, monkeypatch):
    admitted = []
    monkeypatch.setattr(ai_guard, "admit_request", lambda ctx: admitted.append(ctx.user_id))
    monkeypatch.setattr(ai_guard, "set_context", lambda ctx: None)
    first, second = _call(api), _call(api)
    assert first["generator"]["kind"] == "ai" and second["generator"]["kind"] == "ai"
    assert admitted == [7]
