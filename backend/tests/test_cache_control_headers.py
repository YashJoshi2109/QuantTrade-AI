"""Exactly one Cache-Control header, matching the per-feed TTL policy
(app/middleware/redis_cache.py CACHE_PATHS). Two conflicting headers let browsers
keep the dashboard's 30s feeds for 120s."""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.middleware import redis_cache as rc


def _cc(resp):
    return [v.decode() for k, v in resp.headers.raw if k.decode().lower() == "cache-control"]


def test_header_merge_drops_existing_cache_control_case_insensitively():
    merged = rc._with_cache_control({"cache-control": "public, max-age=120", "content-type": "application/json"}, 30)
    assert [k for k in merged if k.lower() == "cache-control"] == ["Cache-Control"]
    assert merged["Cache-Control"] == "public, max-age=30, stale-while-revalidate=60"
    assert merged["content-type"] == "application/json"


def test_cache_control_middleware_uses_feed_ttl(monkeypatch):
    from app.main import CacheControlMiddleware
    monkeypatch.setattr(rc, "_get_market_status", lambda: "closed")
    app = FastAPI()
    app.add_middleware(CacheControlMiddleware)

    @app.get("/api/v1/monitor/commodities")
    def c():
        return {"ok": True}

    @app.get("/api/v1/monitor/market-radar")
    def r():
        return {"ok": True}

    cl = TestClient(app)
    assert _cc(cl.get("/api/v1/monitor/commodities")) == ["public, max-age=30, stale-while-revalidate=60"]   # 24/7 feed
    assert _cc(cl.get("/api/v1/monitor/market-radar")) == ["public, max-age=600, stale-while-revalidate=1200"]  # closed backoff
