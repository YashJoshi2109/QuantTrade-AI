"""AI stock briefs (read side): GET /api/v1/briefs/{symbol}

Returns the latest *published* brief (it passed the citation / numeric
grounding / policy postcheck; see app.services.stock_briefs), at most 7 days
old, or ``{"status": "none"}``. Public and cacheable: the /stocks page renders
it server-side.

Both shapes also carry ``insights``: the signed-out preview of the
filing-based insights document (app.services.stock_insights; DB and cache
reads only, no sync, no model call), or null when the symbol has no parsed
statements. The card shows it whenever no nightly brief is published.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.db.database import get_db

router = APIRouter(prefix="/briefs", tags=["stock-briefs"])


def _insights(db: Session, sym: str):
    """Signed-out insights preview; never lets an error 500 the brief read."""
    from app.services.stock_insights.service import preview_from_db
    try:
        return preview_from_db(db, sym)
    except Exception:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return None


def _pipeline() -> dict:
    """Pipeline state for the empty state; never lets a config/import error 500 the read."""
    from app.services import stock_briefs
    try:
        return stock_briefs.pipeline_status()
    except Exception:  # noqa: BLE001
        return {"enabled": False, "next_run_at": None}


@router.get("/{symbol}")
def get_brief(symbol: str, response: Response, db: Session = Depends(get_db)):
    from app.services import stock_briefs
    from app.services.copilot.resolver import normalize_symbol

    sym = normalize_symbol(symbol)
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=900"
    if not sym:
        return {"status": "none", "symbol": symbol[:12].upper(), "pipeline": _pipeline()}
    try:
        brief = stock_briefs.latest_brief(db, sym)
    except Exception:  # noqa: BLE001  (table not created yet, DB hiccup): honest empty state
        brief = None
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    # "none" carries the pipeline state so the page can say when a summary can appear.
    body = brief or {"status": "none", "symbol": sym, "pipeline": _pipeline()}
    body["insights"] = _insights(db, sym)
    return body
