"""
Risk metrics API endpoints (Phase 3)
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from app.db.database import get_db
from app.models.symbol import Symbol
from app.services.risk_scorer import RiskScorer
from app.services.ticker_validation import normalize_ticker

router = APIRouter()


# NOTE: declared before /risk/{symbol} so "portfolio" is not captured as a symbol.
@router.get("/risk/portfolio")
def get_portfolio_risk():
    """Portfolio risk is not implemented; no placeholder score is returned."""
    raise HTTPException(status_code=501, detail="Portfolio risk is not implemented")


@router.get("/risk/{symbol}")
def get_risk_metrics(
    symbol: str,
    db: Session = Depends(get_db)
):
    """Get risk metrics for a symbol"""
    symbol = normalize_ticker(symbol)
    db_symbol = db.query(Symbol).filter(Symbol.symbol == symbol).first()
    
    if not db_symbol:
        raise HTTPException(status_code=404, detail=f"Unknown ticker: {symbol}")
    
    risk_data = RiskScorer.calculate_risk_score(db, db_symbol.id)
    
    return {
        "symbol": symbol.upper(),
        **risk_data
    }
