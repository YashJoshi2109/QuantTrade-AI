"""AI stock briefs (read side): GET /api/v1/briefs/{symbol}

Returns the latest *published* brief (it passed the citation / numeric
grounding / policy postcheck; see app.services.stock_briefs), at most 7 days
old, or ``{"status": "none"}``. Public and cacheable: the /stocks page renders
it server-side.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.db.database import get_db

router = APIRouter(prefix="/briefs", tags=["stock-briefs"])


@router.get("/{symbol}")
def get_brief(symbol: str, response: Response, db: Session = Depends(get_db)):
    from app.services import stock_briefs
    from app.services.copilot.resolver import normalize_symbol

    sym = normalize_symbol(symbol)
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=900"
    if not sym:
        return {"status": "none", "symbol": symbol[:12].upper(), "pipeline": stock_briefs.pipeline_status()}
    try:
        brief = stock_briefs.latest_brief(db, sym)
    except Exception:  # noqa: BLE001  (table not created yet, DB hiccup): honest empty state
        brief = None
    # "none" carries the pipeline state so the page can say when a summary can appear.
    return brief or {"status": "none", "symbol": sym, "pipeline": stock_briefs.pipeline_status()}
