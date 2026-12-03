"""
Risk scoring service for Phase 3
"""
import pandas as pd
import numpy as np
from typing import Dict, Optional, Tuple
from datetime import datetime, timedelta, timezone
from app.models.price import PriceBar
from app.models.symbol import Symbol
from sqlalchemy.orm import Session
from app.services.indicators import IndicatorService


# Latest price bar older than this (calendar days) makes every price-derived
# component unavailable (delisted, halted or stalled ingestion).
MAX_BAR_AGE_DAYS = 10
NO_DATES_REASON = "price history has no dates"


def _now() -> datetime:  # patched in tests
    return datetime.now(timezone.utc)


class RiskScorer:
    """Calculate risk metrics and scores for symbols"""
    
    @staticmethod
    def _clean_close(df: pd.DataFrame) -> pd.Series:
        """Close prices with non-finite and non-positive values dropped."""
        close = pd.to_numeric(df["close"], errors="coerce").astype(float)
        return close[np.isfinite(close) & (close > 0)]

    @staticmethod
    def _daily_close(df: pd.DataFrame) -> pd.Series:
        """Close series indexed by UTC calendar date (one bar per date)."""
        close = RiskScorer._clean_close(df).copy()
        idx = pd.to_datetime(close.index, utc=True).normalize()
        close.index = idx
        close = close[~close.index.duplicated(keep="last")].sort_index()
        return close.dropna()

    # Two bars are consecutive sessions when at most this many calendar days
    # apart (covers weekends and long weekends); larger gaps are excluded.
    MAX_SESSION_GAP_DAYS = 5

    @staticmethod
    def has_dates(df: pd.DataFrame) -> bool:
        """True when the frame is indexed by timestamps (a RangeIndex reads as epoch)."""
        return isinstance(df.index, pd.DatetimeIndex)

    @staticmethod
    def session_returns(df: pd.DataFrame) -> Tuple[pd.Series, int]:
        """Daily simple returns between consecutive sessions, and the number excluded.

        Bad bars (non-finite or non-positive close) are dropped first. A return
        is formed between two remaining bars only when they are at most
        MAX_SESSION_GAP_DAYS calendar days apart; longer gaps are excluded
        rather than counted as one "daily" return.
        """
        close = RiskScorer._daily_close(df)
        if len(close) < 2:
            return pd.Series(dtype=float), 0
        gap_days = pd.Series(close.index, index=close.index).diff().dt.days
        ret = close.pct_change()
        valid = ret.notna() & (gap_days <= RiskScorer.MAX_SESSION_GAP_DAYS)
        kept = ret[valid]
        kept = kept[np.isfinite(kept)]
        return kept, int(len(close) - 1 - len(kept))

    @staticmethod
    def calculate_volatility_with_reason(
        db: Session,
        symbol_id: int,
        period_days: int = 30
    ) -> Tuple[Optional[float], Optional[str]]:
        """Annualized volatility (percent) over the latest `period_days` (default 30) daily returns.

        Returns (None, reason) when fewer than `period_days` consecutive-session
        returns are available.
        """
        df = IndicatorService.get_price_dataframe(db, symbol_id, limit=period_days + 50)
        if df.empty:
            return None, "no price history"
        if not RiskScorer.has_dates(df):
            return None, NO_DATES_REASON
        returns, _ = RiskScorer.session_returns(df)
        if len(returns) < period_days:
            return None, f"insufficient price history (need {period_days} consecutive daily returns)"

        volatility = returns.iloc[-period_days:].std() * np.sqrt(252)  # Annualized
        if not np.isfinite(volatility):
            return None, "volatility could not be computed from the price history"
        return float(volatility * 100), None

    @staticmethod
    def calculate_volatility(
        db: Session,
        symbol_id: int,
        period_days: int = 30
    ) -> Optional[float]:
        """Volatility (percent) over the latest `period_days` daily returns; None when unmeasurable."""
        return RiskScorer.calculate_volatility_with_reason(db, symbol_id, period_days)[0]

    @staticmethod
    def calculate_max_drawdown_with_reason(
        db: Session,
        symbol_id: int,
        period_days: int = 252
    ) -> Tuple[Optional[float], Optional[str]]:
        """Maximum drawdown in percent over the latest `period_days` (default 252) bars, or (None, reason)."""
        df = IndicatorService.get_price_dataframe(db, symbol_id, limit=period_days)
        if df.empty:
            return None, "no price history"
        prices = RiskScorer._clean_close(df)
        if len(prices) < 2:
            return None, "insufficient price history (need at least 2 valid bars)"

        running_max = prices.cummax()  # includes the first bar
        drawdown = (prices - running_max) / running_max

        max_dd = abs(drawdown.min())
        if not np.isfinite(max_dd):
            return None, "drawdown could not be computed from the price history"
        return float(max_dd * 100), None

    @staticmethod
    def calculate_max_drawdown(
        db: Session,
        symbol_id: int,
        period_days: int = 252
    ) -> Optional[float]:
        """Maximum drawdown in percent; None when it cannot be measured."""
        return RiskScorer.calculate_max_drawdown_with_reason(db, symbol_id, period_days)[0]

    @staticmethod
    def _returns_with_prev(close: pd.Series) -> pd.DataFrame:
        """Daily returns plus the date of the bar each return starts from."""
        out = pd.DataFrame({"ret": close.pct_change()})
        out["prev"] = pd.Series(close.index, index=close.index).shift(1)
        out = out.dropna()
        gap_days = (pd.Series(out.index, index=out.index) - out["prev"]).dt.days
        return out[gap_days <= RiskScorer.MAX_SESSION_GAP_DAYS]

    @staticmethod
    def _beta_in_range(beta: float) -> bool:
        """Plausible beta range, inclusive at both ends."""
        return -3.0 <= beta <= 5.0

    @staticmethod
    def calculate_beta_with_reason(
        db: Session,
        symbol_id: int,
        market_symbol: str = "SPY",
        period_days: int = 252
    ) -> Tuple[Optional[float], Optional[str]]:
        """Beta vs the benchmark as (beta, None), or (None, reason) if it cannot be measured.

        Returns are paired by date. A return is used only when both series
        have a bar on that date and on the same previous date, and the two
        bars are at most MAX_SESSION_GAP_DAYS calendar days apart, so no return
        spans a gap (in one series or in both).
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

            if not (RiskScorer.has_dates(stock_df) and RiskScorer.has_dates(market_df)):
                return None, NO_DATES_REASON
            s = RiskScorer._returns_with_prev(RiskScorer._daily_close(stock_df))
            m = RiskScorer._returns_with_prev(RiskScorer._daily_close(market_df))
            joined = s.join(m, how="inner", lsuffix="_s", rsuffix="_m")
            joined = joined[joined["prev_s"] == joined["prev_m"]]

            if len(joined) < 20:
                return None, "fewer than 20 date-aligned daily returns with the benchmark"

            sr = joined["ret_s"].values
            mr = joined["ret_m"].values
            var_market = np.var(mr, ddof=1)
            if not np.isfinite(var_market) or var_market == 0:
                return None, "benchmark returns have zero variance"

            beta = float(np.cov(sr, mr, ddof=1)[0][1] / var_market)
            if not np.isfinite(beta):
                return None, "beta could not be computed from the price history"
            if not RiskScorer._beta_in_range(beta):
                return None, f"beta outside plausible range (-3 to 5): {beta:.4f}"
            return round(beta, 3), None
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
    def _stale_reason(db: Session, symbol_id: int) -> Optional[str]:
        """Reason string when the latest valid price bar is older than MAX_BAR_AGE_DAYS."""
        df = IndicatorService.get_price_dataframe(db, symbol_id, limit=5)
        if df.empty or not RiskScorer.has_dates(df):
            return None  # the individual components report their own reason
        close = RiskScorer._daily_close(df)
        if close.empty:
            return None
        now = pd.Timestamp(_now())
        now = now.tz_localize("UTC") if now.tzinfo is None else now.tz_convert("UTC")
        age = (now.normalize() - close.index[-1]).days
        if age > MAX_BAR_AGE_DAYS:
            return f"latest price bar is {age} days old"
        return None

    @staticmethod
    def calculate_risk_score(
        db: Session,
        symbol_id: int
    ) -> Dict:
        """Calculate comprehensive risk score.

        The composite score and level are reported only when every component
        is measured. If any is unavailable, risk_score is None, risk_level is
        "unavailable" and unavailable_components lists what is missing and
        why; the components that were measured are still returned.
        """
        stale_reason = RiskScorer._stale_reason(db, symbol_id)
        if stale_reason:
            volatility = max_drawdown = beta = rsi = None
            vol_reason = dd_reason = beta_reason = rsi_reason = stale_reason
            rsi_value = None
        else:
            volatility, vol_reason = RiskScorer.calculate_volatility_with_reason(db, symbol_id)
            max_drawdown, dd_reason = RiskScorer.calculate_max_drawdown_with_reason(db, symbol_id)
            beta, beta_reason = RiskScorer.calculate_beta_with_reason(db, symbol_id)
            rsi_reason = None
            # RSI for momentum; a missing or null value is unavailable, not neutral
            rsi_value = IndicatorService.get_all_indicators(db, symbol_id).get("rsi")
            rsi = rsi_value
        indicators = {"rsi": rsi_value}
        try:
            rsi = float(rsi) if rsi is not None else None
        except (TypeError, ValueError):
            rsi = None
        if rsi is not None and not np.isfinite(rsi):
            rsi = None
        if rsi is None and rsi_reason is None:
            rsi_reason = "RSI not available"

        # Simple risk score (0-100, higher = riskier)
        # Weighted combination of factors
        volatility_score = min(volatility * 2, 40) if volatility is not None else None  # Max 40 points
        drawdown_score = min(max_drawdown * 1.5, 30) if max_drawdown is not None else None  # Max 30 points
        beta_score = min(abs(beta - 1) * 10, 20) if beta is not None else None  # Max 20 points
        momentum_score = abs(rsi - 50) / 50 * 10 if rsi is not None else None  # Max 10 points

        unavailable = [
            {"component": name, "reason": reason}
            for name, value, reason in (
                ("volatility", volatility, vol_reason),
                ("max_drawdown", max_drawdown, dd_reason),
                ("beta", beta, beta_reason),
                ("rsi", rsi, rsi_reason),
            )
            if value is None
        ]

        if unavailable:
            risk_score = None
            risk_level = "unavailable"
        else:
            risk_score = min(volatility_score + drawdown_score + beta_score + momentum_score, 100)
            if risk_score >= 70:
                risk_level = "High"
            elif risk_score >= 40:
                risk_level = "Medium"
            else:
                risk_level = "Low"

        def _r(v):
            return round(v, 2) if v is not None else None

        return {
            "risk_score": _r(risk_score),
            "risk_level": risk_level,
            "factors": {
                "volatility": _r(volatility),
                "max_drawdown": _r(max_drawdown),
                "beta": _r(beta),
                "beta_unavailable_reason": beta_reason if beta is None else None,
                "rsi": _r(rsi),
                "volatility_window_returns": 30,
                "max_drawdown_window_bars": 252,
            },
            "breakdown": {
                "volatility_contribution": _r(volatility_score),
                "drawdown_contribution": _r(drawdown_score),
                "beta_contribution": _r(beta_score),
                "momentum_contribution": _r(momentum_score),
            },
            "unavailable_components": unavailable,
        }
