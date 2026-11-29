"""Semantic answer cache: normalization, equivalence gate, storage rules, invalidation, eval.

Runs on in-memory SQLite with a deterministic hashing embedder (no network)."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from app.models import copilot_answer_cache as store_mod
from app.models.copilot_answer_cache import CopilotAnswerCache, CopilotAnswerCacheEvent
from app.services.copilot import answer_cache as ac
from app.services.copilot import answer_cache_eval as ev
from app.services.copilot.answer_cache import AnswerPayload, RouteContext, normalize_query

AS_OF = datetime(2026, 11, 29, 15, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, t=AS_OF):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def cache(clock):
    engine, c = ev.make_sqlite_cache(ev.HashingEmbedder(), clock=clock)
    yield c
    engine.dispose()
    store_mod.reset_storage_status()


def ctx(lane="market_lookup", tickers=("AAPL",), **kw):
    kw.setdefault("prompt_version", "copilot-v2.0")
    kw.setdefault("model_family", "claude-haiku")
    kw.setdefault("as_of", AS_OF)
    return RouteContext(lane=lane, tickers=list(tickers),
                        ticker_names={t: ev.NAMES[t] for t in tickers if t in ev.NAMES}, **kw)


def ok(text="AAPL trades at $230.10 [quote:AAPL].", **kw):
    kw.setdefault("citations", ["quote:AAPL"])
    kw.setdefault("as_of", AS_OF.isoformat())
    return AnswerPayload(text=text, postcheck_ok=True, numbers_grounded=True, model="haiku", tokens_used=900,
                         **kw)


def rows(c):
    s = c._sessions()()
    try:
        return s.query(CopilotAnswerCache).all()
    finally:
        s.close()


# ── normalization / entities ────────────────────────────────────────────────

def test_paraphrases_normalize_to_same_text_and_entities():
    a = normalize_query("What's Apple's P/E?", ctx())
    b = normalize_query("apple pe ratio", ctx())
    assert a.entities == b.entities and a.key == b.key
    assert a.entities["tickers"] == ["AAPL"] and a.entities["metrics"] == ["pe_ratio"]


@pytest.mark.parametrize("q", ["Apple revenue Q3 2025", "AAPL 3Q25 sales", "apple revenue third quarter of 2025",
                               "AAPL revenue 2025 Q3", "AAPL q3'25 revenue"])
def test_quarter_forms_canonicalize(q):
    assert normalize_query(q, ctx()).entities["periods"] == ["2025-Q3"]


def test_fiscal_year_forms_and_fiscal_vs_calendar():
    fy = {normalize_query(q, ctx()).entities["periods"][0] for q in ["AAPL FY24 eps", "AAPL fiscal 2024 eps",
                                                                     "AAPL fy 2024 eps", "AAPL fiscal year 24 eps"]}
    assert fy == {"FY2024"}
    assert normalize_query("Q3 FY25 revenue", ctx()).entities["periods"] == ["FY2025-Q3"]


def test_relative_period_resolved_against_as_of_in_own_namespace():
    e = normalize_query("MSFT revenue last quarter", ctx(tickers=["MSFT"])).entities
    assert e["periods"] == ["LQ:2026-Q3"]
    later = normalize_query("MSFT revenue last quarter",
                            ctx(tickers=["MSFT"], as_of=datetime(2027, 1, 15, tzinfo=timezone.utc))).entities
    assert later["periods"] == ["LQ:2026-Q4"]


def test_numbers_normalized():
    e1 = normalize_query("apple market cap $3.5T", ctx()).entities
    e2 = normalize_query("apple market cap 3.5 trillion", ctx()).entities
    assert e1["numbers"] == e2["numbers"] == ["3500000000000"]
    assert normalize_query("TSLA up 5 percent", ctx(tickers=["TSLA"])).entities["numbers"] == ["5%"]
    assert normalize_query("1,000 shares", ctx(tickers=[])).entities["numbers"] == ["1000"]


def test_option_legs():
    a = normalize_query("AAPL 150c 12/20", ctx()).entities
    b = normalize_query("Apple $150 call expiring Dec 20", ctx()).entities
    assert a["option_legs"] == b["option_legs"] == [["", "", "150", "call", "__12_20"]]
    put = normalize_query("AAPL 150p 12/20", ctx()).entities
    assert put["option_legs"][0][3] == "put"
    spread = normalize_query("buy 2 AAPL 150 calls and sell 2 AAPL 160 calls Jan 2027", ctx()).entities
    assert spread["option_legs"] == [["buy", "2", "150", "call", "2027_01"], ["sell", "2", "160", "call", "2027_01"]]


def test_negation_polarity_and_bounds():
    assert normalize_query("is AAPL not overvalued", ctx()).entities["negated"] is True
    assert normalize_query("why isn't AAPL up", ctx()).entities["negated"] is True
    assert normalize_query("is AAPL overvalued", ctx()).entities["negated"] is False
    assert normalize_query("should I sell AAPL", ctx()).entities["polarity"] == ["action:-"]
    assert normalize_query("is AAPL overpriced", ctx()).entities["polarity"] == ["valuation:+"]
    assert normalize_query("AAPL above $150", ctx()).entities["polarity"] == ["bound:+"]
    assert normalize_query("AAPL less than $150", ctx()).entities["polarity"] == ["bound:-"]


def test_personal_detection_is_lane_aware():
    assert ac.looks_personal("should I sell my AAPL position", lane="analysis")
    assert ac.looks_personal("how is my portfolio doing", lane="analysis")
    assert not ac.looks_personal("how do I cancel my subscription", lane="site_help")
    assert ac.looks_personal("email me at a@b.co", lane="site_help")


# ── flag + storage ──────────────────────────────────────────────────────────

def test_flag_defaults_off(monkeypatch):
    monkeypatch.delenv("COPILOT_ANSWER_CACHE", raising=False)
    assert ac.cache_enabled() is False
    engine, c = ev.make_sqlite_cache(ev.HashingEmbedder(), enabled=None)
    try:
        assert c.store("AAPL price", ctx(), ok()) is False
        assert c.lookup("AAPL price", ctx()) is None
        assert rows(c) == []
        monkeypatch.setenv("COPILOT_ANSWER_CACHE", "1")
        assert c.store("AAPL price", ctx(), ok()) is True
    finally:
        engine.dispose()


def test_pgvector_unavailable_fails_soft():
    engine = MagicMock()
    engine.dialect.name = "postgresql"
    engine.begin.side_effect = RuntimeError('permission denied to create extension "vector"')
    engine.connect.side_effect = RuntimeError("no")
    try:
        assert store_mod.ensure_answer_cache_storage(engine) is False
        st = store_mod.storage_status()
        assert st["ready"] is False and "pgvector unavailable" in st["reason"]
        c = ac.AnswerCache(session_factory=lambda: None, embedder=ev.HashingEmbedder(), enabled=True)
        assert c.enabled() is False
        assert c.lookup("AAPL price", ctx()) is None
    finally:
        store_mod.reset_storage_status()


def test_mv_helpers_skip_on_sqlite(cache):
    engine = cache._sessions()().get_bind()
    assert store_mod.ensure_daily_mv(engine) is False
    assert store_mod.refresh_answer_cache_daily_mv(engine) is False


# ── store / lookup ──────────────────────────────────────────────────────────

def test_store_then_paraphrase_hits_with_metadata(cache):
    assert cache.store("What's Apple's P/E?", ctx(), ok("AAPL P/E is 35.2 [fund:AAPL].",
                                                        citations=["fund:AAPL"])) is True
    hit = cache.lookup("apple pe ratio", ctx())
    assert hit is not None
    assert hit.answer == "AAPL P/E is 35.2 [fund:AAPL]."
    assert hit.citations == ["fund:AAPL"] and hit.as_of == AS_OF.isoformat()
    assert hit.cache["hit"] is True and hit.cache["similarity"] >= 0.92 and hit.cache["hits"] == 1
    assert cache.lookup("apple pe ratio", ctx()).cache["hits"] == 2
    assert cache.hit_counts()[0]["hits"] == 2


def test_near_miss_rejected_and_counted(cache):
    cache.store("is AAPL overvalued", ctx("analysis"), ok("No."))
    d = cache.explain("is AAPL not overvalued", ctx("analysis"))
    assert d.outcome in ("reject", "miss") and d.answer is None
    cache.threshold = -1.0
    d = cache.explain("is AAPL not overvalued", ctx("analysis"))
    assert d.outcome == "reject" and d.reason == "negation_flip"
    snap = cache.metrics.snapshot()
    assert snap["rejections"] >= 1 and snap["reasons"].get("reject:negation_flip", 0) >= 1


@pytest.mark.parametrize("lane,scope,reason", [
    ("site_action", "shared", "lane_not_cacheable"),
    ("canned", "shared", "lane_not_cacheable"),
    ("portfolio", "shared", "lane_not_shareable"),
    ("account", "shared", "lane_not_shareable"),
    ("bogus_lane", "shared", "lane_not_cacheable"),
    ("analysis", "user:../../x", "bad_scope"),
])
def test_store_refuses_lanes_and_scopes(cache, lane, scope, reason):
    assert cache.store("open my watchlist", ctx(lane, tickers=[], scope=scope), ok()) is False
    assert cache.last_refusal == reason
    assert rows(cache) == []


def test_store_requires_verified_answer(cache):
    assert cache.store("AAPL price", ctx(), AnswerPayload(text="x", postcheck_ok=True)) is False
    assert cache.last_refusal == "not_verified"
    assert cache.store("AAPL price", ctx(), AnswerPayload(text="x", numbers_grounded=True)) is False
    assert cache.store("AAPL price", ctx(), {"text": "x", "postcheck_ok": True, "numbers_grounded": True}) is True


def test_store_refuses_personal_data_in_shared_scope(cache):
    assert cache.store("should I sell my AAPL position", ctx("analysis"), ok()) is False
    assert cache.last_refusal == "personal_data_shared"
    assert cache.store("is NVDA right for me", ctx("analysis", ["NVDA"], personal_data=True), ok()) is False
    assert cache.store("is AAPL overvalued", ctx("analysis"), ok("Your portfolio holds 10 shares.")) is False
    # the same personal question is fine in the user's own scope
    assert cache.store("should I sell my AAPL position", ctx("analysis", scope="user:7"), ok()) is True
    assert cache.lookup("should I sell my AAPL position", ctx("analysis", scope="user:7")) is not None
    assert cache.lookup("should I sell my AAPL position", ctx("analysis", scope="user:8")) is None


def test_requires_prompt_version_and_model_family(cache):
    assert cache.store("AAPL price", ctx(prompt_version=""), ok()) is False
    assert cache.last_refusal == "missing_version"
    cache.store("AAPL price", ctx(), ok())
    assert cache.lookup("AAPL price", ctx(prompt_version="copilot-v2.1")) is None
    assert cache.lookup("AAPL price", ctx(model_family="claude-sonnet")) is None
    assert cache.lookup("AAPL price", ctx()) is not None


def test_embed_model_change_is_a_miss(cache):
    cache.store("AAPL price", ctx(), ok())
    cache.embedder = ev.HashingEmbedder(key="test:hashing-bow:v2")
    assert cache.lookup("AAPL price", ctx()) is None


def test_ttl_by_lane_and_caller(cache, clock):
    cache.store("what plan am I on", ctx("account", tickers=[], scope="user:1"), ok("Pro."))
    assert cache.lookup("what plan am I on", ctx("account", tickers=[], scope="user:1")) is not None
    clock.t = AS_OF + timedelta(seconds=61)
    assert cache.lookup("what plan am I on", ctx("account", tickers=[], scope="user:1")) is None
    clock.t = AS_OF
    cache.store("AAPL price", ctx(ttl_seconds=30), ok())
    clock.t = AS_OF + timedelta(seconds=31)
    assert cache.lookup("AAPL price", ctx()) is None
    assert cache.purge_expired() == 1          # the account row (60s) is not expired yet
    clock.t = AS_OF + timedelta(seconds=61)
    assert cache.purge_expired() == 1
    clock.t = AS_OF
    assert cache.store("AAPL price", ctx(ttl_seconds=0), ok()) is False


def test_lane_threshold_env_override(monkeypatch):
    monkeypatch.setenv("COPILOT_ANSWER_CACHE_THRESHOLD", "0.95")
    monkeypatch.setenv("COPILOT_ANSWER_CACHE_THRESHOLD_SITE_HELP", "0.88")
    monkeypatch.setenv("COPILOT_ANSWER_CACHE_TTL_ANALYSIS", "120")
    assert ac.lane_policy("site_help").threshold == 0.88
    assert ac.lane_policy("analysis").threshold == 0.95
    assert ac.lane_policy("analysis").ttl_seconds == 120
    assert ac.lane_policy("nope") is None


def test_stale_data_version_misses_and_invalidates(cache):
    v1 = {"quote:AAPL": "2026-11-29T15:00"}
    cache.store("AAPL price", ctx(data_versions=v1), ok())
    assert cache.lookup("AAPL price", ctx(data_versions=v1)) is not None
    assert cache.lookup("AAPL price", ctx(data_versions={"quote:AAPL": "2026-11-29T15:05"})) is None
    assert cache.lookup("AAPL price", ctx(data_versions={})) is None
    assert cache.invalidate_data_version("quote:AAPL", "2026-11-29T15:00") == 0
    assert cache.invalidate_data_version("quote:AAPL", "2026-11-29T15:05") == 1
    assert rows(cache) == []


def test_invalidate_by_ticker_and_prompt_version(cache):
    cache.store("AAPL price", ctx(), ok())
    cache.store("MSFT price", ctx(tickers=["MSFT"]), ok())
    cache.store("compare AAPL and NVDA", ctx("analysis", ["AAPL", "NVDA"]), ok())
    assert cache.invalidate_ticker("aapl") == 2
    assert [r.entities["tickers"] for r in rows(cache)] == [["MSFT"]]
    cache.store("what is a covered call", ctx("education", tickers=[], prompt_version="copilot-v1"), ok())
    assert cache.invalidate_prompt_version("copilot-v2.0") == 1
    assert len(rows(cache)) == 1


def test_restore_replaces_same_question(cache):
    cache.store("AAPL price", ctx(), ok("old"))
    cache.store("apple share price", ctx(), ok("new"))   # same normalized text + entities
    assert len(rows(cache)) == 1
    assert cache.lookup("AAPL price", ctx()).answer == "new"


def test_events_persisted_for_daily_view(cache):
    cache.store("AAPL price", ctx(), ok())
    cache.lookup("AAPL price", ctx())
    cache.lookup("MSFT price", ctx(tickers=["MSFT"]))
    s = cache._sessions()()
    try:
        events = sorted(e.event for e in s.query(CopilotAnswerCacheEvent).all())
    finally:
        s.close()
    assert events == ["hit", "miss", "store"]
    hit = cache.metrics.snapshot()
    assert hit["hits"] == 1 and hit["stores"] == 1 and hit["tokens_saved"] == 900


def test_embedder_failure_is_a_miss(cache):
    cache.store("AAPL price", ctx(), ok())

    def boom(_):
        raise RuntimeError("EmbeddingUnavailable")
    boom.key = cache.embed_key
    cache.embedder = boom
    d = cache.explain("AAPL price", ctx())
    assert d.outcome == "miss" and d.reason == "embed_unavailable"
    assert cache.store("MSFT price", ctx(tickers=["MSFT"]), ok()) is False


def test_module_api_uses_default_cache(monkeypatch, cache):
    monkeypatch.setattr(ac, "_default", cache)
    assert ac.store("AAPL price", ctx(), ok()) is None
    assert isinstance(ac.lookup("AAPL price", ctx()), ac.CachedAnswer)


# ── eval set ────────────────────────────────────────────────────────────────

def test_eval_set_near_misses_all_rejected_and_paraphrase_rate():
    pairs = ev.load_pairs()
    assert len(pairs) >= 80
    assert len({p["id"] for p in pairs}) == len(pairs)
    near = [p for p in pairs if p["expect"] == "miss"]
    para = [p for p in pairs if p["expect"] == "hit"]
    assert len(near) >= 40 and len(para) >= 40
    signals = ev.measure(pairs, ev.HashingEmbedder())

    # 1) the gate alone (threshold disabled) rejects every entity-level near-miss
    gate_only = ev.score(signals, threshold=-1.0)
    assert gate_only["gate_only_leaks"] == [], gate_only["gate_only_leaks"]

    # 2) at the production default threshold no near-miss of any kind hits
    prod = ev.score(signals, threshold=ac.DEFAULT_THRESHOLD)
    assert prod["near_miss_rejection_rate"] == 1.0, prod["leaked_ids"]

    # 3) paraphrase hit rate with the hashing test embedder (floor, not a forecast)
    print(f"\nanswer-cache eval: {prod['paraphrase_hits']}/{prod['paraphrases']} paraphrases hit "
          f"({prod['paraphrase_hit_rate']:.1%}) at threshold {ac.DEFAULT_THRESHOLD}; "
          f"{prod['near_misses']}/{prod['near_misses']} near-misses rejected; "
          f"missed: {prod['missed_paraphrase_ids']}")
    assert prod["paraphrase_hit_rate"] >= 0.85
    # every paraphrase passes the gate: misses come only from the embedder
    assert all(s.gate == "ok" for s in signals if s.expect == "hit"), \
        [(s.id, s.gate) for s in signals if s.expect == "hit" and s.gate != "ok"]
