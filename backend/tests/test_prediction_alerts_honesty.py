"""A realised session move must never be presented as a prediction."""
import asyncio
from unittest.mock import patch, MagicMock, AsyncMock

import app.api.enhanced_endpoints as ee


def _quote_cache(quotes):
    cache = MagicMock()

    async def get_quote(sym, force_refresh=False):
        return quotes.get(sym, {"unavailable": True})

    cache.get_quote = AsyncMock(side_effect=get_quote)
    return cache


def _run(quotes, promoted=False, payload=None):
    syms = list(quotes)
    with patch.object(ee, "_alert_symbols_and_names", return_value=(syms, {s: None for s in syms})), \
         patch.object(ee, "QuoteCacheService", return_value=_quote_cache(quotes)), \
         patch.object(ee, "ml_model_promoted", return_value=promoted), \
         patch.object(ee, "fetch_stock_prediction_payload", return_value=payload):
        return asyncio.run(
            ee.get_prediction_alerts(
                min_confidence=0.65, min_abs_return=2.0, max_symbols=12,
                current_user=None, db=MagicMock(),
            )
        )


def test_unpromoted_items_are_session_moves_without_forecast_fields():
    out = _run({"NVDA": {"change_percent": 3.0}, "AAPL": {"change_percent": -1.2}})
    assert {a.symbol for a in out} == {"NVDA", "AAPL"}
    for a in out:
        assert a.kind == "session_move"
        assert a.confidence is None
        assert a.expected_return is None
        assert a.change_percent is not None


def test_old_confidence_formula_is_gone():
    out = _run({"NVDA": {"change_percent": 3.0}})
    a = out[0]
    assert a.confidence is None and a.expected_return is None
    assert a.change_percent == 3.0
    dumped = a.model_dump() if hasattr(a, "model_dump") else a.dict()
    assert dumped["confidence"] is None
    assert "prediction" not in a.message.lower() and "may " not in a.message.lower()
    assert "up 3.00%" in a.message and "today" in a.message


def test_session_moves_sorted_by_severity_then_size():
    out = _run({"A": {"change_percent": 0.9}, "B": {"change_percent": -3.5}, "C": {"change_percent": 2.0}})
    assert [a.symbol for a in out] == ["B", "C", "A"]


def test_promoted_model_path_unchanged():
    payload = {"predictions": [
        {"direction": "up", "expected_return": 4.5, "confidence": 0.85, "timeframe": "7d"},
        {"direction": "up", "expected_return": 0.5, "confidence": 0.9, "timeframe": "1d"},
    ]}
    out = _run({"NVDA": {"change_percent": 3.0}}, promoted=True, payload=payload)
    assert len(out) == 1
    a = out[0]
    assert a.kind == "model"
    assert a.confidence == 0.85 and a.expected_return == 4.5
    assert a.severity == "high" and a.direction == "UP"
    assert "(model)" in a.message


def test_mixed_model_and_session_moves_sorted_together():
    payload = {"predictions": [
        {"direction": "up", "expected_return": 3.2, "confidence": 0.72, "timeframe": "7d"},  # medium
    ]}

    def payload_for(sym, horizons=None):
        return payload if sym == "NVDA" else None

    quotes = {"NVDA": {"change_percent": 0.1}, "TSLA": {"change_percent": 5.0}, "AMD": {"change_percent": 0.8}}
    syms = list(quotes)
    with patch.object(ee, "_alert_symbols_and_names", return_value=(syms, {s: None for s in syms})), \
         patch.object(ee, "QuoteCacheService", return_value=_quote_cache(quotes)), \
         patch.object(ee, "ml_model_promoted", return_value=True), \
         patch.object(ee, "fetch_stock_prediction_payload", side_effect=payload_for):
        out = asyncio.run(ee.get_prediction_alerts(
            min_confidence=0.65, min_abs_return=2.0, max_symbols=12, current_user=None, db=MagicMock()))
    # high session move first, then the medium model item (confidence), then the low move
    assert [(a.symbol, a.kind) for a in out] == [("TSLA", "session_move"), ("NVDA", "model"), ("AMD", "session_move")]
    assert out[0].confidence is None and out[1].confidence == 0.72


def test_non_finite_change_percent_is_skipped_through_the_real_route():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.db.database import get_db
    from app.api.auth import get_current_user

    quotes = {
        "BAD": {"change_percent": float("nan")},
        "INF": {"change_percent": float("inf")},
        "NVDA": {"change_percent": 3.0, "market_time": "2026-12-01T20:59:00+00:00"},
    }
    app = FastAPI()
    app.include_router(ee.router)
    app.dependency_overrides[get_db] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: None
    route = next(r.path for r in ee.router.routes if r.path.endswith("/alerts/predictions"))
    syms = list(quotes)
    with patch.object(ee, "_alert_symbols_and_names", return_value=(syms, {s: None for s in syms})), \
         patch.object(ee, "QuoteCacheService", return_value=_quote_cache(quotes)), \
         patch.object(ee, "ml_model_promoted", return_value=False):
        resp = TestClient(app).get(route)
    assert resp.status_code == 200
    body = resp.json()
    assert [a["symbol"] for a in body] == ["NVDA"]
    assert body[0]["kind"] == "session_move"
    assert body[0]["confidence"] is None and body[0]["expected_return"] is None
    assert body[0]["session_date"] == "2026-12-01"


def test_session_date_falls_back_to_a_trading_day_when_quote_has_no_market_time():
    out = _run({"NVDA": {"change_percent": 3.0}})
    import re
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", out[0].session_date)
