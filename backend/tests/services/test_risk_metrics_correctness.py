"""Risk metrics correctness: date-aligned beta, explicit unavailable beta,
route ordering for /risk/portfolio, and no fabricated Sharpe ratio."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import risk as risk_api
from app.db.database import get_db
from app.services import comprehensive_analysis as ca
from app.services import risk_scorer as rs
from app.services.risk_scorer import RiskScorer


def _frame(dates, closes):
    return pd.DataFrame({"close": closes}, index=pd.DatetimeIndex(dates, tz="UTC"))


def _patch_prices(monkeypatch, stock_df, market_df):
    def fake(db, symbol_id, limit=500):
        return stock_df if symbol_id == 1 else market_df

    monkeypatch.setattr(rs.IndicatorService, "get_price_dataframe", staticmethod(fake))
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(id=2)
    return db


def _series(n=120, seed=7):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2024-01-01", periods=n)
    mret = rng.normal(0.0004, 0.01, n)
    market = 100 * np.cumprod(1 + mret)
    return dates, market, mret


def test_beta_aligns_on_dates_not_position(monkeypatch):
    dates, market, mret = _series()
    # stock return is exactly 1.5x market return each day
    stock = 50 * np.cumprod(1 + 1.5 * mret)
    # stock is missing 10 sessions in the middle (halt / provider gap)
    keep = np.ones(len(dates), bool)
    keep[50:60] = False
    stock_df = _frame(dates[keep], stock[keep])
    market_df = _frame(dates, market)
    db = _patch_prices(monkeypatch, stock_df, market_df)

    beta = RiskScorer.calculate_beta(db, 1)
    # Hand computation: only days whose previous session also exists in both
    # series give comparable returns; there 1.5x relation holds up to the
    # (daily compounding) identity, so beta is exactly 1.5.
    assert beta == pytest.approx(1.5, abs=1e-3)

    # Position alignment (old behaviour) is clearly wrong on this data.
    sr = stock_df["close"].pct_change().dropna().values
    mr = market_df["close"].pct_change().dropna().values
    n = min(len(sr), len(mr))
    old = np.cov(sr[-n:], mr[-n:])[0][1] / np.var(mr[-n:])
    assert abs(old - 1.5) > 0.2


def test_beta_uses_consistent_degrees_of_freedom(monkeypatch):
    dates, market, mret = _series(60)
    stock = 50 * np.cumprod(1 + 0.8 * mret)
    db = _patch_prices(monkeypatch, _frame(dates, stock), _frame(dates, market))
    # ddof=1 / ddof=1 gives the exact slope 0.8; mixed ddof would give 0.8*(n-1)/n
    assert RiskScorer.calculate_beta(db, 1) == pytest.approx(0.8, abs=1e-3)


def test_beta_unavailable_is_none_with_reason(monkeypatch):
    dates, market, _ = _series(60)
    # too little stock history
    db = _patch_prices(monkeypatch, _frame(dates[:10], market[:10]), _frame(dates, market))
    beta, reason = RiskScorer.calculate_beta_with_reason(db, 1)
    assert beta is None and "history" in reason
    assert RiskScorer.calculate_beta(db, 1) is None

    # no benchmark symbol
    db2 = MagicMock()
    db2.query.return_value.filter.return_value.first.return_value = None
    monkeypatch.setattr(
        rs.IndicatorService, "get_price_dataframe",
        staticmethod(lambda db, sid, limit=500: _frame(dates, market)),
    )
    beta, reason = RiskScorer.calculate_beta_with_reason(db2, 1)
    assert beta is None and "benchmark" in reason.lower()


def test_beta_no_overlap_is_none(monkeypatch):
    d1 = pd.bdate_range("2023-01-02", periods=60)
    d2 = pd.bdate_range("2024-06-03", periods=60)
    px = np.linspace(100, 110, 60)
    db = _patch_prices(monkeypatch, _frame(d1, px), _frame(d2, px))
    beta, reason = RiskScorer.calculate_beta_with_reason(db, 1)
    assert beta is None and reason


def test_risk_score_omits_beta_component_and_discloses(monkeypatch):
    monkeypatch.setattr(RiskScorer, "calculate_volatility", staticmethod(lambda *a, **k: 10.0))
    monkeypatch.setattr(RiskScorer, "calculate_max_drawdown", staticmethod(lambda *a, **k: 10.0))
    monkeypatch.setattr(
        RiskScorer, "calculate_beta_with_reason",
        staticmethod(lambda *a, **k: (None, "insufficient overlapping history")),
    )
    monkeypatch.setattr(
        rs.IndicatorService, "get_all_indicators", staticmethod(lambda db, sid: {"rsi": 50})
    )
    out = RiskScorer.calculate_risk_score(MagicMock(), 1)
    assert out["factors"]["beta"] is None
    assert out["factors"]["beta_unavailable_reason"] == "insufficient overlapping history"
    assert out["breakdown"]["beta_contribution"] is None
    assert out["scoring"]["omitted_components"] == ["beta"]
    assert out["scoring"]["max_points_used"] == 80
    # vol 20 + dd 15 + momentum 0 = 35 of 80 -> rescaled to 43.75
    assert out["risk_score"] == pytest.approx(43.75, abs=0.01)


def test_risk_score_with_beta_unchanged(monkeypatch):
    monkeypatch.setattr(RiskScorer, "calculate_volatility", staticmethod(lambda *a, **k: 10.0))
    monkeypatch.setattr(RiskScorer, "calculate_max_drawdown", staticmethod(lambda *a, **k: 10.0))
    monkeypatch.setattr(
        RiskScorer, "calculate_beta_with_reason", staticmethod(lambda *a, **k: (1.5, None))
    )
    monkeypatch.setattr(
        rs.IndicatorService, "get_all_indicators", staticmethod(lambda db, sid: {"rsi": 50})
    )
    out = RiskScorer.calculate_risk_score(MagicMock(), 1)
    assert out["risk_score"] == pytest.approx(40.0)  # 20 + 15 + 5 + 0
    assert out["scoring"]["omitted_components"] == []


def test_portfolio_route_reaches_portfolio_handler():
    app = FastAPI()
    app.include_router(risk_api.router, prefix="/api/v1")
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    r = client.get("/api/v1/risk/portfolio?user_id=u1")
    assert r.status_code == 200
    assert r.json()["user_id"] == "u1"
    assert "portfolio_risk_score" in r.json()
    db.query.assert_not_called()  # the symbol handler would have queried Symbol


def test_sharpe_not_fabricated_from_capm():
    base = {"factors": {"volatility": 20.0, "max_drawdown": 10.0, "beta": 1.2}}
    out = ca._compute_enhanced_risk(base, {}, annualized_return=None)["enhanced"]
    assert out["sharpe_ratio"] is None
    assert out["sharpe_unavailable_reason"]
    measured = ca._compute_enhanced_risk(base, {}, annualized_return=0.143)["enhanced"]
    assert measured["sharpe_ratio"] == pytest.approx((0.143 - 0.043) / 0.20, abs=0.01)


def test_enhanced_risk_beta_unavailable_passthrough():
    base = {"factors": {"volatility": 20.0, "max_drawdown": 10.0, "beta": None,
                        "beta_unavailable_reason": "no benchmark"}}
    enh = ca._compute_enhanced_risk(base, {}, annualized_return=0.1)["enhanced"]
    assert enh["beta"] is None
    assert enh["beta_unavailable_reason"] == "no benchmark"
