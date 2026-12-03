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


NOW = pd.Timestamp("2024-06-03", tz="UTC")


def _fresh_frame(age_days=0, n=40):
    end = NOW - pd.Timedelta(days=age_days)
    return _frame(pd.bdate_range(end=end.tz_localize(None), periods=n), np.linspace(100, 110, n))


def _patch_components(monkeypatch, vol=(10.0, None), dd=(10.0, None), beta=(1.5, None), rsi=50, age_days=0):
    monkeypatch.setattr(rs, "_now", lambda: NOW.to_pydatetime())
    fresh = _fresh_frame(age_days)
    monkeypatch.setattr(
        rs.IndicatorService, "get_price_dataframe", staticmethod(lambda db, sid, limit=500: fresh.tail(limit))
    )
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
def test_beta_bad_price_bar_is_dropped_not_paired(monkeypatch, bad, where):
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


def _sharpe_df(n, daily, start="2023-01-02"):
    """Frame of n+1 consecutive business-day bars whose simple returns cycle through `daily`."""
    r = np.resize(np.asarray(daily, float), n)
    close = 100 * np.cumprod(np.insert(1 + r, 0, 1.0))
    return _frame(pd.bdate_range(start, periods=n + 1), close), r


def test_sharpe_hand_computed():
    df, r = _sharpe_df(252, [0.01, -0.005])
    out = ca.compute_sharpe(df)
    expected = ((r - ca.RISK_FREE_RATE / 252).mean() / r.std(ddof=1)) * np.sqrt(252)
    assert out["value"] == pytest.approx(expected, abs=0.005)  # value is rounded to 2 dp
    assert out["value"] == 4.92  # (0.0025 - 0.043/252) / (0.0075*sqrt(252/251)) * sqrt(252)
    assert out["window_days"] == 252 and out["excluded_returns"] == 0
    assert out["risk_free_rate"] == ca.RISK_FREE_RATE and out["reason"] is None


def test_sharpe_none_for_short_history():
    df, _ = _sharpe_df(150, [0.01, -0.005])
    out = ca.compute_sharpe(df)
    assert out["value"] is None and "200" in out["reason"]
    assert out["window_days"] == 150


def test_sharpe_none_for_zero_variance_and_bad_closes():
    df, _ = _sharpe_df(250, [0.0])
    out = ca.compute_sharpe(df)
    assert out["value"] is None and out["reason"]
    df, _ = _sharpe_df(250, [0.01, -0.005])
    df.iloc[100, 0] = np.nan
    df.iloc[101, 0] = -3.0
    out = ca.compute_sharpe(df)  # 2 bad bars dropped, the 3-day gap is within the 5-day rule
    assert out["value"] is not None and np.isfinite(out["value"])


def test_sharpe_excludes_returns_across_a_20_bar_gap():
    df, r = _sharpe_df(260, [0.01, -0.005, 0.002])
    gapped = df.drop(df.index[100:120])  # 20 consecutive sessions missing
    out = ca.compute_sharpe(gapped)
    assert out["excluded_returns"] == 1
    assert out["window_days"] == 260 - 20 - 1  # 239 kept; the 21-day return is excluded
    # the same value as computing over the kept returns only
    keep = np.ones(260, bool)
    keep[99:120] = False  # returns 100..120 involve a missing bar (index 99 spans the gap)
    kept = np.delete(r, np.arange(99, 120))
    expected = ((kept - ca.RISK_FREE_RATE / 252).mean() / kept.std(ddof=1)) * np.sqrt(252)
    assert out["value"] == pytest.approx(expected, abs=0.005)


def test_sharpe_weekend_and_long_weekend_gaps_are_kept():
    # business days already skip weekends; also remove a Friday (3-day + 2 = 4-day gap)
    df, _ = _sharpe_df(230, [0.01, -0.005])
    holiday = df.index[df.index.dayofweek == 4][10]
    out = ca.compute_sharpe(df.drop(holiday))
    assert out["excluded_returns"] == 0
    assert out["window_days"] == 230 - 1  # one return fewer, none excluded


def test_sharpe_gap_pushes_count_under_minimum():
    df, _ = _sharpe_df(205, [0.01, -0.005])
    out = ca.compute_sharpe(df.drop(df.index[50:60]))  # 10 sessions gone -> 14-day gap
    assert out["excluded_returns"] == 1
    assert out["window_days"] == 205 - 10 - 1 and out["value"] is None and "200" in out["reason"]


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


def test_beta_outside_plausible_range_is_unavailable_not_clamped(monkeypatch):
    dates, market, mret = _series(120)
    for true_beta in (6.0, -4.0):
        stock = 50 * np.cumprod(1 + true_beta * mret)
        db = _patch_prices(monkeypatch, _frame(dates, stock), _frame(dates, market))
        beta, reason = RiskScorer.calculate_beta_with_reason(db, 1)
        assert beta is None and "outside plausible range" in reason and str(true_beta) in reason
    # boundaries are measured values, returned as is
    for true_beta in (4.99, -2.99, 4.9):
        stock = 50 * np.cumprod(1 + true_beta * mret)
        db = _patch_prices(monkeypatch, _frame(dates, stock), _frame(dates, market))
        assert RiskScorer.calculate_beta_with_reason(db, 1)[0] == pytest.approx(true_beta, abs=1e-3)


def _patch_one(monkeypatch, df):
    monkeypatch.setattr(
        rs.IndicatorService, "get_price_dataframe",
        staticmethod(lambda db, sid, limit=500: df.tail(limit)),
    )


def test_pinned_score_with_first_bar_as_running_peak(monkeypatch):
    """Falling series: the first bar is the peak, so the drawdown fix changes the score."""
    n = 252
    dates = pd.bdate_range("2023-01-02", periods=n)
    mret = np.random.default_rng(5).normal(0, 0.01, n)
    market = _frame(dates, 100 * np.cumprod(1 + mret))
    sret = 0.5 * mret + 0.002
    sret[0], sret[1] = 0.0, -0.10  # first bar (100) is the peak; a 10% drop follows at once
    stock = _frame(dates, 100 * np.cumprod(1 + sret))
    monkeypatch.setattr(rs, "_now", lambda: (dates[-1] + pd.Timedelta(days=1)).to_pydatetime())
    monkeypatch.setattr(
        rs.IndicatorService, "get_price_dataframe",
        staticmethod(lambda db, sid, limit=500: (stock if sid == 1 else market).tail(limit)),
    )
    monkeypatch.setattr(rs.IndicatorService, "get_all_indicators", staticmethod(lambda db, sid: {"rsi": 40}))
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(id=2)
    out = RiskScorer.calculate_risk_score(db, 1)
    px = stock["close"].values
    expected_dd = abs(((px - np.maximum.accumulate(px)) / np.maximum.accumulate(px)).min()) * 100
    assert out["factors"]["max_drawdown"] == pytest.approx(expected_dd, abs=0.01)
    # old method (first bar excluded from the running max) gives a smaller drawdown
    r = np.diff(px) / px[:-1]
    cum = np.cumprod(1 + r)
    old_dd = abs(((cum - np.maximum.accumulate(cum)) / np.maximum.accumulate(cum)).min()) * 100
    assert expected_dd - old_dd > 1.0
    assert out["risk_score"] == pytest.approx(PINNED_FALLING, abs=0.02)


PINNED_FALLING = 37.45


def test_max_drawdown_uses_first_bar_and_hand_values(monkeypatch):
    dates = pd.bdate_range("2024-01-01", periods=3)
    _patch_one(monkeypatch, _frame(dates, [100.0, 90.0, 80.0]))
    assert RiskScorer.calculate_max_drawdown(MagicMock(), 1) == pytest.approx(20.0)  # was 11.1
    _patch_one(monkeypatch, _frame(dates, [100.0, 110.0, 120.0]))
    assert RiskScorer.calculate_max_drawdown(MagicMock(), 1) == 0.0
    dates = pd.bdate_range("2024-01-01", periods=5)
    _patch_one(monkeypatch, _frame(dates, [100.0, 120.0, 60.0, 90.0, 80.0]))
    assert RiskScorer.calculate_max_drawdown(MagicMock(), 1) == pytest.approx(50.0)


def test_volatility_uses_only_latest_period_returns(monkeypatch):
    rng = np.random.default_rng(3)
    early = rng.normal(0, 0.03, 50)   # volatile earlier part
    late = rng.normal(0, 0.005, 30)   # calm last 30 returns
    r = np.concatenate([early, late])
    close = 100 * np.cumprod(np.insert(1 + r, 0, 1.0))
    df = _frame(pd.bdate_range("2024-01-01", periods=81), close)
    _patch_one(monkeypatch, df)
    vol = RiskScorer.calculate_volatility(MagicMock(), 1)
    assert vol == pytest.approx(late.std(ddof=1) * np.sqrt(252) * 100, rel=1e-6)
    assert vol < r.std(ddof=1) * np.sqrt(252) * 100 * 0.5  # not the 80-bar figure


def test_volatility_none_when_gap_leaves_fewer_than_30_returns(monkeypatch):
    dates = pd.bdate_range("2024-01-01", periods=40)
    close = 100 + np.arange(40) * 0.1 + np.sin(np.arange(40))
    df = _frame(dates, close)
    df = df.drop(df.index[20:30])  # 30 bars -> 29 returns, one across a 14-day gap is excluded
    _patch_one(monkeypatch, df)
    v, reason = RiskScorer.calculate_volatility_with_reason(MagicMock(), 1)
    assert v is None and "30" in reason


def test_confidence_counts_risk_only_when_score_measured():
    from app.services.confidence_engine import _score_data_completeness as comp
    measured = {"risk": {"risk_score": 40.0, "risk_level": "Medium"}}
    unavailable = {"risk": {"risk_score": None, "risk_level": "unavailable", "enhanced": {"beta": None}}}
    assert comp(measured) == pytest.approx(100 / 8)
    assert comp(unavailable) == 0.0


def _factor_score(**d):
    from app.services.model_index.factor_engine import FactorEngine
    return FactorEngine._score_risk(d)


def test_characterisation_factor_engine_leaves_missing_risk_inputs_out_of_average():
    # only vol: 90 - 10*1.2 = 78
    assert _factor_score(volatility=10.0) == 78.0
    # None entries are skipped, not read as zero
    assert _factor_score(volatility=10.0, max_drawdown=None, beta=None, risk_score_raw=None) == 78.0
    # vol 78 + risk_score_raw 40 -> 100 - 40 = 60 -> mean 69
    assert _factor_score(volatility=10.0, risk_score_raw=40.0) == 69.0
    # existing behavior when nothing is available: neutral 50.0 (unchanged by this PR)
    assert _factor_score(volatility=None, max_drawdown=None, beta=None, risk_score_raw=None) == 50.0


def test_characterisation_data_collector_risk_block_unavailable(monkeypatch):
    from app.services.model_index import data_collector as dc
    c = dc.DataCollector(MagicMock())
    monkeypatch.setattr(c, "_get_indicators", lambda sid: {"rsi": 55.0})
    monkeypatch.setattr(c, "_get_price_history", lambda sid, days=252: [100.0, 101.0])
    monkeypatch.setattr(c, "_get_risk", lambda sid: {
        "risk_score": None, "risk_level": "unavailable",
        "factors": {"volatility": None, "max_drawdown": 12.0, "beta": None},
        "unavailable_components": [{"component": "volatility", "reason": "x"}],
    })
    sym = SimpleNamespace(id=1, name="X", sector=None, industry=None)
    data = c._assemble_stock("XYZ", sym, None, None, None, 100, None)
    assert data["risk_score_raw"] is None and data["risk_level"] is None
    assert data["volatility"] is None and data.get("beta") is None
    assert data["max_drawdown"] == 12.0
    # a missing score is not in the factor average
    from app.services.model_index.factor_engine import FactorEngine
    assert FactorEngine._score_risk(data) == FactorEngine._score_risk({"max_drawdown": 12.0})


@pytest.mark.parametrize("k", [0.5, 1.0, 1.3, 2.0])
def test_pinned_risk_score_for_well_behaved_inputs(monkeypatch, k):
    rng = np.random.default_rng(11)
    dates = pd.bdate_range("2023-01-02", periods=252)
    mret = rng.normal(0.0004, 0.01, 252)
    market = _frame(dates, 100 * np.cumprod(1 + mret))
    noise = rng.normal(0, 0.002, 252)
    stock = _frame(dates, 50 * np.cumprod(1 + k * mret + noise))

    def fake(db, sid, limit=500):
        return (stock if sid == 1 else market).tail(limit)

    monkeypatch.setattr(rs, "_now", lambda: (dates[-1] + pd.Timedelta(days=1)).to_pydatetime())
    monkeypatch.setattr(rs.IndicatorService, "get_price_dataframe", staticmethod(fake))
    monkeypatch.setattr(rs.IndicatorService, "get_all_indicators", staticmethod(lambda db, sid: {"rsi": 62}))
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(id=2)
    out = RiskScorer.calculate_risk_score(db, 1)
    assert out["unavailable_components"] == []
    assert out["risk_score"] == pytest.approx(PINNED[k], abs=0.02)


# Same series scored by origin/main: 29.46, 44.17, 58.92, 78.28. On this series the drawdown
# is identical to main; the shift is the 30-return volatility window plus ddof=1 beta.
PINNED = {0.5: 30.95, 1.0: 48.0, 1.3: 62.84, 2.0: 78.2}


# ---- final round -----------------------------------------------------------

def _beta_frames(n, k, gap=None, gap_df="both", seed=21):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2023-01-02", periods=n)
    mret = rng.normal(0.0004, 0.01, n)
    market = _frame(dates, 100 * np.cumprod(1 + mret))
    stock = _frame(dates, 50 * np.cumprod(1 + k * mret))
    if gap is not None:
        stock = stock.drop(stock.index[gap[0]:gap[1]])
        market = market.drop(market.index[gap[0]:gap[1]])
    return stock, market


def test_beta_excludes_return_across_a_gap_shared_by_both_series(monkeypatch):
    stock, market = _beta_frames(252, 1.4, gap=(100, 120))
    db = _patch_prices(monkeypatch, stock, market)
    assert RiskScorer.calculate_beta(db, 1) == pytest.approx(1.4, abs=1e-6)
    # the 21-day return across the shared gap is the only distortion; prove it matters
    s = RiskScorer._returns_with_prev(RiskScorer._daily_close(stock))
    assert len(s) == 252 - 20 - 1 - 1  # 231 returns, the one across the gap excluded


def _two_bar_frame(gap_days, n=40):
    """n consecutive business days, then one bar `gap_days` calendar days after the last."""
    dates = list(pd.bdate_range("2024-01-01", periods=n))
    dates.append(dates[-1] + pd.Timedelta(days=gap_days))
    return _frame(dates, np.linspace(100, 120, n + 1)), n


def test_session_gap_boundary_5_days_kept_6_days_excluded():
    df5, n = _two_bar_frame(5)
    r5, ex5 = RiskScorer.session_returns(df5)
    assert ex5 == 0 and len(r5) == n
    df6, n = _two_bar_frame(6)
    r6, ex6 = RiskScorer.session_returns(df6)
    assert ex6 == 1 and len(r6) == n - 1


def test_beta_gap_boundary_5_days_kept_6_days_excluded(monkeypatch):
    rng = np.random.default_rng(2)
    n = 60

    def build(gap_days):
        dates = list(pd.bdate_range("2024-01-01", periods=n))
        dates.append(dates[-1] + pd.Timedelta(days=gap_days))
        mret = rng.normal(0, 0.01, n + 1)
        market = 100 * np.cumprod(1 + mret)
        stock = 50 * np.cumprod(1 + 1.2 * mret)
        return _frame(dates, stock), _frame(dates, market)

    for gap_days, kept_last in ((5, True), (6, False)):
        stock, market = build(gap_days)
        s = RiskScorer._returns_with_prev(RiskScorer._daily_close(stock))
        assert (s.index[-1] == stock.index[-1].normalize()) is kept_last


def test_beta_range_boundaries_are_inclusive():
    assert RiskScorer._beta_in_range(5.0) and RiskScorer._beta_in_range(-3.0)
    assert not RiskScorer._beta_in_range(5.0000001) and not RiskScorer._beta_in_range(-3.0000001)


def test_beta_out_of_range_message_is_not_self_contradictory(monkeypatch):
    dates, market, mret = _series(120)
    stock = 50 * np.cumprod(1 + 6.0 * mret)
    db = _patch_prices(monkeypatch, _frame(dates, stock), _frame(dates, market))
    _, reason = RiskScorer.calculate_beta_with_reason(db, 1)
    import re
    shown = float(re.search(r": (-?[0-9.]+)$", reason).group(1))
    assert not (-3.0 <= shown <= 5.0) and len(reason.split(": ")[1].split(".")[1]) == 4


def test_volatility_requests_period_plus_50_bars(monkeypatch):
    seen = []
    df = _frame(pd.bdate_range("2024-01-01", periods=120), 100 + np.sin(np.arange(120)))
    monkeypatch.setattr(
        rs.IndicatorService, "get_price_dataframe",
        staticmethod(lambda db, sid, limit=500: seen.append(limit) or df.tail(limit)),
    )
    RiskScorer.calculate_volatility(MagicMock(), 1)
    assert seen == [80]


def test_non_datetime_index_is_unavailable(monkeypatch):
    df = pd.DataFrame({"close": np.linspace(100, 120, 300)})  # RangeIndex
    monkeypatch.setattr(
        rs.IndicatorService, "get_price_dataframe", staticmethod(lambda db, sid, limit=500: df)
    )
    v, vr = RiskScorer.calculate_volatility_with_reason(MagicMock(), 1)
    assert v is None and vr == "price history has no dates"
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(id=2)
    b, br = RiskScorer.calculate_beta_with_reason(db, 1)
    assert b is None and br == "price history has no dates"
    sh = ca.compute_sharpe(df)
    assert sh["value"] is None and sh["reason"] == "price history has no dates"


def test_stale_price_history_makes_every_component_unavailable(monkeypatch):
    _patch_components(monkeypatch, age_days=3)  # weekend-sized gap: measured
    assert RiskScorer.calculate_risk_score(MagicMock(), 1)["risk_score"] is not None
    _patch_components(monkeypatch, age_days=10)  # boundary: still measured
    assert RiskScorer.calculate_risk_score(MagicMock(), 1)["risk_score"] is not None
    _patch_components(monkeypatch, age_days=11)
    out = RiskScorer.calculate_risk_score(MagicMock(), 1)
    assert out["risk_score"] is None and out["risk_level"] == "unavailable"
    assert {c["component"] for c in out["unavailable_components"]} == {
        "volatility", "max_drawdown", "beta", "rsi"}
    assert all("latest price bar is 11 days old" in c["reason"] for c in out["unavailable_components"])


def test_risk_response_states_windows(monkeypatch):
    _patch_components(monkeypatch)
    f = RiskScorer.calculate_risk_score(MagicMock(), 1)["factors"]
    assert f["volatility_window_returns"] == 30 and f["max_drawdown_window_bars"] == 252
