"""FMP budget: calls the guard did not make still use it up, processes cannot
overshoot it, and it resets at 00:00 UTC. No network."""
from __future__ import annotations

import json
import pathlib
import re
from datetime import datetime, timezone

import pytest
import requests

from app.config import settings
from app.services import fmp_guard as fg
from app.services import provider_meter as pm

NOW = 1_800_000_000.0   # 2027-01-15 08:00 UTC
QUOTE = [{"symbol": "AAPL", "price": 190.5}]
LIMIT_BODY = {"Error Message": "Limit Reach . Please upgrade your plan or visit our documentation"}


class Resp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload
        self.headers = {}
        self.content = json.dumps(payload).encode()

    def json(self):
        return self._payload


class FakeHTTP:
    def __init__(self, resp):
        self.resp = resp
        self.calls = []

    def __call__(self, url, params=None, timeout=None, **kw):
        self.calls.append((url, dict(params or {})))
        return self.resp


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-key", raising=False)


@pytest.fixture
def guard():
    return fg.FMPGuard(store=fg.MemoryStore(), clock=lambda: NOW)


def _http(monkeypatch, resp):
    fake = FakeHTTP(resp)
    monkeypatch.setattr(requests, "get", fake)
    return fake


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def test_meter_daily_prefix_matches_provider_meter():
    assert fg.METER_DAILY_PREFIX == pm.REDIS_DAILY
    assert ("financialmodelingprep.com", fg.METER_PROVIDER) in pm.HOST_PROVIDERS


def test_metered_calls_from_other_paths_count_against_the_budget(monkeypatch, key, guard):
    # 2026-11-28: the meter counted 392 FMP calls (most made before the guard
    # was deployed) while the guard's own counter said 106, so the guard kept
    # calling FMP although the status page said the quota was used up.
    monkeypatch.setenv("FMP_DAILY_BUDGET", "5")
    guard.store.hincr(fg.METER_DAILY_PREFIX + _day(NOW), "fmp", 5)
    http = _http(monkeypatch, Resp(200, QUOTE))
    assert guard.get_json("quote", {"symbol": "AAPL"}, ttl=60) is None
    assert http.calls == []
    st = guard.state()
    assert st["open"] and st["reason"] == fg.QUOTA and st["calls_today"] == 5
    assert st["until"] == fg.next_utc_midnight(NOW)


def test_metered_calls_from_yesterday_do_not_count(monkeypatch, key, guard):
    monkeypatch.setenv("FMP_DAILY_BUDGET", "5")
    guard.store.hincr(fg.METER_DAILY_PREFIX + _day(NOW - 86400), "fmp", 500)
    http = _http(monkeypatch, Resp(200, QUOTE))
    assert guard.get_json("quote", {"symbol": "AAPL"}, ttl=60) == QUOTE
    assert len(http.calls) == 1


def test_unpublished_local_meter_calls_count(monkeypatch, key):
    clock = lambda: NOW  # noqa: E731
    m = pm.ProviderMeter(clock=clock)
    for _ in range(3):
        m.record("fmp", True, 50, status=200)
    monkeypatch.setattr(pm, "meter", m)
    monkeypatch.setenv("FMP_DAILY_BUDGET", "3")
    g = fg.FMPGuard(store=fg.MemoryStore(), clock=clock)
    http = _http(monkeypatch, Resp(200, QUOTE))
    assert g.get_json("quote", {"symbol": "AAPL"}, ttl=60) is None
    assert http.calls == [] and g.state()["reason"] == fg.QUOTA


def test_meter_and_guard_counts_overlap_not_add(monkeypatch, key, guard):
    for _ in range(4):
        guard._count_call()
    guard.store.hincr(fg.METER_DAILY_PREFIX + _day(NOW), "fmp", 4)
    assert guard.calls_today() == 4


def test_two_processes_cannot_overshoot_the_budget(monkeypatch, key):
    monkeypatch.setenv("FMP_DAILY_BUDGET", "3")
    store = fg.MemoryStore()
    a = fg.FMPGuard(store=store, clock=lambda: NOW)
    b = fg.FMPGuard(store=store, clock=lambda: NOW)
    http = _http(monkeypatch, Resp(200, QUOTE))
    for i in range(6):
        (a if i % 2 else b).get_json("quote", {"symbol": f"S{i}"}, ttl=60)
    assert len(http.calls) == 3
    assert a.is_open(force_shared=True) and b.is_open(force_shared=True)


def test_no_call_after_the_breaker_opens(monkeypatch, key, guard):
    http = _http(monkeypatch, Resp(429, LIMIT_BODY))
    guard.get_json("quote", {"symbol": "AAPL"}, ttl=60)
    for s in ("MSFT", "NVDA", "TSLA"):
        assert guard.get_json("quote", {"symbol": s}, ttl=60) is None
    assert len(http.calls) == 1 and guard.stats["skipped"] == 3


def test_quota_resets_at_utc_midnight(monkeypatch, key):
    monkeypatch.setenv("FMP_DAILY_BUDGET", "1")
    midnight = fg.next_utc_midnight(NOW)
    t = {"now": midnight - 10}
    g = fg.FMPGuard(store=fg.MemoryStore(), clock=lambda: t["now"])
    http = _http(monkeypatch, Resp(200, QUOTE))
    g.get_json("quote", {"symbol": "A"}, ttl=1)
    assert g.get_json("quote", {"symbol": "B"}, ttl=1) is None
    assert g.state()["until"] == midnight
    t["now"] = midnight + 1
    assert g.calls_today() == 0
    assert g.get_json("quote", {"symbol": "B"}, ttl=1) == QUOTE
    assert len(http.calls) == 2


# Source-code scan for the FMP host (not URL validation).
_FMP_HOST_RE = re.compile(r"financialmodelingprep\.com")


def test_backend_never_calls_fmp_outside_the_guard():
    root = pathlib.Path(fg.__file__).resolve().parents[1]
    hits = sorted(str(p.relative_to(root)) for p in root.rglob("*.py")
                  if _FMP_HOST_RE.search(p.read_text(errors="ignore")))
    # fmp_guard makes the calls; provider_meter only maps the host to "fmp";
    # fmp_client keeps a base-URL constant but calls through the guard.
    assert hits == ["services/fmp_client.py", "services/fmp_guard.py", "services/provider_meter.py"]
