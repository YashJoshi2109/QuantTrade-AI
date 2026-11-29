"""Live BM25 filing search used when the Qdrant index is unavailable (or has
nothing for the ticker).

Same output type as copilot.retrieval.search_filings (FilingChunkFact), so the
ticker context pack, the ``search_filings`` tool and the bank valuation tool
keep working unchanged.  Text is the verbatim filing excerpt from
filings_rag (latest 10-K, plus the latest 10-Q when asked), ranked by BM25
over section-bounded chunks; nothing is embedded and no index is needed.
"""
from __future__ import annotations

import logging
import math
from typing import List, Optional, Sequence

from app.services.copilot.models import FilingChunkFact

logger = logging.getLogger(__name__)

# copilot.retrieval / search_filings tool section names -> filings_rag section keys
SECTION_MAP = {
    "business": "business", "risk factors": "risk_factors", "md&a": "mdna", "mda": "mdna",
    "quantitative market risk": "market_risk", "market risk": "market_risk",
    "financial statements": "financial_statements",
}
METHOD = "BM25 (k1=1.2, b=0.75) over live EDGAR filings (vector index unavailable)"


def _section_key(section: Optional[str]) -> Optional[str]:
    if not section:
        return None
    from app.services.copilot.filings_rag.parse import SECTION_KEYS
    k = SECTION_MAP.get(section.strip().lower(), section.strip().lower())
    return k if k in SECTION_KEYS else None


def search(query: str, ticker: str, *, filing_types: Optional[Sequence[str]] = None,
           section: Optional[str] = None, limit: int = 4, token_budget: int = 3500,
           svc=None) -> List[FilingChunkFact]:
    """Blocking (EDGAR download + parse on a cold cache); call via asyncio.to_thread."""
    from app.services.copilot.filings_rag.retrieve import retrieve, select_docs
    from app.services.copilot.filings_rag.store import get_service
    from app.services.copilot.sources import looks_injected
    ticker = (ticker or "").upper()
    if not ticker or not (query or "").strip():
        return []
    forms = [f for f in (filing_types or ["10-K"]) if f in ("10-K", "10-Q", "8-K")] or ["10-K"]
    svc = svc or get_service()
    sel = select_docs(svc, ticker, forms, 1)
    if not sel.docs:
        logger.info("filings fallback: no filings for %s (%s)", ticker, "; ".join(sel.unavailable)[:200])
        return []
    key = _section_key(section)
    per_chunk_words = max(120, int(token_budget / max(1, limit) / 1.3))
    hits = retrieve(svc, sel, query, sections=[key] if key else None, limit=limit, expand_words=per_chunk_words)
    out: List[FilingChunkFact] = []
    used = 0
    for h in hits:
        words = h.excerpt.split()
        text = " ".join(words[:per_chunk_words])
        cost = math.ceil(len(text.split()) * 1.3)
        if used + cost > token_budget and out:
            break
        used += cost
        fy = None
        try:
            fy = int((h.report_date or h.filing_date or "")[:4]) or None
        except ValueError:
            pass
        out.append(FilingChunkFact(
            id=f"filing:{h.id.split(':', 1)[-1][:12]}",
            source=f"SEC {h.form} (EDGAR, accession {h.accession})",
            as_of=h.filing_date, ticker=ticker, filing_type=h.form, fiscal_year=fy,
            section=h.section, filed_date=h.filing_date, accession=h.accession, url=h.url,
            text=text, score=float(h.score or 0.0), suspicious=h.suspicious or looks_injected(text),
            subheading=h.subheading, document=h.document, char_start=h.char_start, char_end=h.char_end))
    return out
