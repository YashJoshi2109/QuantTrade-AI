"""Per-feed TTLs for the dashboard intelligence feeds (/api/v1/monitor/*)."""
from app.middleware import redis_cache as rc


def _ttl(path, status, monkeypatch):
    monkeypatch.setattr(rc, "_get_market_status", lambda: status)
    return rc._get_ttl(path)


def test_fast_feeds_have_short_ttls_during_market_hours(monkeypatch):
    assert _ttl("/api/v1/monitor/commodities", "open", monkeypatch) == 30
    assert _ttl("/api/v1/monitor/polymarket-finance", "open", monkeypatch) == 60
    assert _ttl("/api/v1/monitor/market-radar", "open", monkeypatch) == 120


def test_always_on_feeds_ignore_the_closed_market_multiplier(monkeypatch):
    # Crypto, prediction markets, trade news and internet outages move on weekends too.
    assert _ttl("/api/v1/monitor/commodities", "closed", monkeypatch) == 30
    assert _ttl("/api/v1/monitor/polymarket-finance", "closed", monkeypatch) == 60
    assert _ttl("/api/v1/monitor/trade-policy", "closed", monkeypatch) == 300
    assert _ttl("/api/v1/monitor/internet-outages", "closed", monkeypatch) == 120


def test_slow_official_data_keeps_long_ttls(monkeypatch):
    assert _ttl("/api/v1/monitor/economic-indicators", "open", monkeypatch) == 600
    assert _ttl("/api/v1/monitor/energy-data", "open", monkeypatch) == 600
    # Market-hours sources still back off when the market is closed.
    assert _ttl("/api/v1/monitor/market-radar", "closed", monkeypatch) == 600


def test_other_monitor_paths_keep_the_old_default(monkeypatch):
    assert _ttl("/api/v1/monitor/continent-news", "open", monkeypatch) == 120
