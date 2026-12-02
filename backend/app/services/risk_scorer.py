"""
Risk scoring service for Phase 3
"""
import pandas as pd
import numpy as np
from typing import Dict, Optional, Tuple
from datetime import datetime, timedelta
from app.models.price import PriceBar
from app.models.symbol import Symbol
from sqlalchemy.orm import Session
from app.services.indicators import IndicatorService


class RiskScorer:
    """Calculate risk metrics and scores for symbols"""
    
    @staticmethod
    def calculate_volatility(
        db: Session,
        symbol_id: int,
        period_days: int = 30
    ) -> float:
        """Calculate rolling volatility"""
        df = IndicatorService.get_price_dataframe(db, symbol_id, limit=period_days + 50)
        
        if df.empty or len(df) < period_days:
            return 0.0
        
        returns = df["close"].pct_change().dropna()
        volatility = returns.std() * np.sqrt(252)  # Annualized
        
        return float(volatility * 100)  # Return as percentage
    
    @staticmethod
    def calculate_max_drawdown(
        db: Session,
        symbol_id: int,
        period_days: int = 252
    ) -> float:
        """Calculate maximum drawdown"""
        df = IndicatorService.get_price_dataframe(db, symbol_id, limit=period_days)
        
        if df.empty:
            return 0.0
        
        prices = df["close"]
        cumulative = (1 + prices.pct_change()).cumprod()
        running_max = cumulative.expanding().max()
        drawdown = (cumulative - running_max) / running_max
        
        max_dd = abs(drawdown.min())
        return float(max_dd * 100)  # Return as percentage
    
    @staticmethod
    def _daily_close(df: pd.DataFrame) -> pd.Series:
        """Close series indexed by UTC calendar date (one bar per date)."""
        close = df["close"].astype(float).copy()
        idx = pd.to_datetime(close.index, utc=True).normalize()
        close.index = idx
        close = close[~close.index.duplicated(keep="last")].sort_index()
        return close.dropna()

    @staticmethod
    def _returns_with_prev(close: pd.Series) -> pd.DataFrame:
        """Daily returns plus the date of the bar each return starts from."""
        out = pd.DataFrame({"ret": close.pct_change()})
        out["prev"] = pd.Series(close.index, index=close.index).shift(1)
        return out.dropna()

    @staticmethod
    def calculate_beta_with_reason(
        db: Session,
        symbol_id: int,
        market_symbol: str = "SPY",
        period_days: int = 252
    ) -> Tuple[Optional[float], Optional[str]]:
        """Beta vs the benchmark as (beta, None), or (None, reason) if it cannot be measured.

        Returns are paired by date. A return is used only when both series
        have a bar on that date and on the same previous date, so no return
        spans a gap in only one of the series.
        """
        try:
            stock_df = IndicatorService.get_price_dataframe(db, symbol_id, limit=period_days)
            if stock_df.empty or len(stock_df) < 30:
                return None, "insufficient price history for the stock (need at least 30 bars)"

            market_sym = db.query(Symbol).filter(Symbol.symbol == market_symbol).first()
            if not market_sym:
                return None, f"benchmark {market_symbol} not available"

            market_df = IndicatorService.get_price_dataframe(db, market_sym.id, limit=period_days)
            if market_df.empty or len(market_df) < 30:
                return None, f"insufficient price history for benchmark {market_symbol} (need at least 30 bars)"

            s = RiskScorer._returns_with_prev(RiskScorer._daily_close(stock_df))
            m = RiskScorer._returns_with_prev(RiskScorer._daily_close(market_df))
            joined = s.join(m, how="inner", lsuffix="_s", rsuffix="_m")
            joined = joined[joined["prev_s"] == joined["prev_m"]]

            if len(joined) < 20:
                return None, "fewer than 20 date-aligned daily returns with the benchmark"

            sr = joined["ret_s"].values
            mr = joined["ret_m"].values
            var_market = np.var(mr, ddof=1)
            if var_market == 0:
                return None, "benchmark returns have zero variance"

            beta = float(np.cov(sr, mr, ddof=1)[0][1] / var_market)
            # Clamp to reasonable range
            return round(max(-3.0, min(5.0, beta)), 3), None
        except Exception:
            return None, "beta calculation failed"

    @staticmethod
    def calculate_beta(
        db: Session,
        symbol_id: int,
        market_symbol: str = "SPY",
        period_days: int = 252
    ) -> Optional[float]:
        """Beta vs market benchmark (SPY); None when it cannot be measured."""
        return RiskScorer.calculate_beta_with_reason(db, symbol_id, market_symbol, period_days)[0]

    @staticmethod
    def calculate_risk_score(
        db: Session,
        symbol_id: int
    ) -> Dict:
        """Calculate comprehensive risk score"""
        volatility = RiskScorer.calculate_volatility(db, symbol_id)
        max_drawdown = RiskScorer.calculate_max_drawdown(db, symbol_id)
        beta, beta_reason = RiskScorer.calculate_beta_with_reason(db, symbol_id)
        
        # Get RSI for momentum
        indicators = IndicatorService.get_all_indicators(db, symbol_id)
        rsi = indicators.get("rsi", 50)
        
        # Simple risk score (0-100, higher = riskier)
        # Weighted combination of factors
        volatility_score = min(volatility * 2, 40)  # Max 40 points
        drawdown_score = min(max_drawdown * 1.5, 30)  # Max 30 points
        momentum_score = abs(rsi - 50) / 50 * 10  # Max 10 points

        # Beta needs a benchmark overlap. When it cannot be measured the
        # component is omitted (not replaced with a neutral beta of 1.0) and
        # the remaining points are rescaled to the full 0-100 scale.
        max_points = 100
        omitted = []
        if beta is not None:
            beta_score = abs(beta - 1) * 10  # Max 20 points
            raw_score = volatility_score + drawdown_score + beta_score + momentum_score
        else:
            beta_score = None
            omitted.append("beta")
            max_points = 80
            raw_score = (volatility_score + drawdown_score + momentum_score) * 100 / max_points

        risk_score = min(raw_score, 100)
        
        # Risk level
        if risk_score >= 70:
            risk_level = "High"
        elif risk_score >= 40:
            risk_level = "Medium"
        else:
            risk_level = "Low"
        
        return {
            "risk_score": round(risk_score, 2),
            "risk_level": risk_level,
            "factors": {
                "volatility": round(volatility, 2),
                "max_drawdown": round(max_drawdown, 2),
                "beta": round(beta, 2) if beta is not None else None,
                "beta_unavailable_reason": beta_reason if beta is None else None,
                "rsi": round(rsi, 2) if rsi else None
            },
            "breakdown": {
                "volatility_contribution": round(volatility_score, 2),
                "drawdown_contribution": round(drawdown_score, 2),
                "beta_contribution": round(beta_score, 2) if beta_score is not None else None,
                "momentum_contribution": round(momentum_score, 2)
            },
            "scoring": {
                "omitted_components": omitted,
                "max_points_used": max_points,
                "note": (
                    "Score rescaled to 0-100 over the available components; beta omitted: "
                    + str(beta_reason)
                ) if omitted else None,
            }
        }
