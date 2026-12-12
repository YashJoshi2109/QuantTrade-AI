"""The REST core shared by the web Alpaca client and the offline pipeline.

Pins the web client's request (URL, auth headers, timeout, paging) to what it
sent before the core was extracted, and proves the import boundaries: the core
loads no application settings, the offline provider loads none either, and
nothing under ``app/`` imports the offline ``data`` package.
"""
from __future__ import annotations

import ast
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from app.services import alpaca_client as ac
from app.services import alpaca_rest as rest

BACKEND = Path(__file__).resolve().parents[1]


class Resp:
    def __init__(self, status=200, body=None, headers=None, text=""):
        self.status_code, self._body, self.headers, self.text = status, body, headers or {}, text

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setattr(ac.settings, "ALPACA_API_KEY", "PKTEST")
    monkeypatch.setattr(ac.settings, "ALPACA_SECRET_KEY", "secret")


# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------

def test_core_get_sends_auth_headers_and_keeps_status_and_headers():
    seen = {}

    def get(url, params=None, timeout=None, headers=None):
        seen.update(url=url, params=params, timeout=timeout, headers=headers)
        return Resp(200, {"bars": {}}, {"X-RateLimit-Remaining": "199"})

    res = rest.data_get_response("/v2/stocks/bars", {"symbols": "A"}, api_key="K", secret_key="S", http_get=get)
    assert seen == {"url": "https://data.alpaca.markets/v2/stocks/bars", "params": {"symbols": "A"},
                    "timeout": 8.0, "headers": {"APCA-API-KEY-ID": "K", "APCA-API-SECRET-KEY": "S"}}
    assert res.ok and res.status == 200 and res.body == {"bars": {}}
    assert res.headers == {"x-ratelimit-remaining": "199"}


def test_core_get_reports_failures_without_raising():
    def boom(*a, **k):
        raise TimeoutError("slow")

    res = rest.data_get_response("/x", {}, api_key="K", secret_key="S", http_get=boom)
    assert res.status is None and not res.ok and "TimeoutError" in res.error
    res = rest.data_get_response("/x", {}, api_key="K", secret_key="S",
                                 http_get=lambda *a, **k: Resp(429, {"message": "too many requests."}))
    assert res.status == 429 and not res.ok and res.error == "too many requests."
    res = rest.data_get_response("/x", {}, api_key="K", secret_key="S", http_get=lambda *a, **k: Resp(200, None))
    assert res.status == 200 and not res.ok and "invalid JSON" in res.error
    res = rest.data_get_response("/x", {}, api_key="K", secret_key="S",
                                 http_get=lambda *a, **k: Resp(502, None, text="bad gateway"))
    assert res.status == 502 and res.error == "bad gateway"


def test_iter_pages_follows_the_token_and_stops():
    seen = []

    def fetch(params):
        seen.append(dict(params))
        n = len(seen)
        return {"n": n, "next_page_token": f"t{n}" if n < 3 else None}

    pages = list(rest.iter_pages(fetch, {"a": 1}, max_pages=10, token_of=lambda b: b["next_page_token"]))
    assert [p["n"] for p in pages] == [1, 2, 3]
    assert seen == [{"a": 1}, {"a": 1, "page_token": "t1"}, {"a": 1, "page_token": "t2"}]

    seen.clear()
    capped = list(rest.iter_pages(lambda p: {"next_page_token": "more"}, {}, max_pages=2,
                                  token_of=lambda b: b["next_page_token"]))
    assert len(capped) == 2
    assert list(rest.iter_pages(lambda p: None, {}, max_pages=5, token_of=lambda b: (b or {}).get("x"))) == [None]


# ---------------------------------------------------------------------------
# Web client behaviour is unchanged
# ---------------------------------------------------------------------------

def test_web_data_get_sends_the_same_request_as_before(keys):
    with patch("httpx.get", return_value=Resp(200, {"trade": {"p": 1.0}})) as get:
        assert ac._data_get("/v2/stocks/NVDA/trades/latest", {"feed": "iex"}) == {"trade": {"p": 1.0}}
    get.assert_called_once_with(
        "https://data.alpaca.markets/v2/stocks/NVDA/trades/latest", params={"feed": "iex"}, timeout=8.0,
        headers={"APCA-API-KEY-ID": "PKTEST", "APCA-API-SECRET-KEY": "secret"})


@pytest.mark.parametrize("response", [Resp(404, {"message": "not found"}), Resp(429, {"message": "slow down"}),
                                      Resp(500, None), Resp(200, None)])
def test_web_data_get_still_returns_none_on_any_failure(keys, response):
    with patch("httpx.get", return_value=response):
        assert ac._data_get("/v2/stocks/bars", {}) is None


def test_web_data_get_still_swallows_transport_errors_and_needs_keys(keys, monkeypatch):
    with patch("httpx.get", side_effect=ConnectionError("down")):
        assert ac._data_get("/v2/stocks/bars", {}) is None
    monkeypatch.setattr(ac.settings, "ALPACA_API_KEY", None)
    with patch("httpx.get") as get:
        assert ac._data_get("/v2/stocks/bars", {}) is None
    get.assert_not_called()


def test_web_daily_history_still_pages_and_defaults_to_adjusted(keys):
    calls = []

    def fake(path, params):
        calls.append((path, dict(params)))
        if "page_token" not in params:
            return {"bars": [{"t": "2024-01-02T05:00:00Z", "o": 1, "h": 2, "l": 1, "c": 1.5, "v": 10}],
                    "next_page_token": "abc"}
        return {"bars": [{"t": "2024-01-03T05:00:00Z", "o": 2, "h": 3, "l": 2, "c": 2.5, "v": 20}],
                "next_page_token": None}

    with patch.object(ac, "_data_get", fake):
        df = ac.AlpacaClient().get_daily_history_sip("nvda", datetime(2024, 1, 1), datetime(2024, 1, 10))
    assert [c[0] for c in calls] == ["/v2/stocks/NVDA/bars"] * 2
    assert calls[0][1] == {"timeframe": "1Day", "feed": "sip", "adjustment": "all", "limit": 10000,
                           "start": "2024-01-01T00:00:00Z", "end": "2024-01-10T00:00:00Z"}
    assert calls[1][1] == dict(calls[0][1], page_token="abc")
    assert list(df["close"]) == [1.5, 2.5] and list(df.columns) == ["open", "high", "low", "close", "volume"]


def test_web_daily_history_stops_on_a_failed_page_and_caps_at_20(keys):
    n = {"calls": 0}

    def endless(path, params):
        n["calls"] += 1
        return {"bars": [], "next_page_token": "again"}

    with patch.object(ac, "_data_get", endless):
        assert ac.AlpacaClient().get_daily_history_sip("NVDA", datetime(2024, 1, 1), datetime(2024, 1, 10)).empty
    assert n["calls"] == 20
    with patch.object(ac, "_data_get", lambda path, params: None):
        end = datetime.now(timezone.utc) - timedelta(days=1)
        assert ac.AlpacaClient().get_daily_history_sip("NVDA", end - timedelta(days=5), end).empty


def test_web_module_keeps_its_public_names():
    assert ac.ALPACA_DATA_URL == "https://data.alpaca.markets" == rest.ALPACA_DATA_URL
    assert callable(ac._data_get) and callable(ac._latest_iex_trade) and ac.alpaca_client is not None


# ---------------------------------------------------------------------------
# Import boundaries
# ---------------------------------------------------------------------------

def _loaded_after(statement: str) -> set:
    code = f"import sys\n{statement}\nprint('\\n'.join(sorted(sys.modules)))"
    out = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return set(out.stdout.split())


def test_the_core_loads_no_application_settings_database_or_scheduler():
    loaded = _loaded_after("import app.services.alpaca_rest")
    for heavy in ("app.config", "app.db.database", "sqlalchemy", "redis", "apscheduler", "pandas", "fastapi"):
        assert heavy not in loaded, heavy


def test_importing_the_offline_provider_starts_nothing_from_the_web_app():
    loaded = _loaded_after("import data.providers.ohlcv.alpaca")
    for heavy in ("app.config", "app.db.database", "app.main", "app.services.alpaca_client", "sqlalchemy",
                  "redis", "apscheduler", "fastapi"):
        assert heavy not in loaded, heavy
    assert "app.services.alpaca_rest" in loaded


def test_nothing_in_the_web_app_imports_the_offline_pipeline():
    offenders = []
    for path in (BACKEND / "app").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for name in names:
                if name == "data" or name.startswith("data."):
                    offenders.append(f"{path.relative_to(BACKEND)}: {name}")
    assert offenders == []
