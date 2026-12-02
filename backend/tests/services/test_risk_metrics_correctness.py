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


def _patch_components(monkeypatch, vol=(10.0, None), dd=(10.0, None), beta=(1.5, None), rsi=50):
    monkeypatch.setattr(RiskScorer, "calculate_volatility_with_reason", staticmethod(lambda *a, **k: vol))
    monkeypatch.setattr(RiskScorer, "calculate_max_drawdown_with_reason", staticmethod(lambda *a, **k: dd))
    monkeypatch.setattr(RiskScorer, "calculate_beta_with_reason", staticmethod(lambda *a, **k: beta))
    monkeypatch.setattr(
        rs.IndicatorService, "get_all_indicators", staticmethod(lambda db, sid: {"rsi": rsi})
    )


def test_risk_score_with_all_components(monkeypatch):
    _patch_components(monkeypatch)
    out = RiskScorer.calculate_risk_score(MagicMock(), 1)
    assert out["risk_score"] == pytest.approx(40.0)  # 20 + 15 + 5 + 0
    assert out["risk_level"] == "Medium"  # 40 is the Medium threshold
    assert out["unavailable_components"] == []


@pytest.mark.parametrize(
    "kw,name",
    [
        ({"beta": (None, "no benchmark")}, "beta"),
        ({"vol": (None, "short history")}, "volatility"),
        ({"dd": (None, "no bars")}, "max_drawdown"),
        ({"rsi": None}, "rsi"),
    ],
)
def test_risk_score_unavailable_when_any_component_missing(monkeypatch, kw, name):
    _patch_components(monkeypatch, **kw)
    out = RiskScorer.calculate_risk_score(MagicMock(), 1)
    assert out["risk_score"] is None
    assert out["risk_level"] == "unavailable"
    assert [c["component"] for c in out["unavailable_components"]] == [name]
    assert out["unavailable_components"][0]["reason"]
    # measured components are still returned
    measured = {"volatility", "max_drawdown", "beta", "rsi"} - {name}
    for m in measured:
        assert out["factors"][m] is not None
    assert out["factors"][name] is None
    assert out["breakdown"][{"rsi": "momentum", "max_drawdown": "drawdown"}.get(name, name) + "_contribution"] is None


def test_beta_component_capped_at_20(monkeypatch):
    _patch_components(monkeypatch, vol=(0.0, None), dd=(0.0, None), beta=(5.0, None))
    out = RiskScorer.calculate_risk_score(MagicMock(), 1)
    assert out["breakdown"]["beta_contribution"] == 20.0
    assert out["risk_score"] == pytest.approx(20.0)
    _patch_components(monkeypatch, vol=(0.0, None), dd=(0.0, None), beta=(-3.0, None))
    assert RiskScorer.calculate_risk_score(MagicMock(), 1)["breakdown"]["beta_contribution"] == 20.0


def test_volatility_and_drawdown_none_when_data_missing(monkeypatch):
    monkeypatch.setattr(
        rs.IndicatorService, "get_price_dataframe", staticmethod(lambda db, sid, limit=500: pd.DataFrame())
    )
    v, vr = RiskScorer.calculate_volatility_with_reason(MagicMock(), 1)
    d, dr = RiskScorer.calculate_max_drawdown_with_reason(MagicMock(), 1)
    assert v is None and vr and d is None and dr
    assert RiskScorer.calculate_volatility(MagicMock(), 1) is None
    assert RiskScorer.calculate_max_drawdown(MagicMock(), 1) is None
    dates, market, _ = _series(20)
    monkeypatch.setattr(
        rs.IndicatorService, "get_price_dataframe",
        staticmethod(lambda db, sid, limit=500: _frame(dates, market)),
    )
    assert RiskScorer.calculate_volatility(MagicMock(), 1) is None  # 20 < 30 bars


@pytest.mark.parametrize("bad", [0.0, -5.0, float("inf"), float("nan")])
@pytest.mark.parametrize("where", ["stock", "market"])
def test_beta_ignores_bad_prices(monkeypatch, bad, where):
    dates, market, mret = _series(150)
    stock = 50 * np.cumprod(1 + 1.7 * mret)
    stock_px, market_px = stock.copy(), market.copy()
    (stock_px if where == "stock" else market_px)[70] = bad
    db = _patch_prices(monkeypatch, _frame(dates, stock_px), _frame(dates, market_px))
    beta, reason = RiskScorer.calculate_beta_with_reason(db, 1)
    # the bad bar is dropped; returns across the dropped bar are not paired
    assert beta == pytest.approx(1.7, abs=1e-3) and reason is None


def test_beta_none_when_not_finite(monkeypatch):
    dates, market, mret = _series(60)
    stock = 50 * np.cumprod(1 + 1.7 * mret)
    stock[:] = np.nan
    db = _patch_prices(monkeypatch, _frame(dates, stock), _frame(dates, market))
    beta, reason = RiskScorer.calculate_beta_with_reason(db, 1)
    assert beta is None and reason


def test_portfolio_route_is_501_and_does_not_run_symbol_handler():
    app = FastAPI()
    app.include_router(risk_api.router, prefix="/api/v1")
    db = MagicMock()
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    r = client.get("/api/v1/risk/portfolio?user_id=u1")
    assert r.status_code == 501
    assert "not implemented" in r.json()["detail"].lower()
    assert "u1" not in r.text and "portfolio_risk_score" not in r.text
    db.query.assert_not_called()  # the symbol handler would have queried Symbol


def _closes(n, daily):
    """n+1 closes whose simple returns are `daily` (cycled)."""
    r = np.resize(np.asarray(daily, float), n)
    return pd.Series(100 * np.cumprod(np.insert(1 + r, 0, 1.0)))


def test_sharpe_hand_computed():
    # returns alternate +1% / -0.5%, 252 of them
    c = _closes(252, [0.01, -0.005])
    out = ca.compute_sharpe(c)
    r = np.resize([0.01, -0.005], 252)
    expected = ((r - ca.RISK_FREE_RATE / 252).mean() / r.std(ddof=1)) * np.sqrt(252)
    assert out["value"] == pytest.approx(expected, abs=0.005)  # value is rounded to 2 dp
    assert out["value"] == 4.92  # (0.0025 - 0.043/252) / (0.0075*sqrt(252/251)) * sqrt(252)
    assert out["window_days"] == 252
    assert out["risk_free_rate"] == ca.RISK_FREE_RATE
    assert out["reason"] is None


def test_sharpe_none_for_short_history():
    out = ca.compute_sharpe(_closes(150, [0.01, -0.005]))
    assert out["value"] is None and "200" in out["reason"]
    assert out["window_days"] == 150


def test_sharpe_none_for_zero_variance_and_bad_closes():
    out = ca.compute_sharpe(_closes(250, [0.0]))
    assert out["value"] is None and out["reason"]
    c = _closes(250, [0.01, -0.005])
    c.iloc[100] = np.nan
    c.iloc[101] = -3.0
    out = ca.compute_sharpe(c)  # 2 bad bars dropped, still >= 200 returns
    assert out["value"] is not None and np.isfinite(out["value"])


def test_enhanced_risk_carries_sharpe_and_unavailable_fields():
    base = {"factors": {"volatility": 20.0, "max_drawdown": 10.0, "beta": None,
                        "beta_unavailable_reason": "no benchmark"}}
    sh = {"value": None, "window_days": 150, "risk_free_rate": 0.043, "reason": "need 200"}
    enh = ca._compute_enhanced_risk(base, {}, sh)["enhanced"]
    assert enh["sharpe_ratio"] is None and enh["sharpe_unavailable_reason"] == "need 200"
    assert enh["beta"] is None and enh["beta_unavailable_reason"] == "no benchmark"
    assert enh["sharpe_window_days"] == 150 and enh["sharpe_risk_free_rate"] == 0.043
    none_vol = {"factors": {"volatility": None, "max_drawdown": None, "beta": 1.0}}
    enh = ca._compute_enhanced_risk(none_vol, {}, sh)["enhanced"]
    assert enh["annualized_volatility"] is None and enh["var_95"] is None
    assert enh["max_drawdown_pct"] is None
