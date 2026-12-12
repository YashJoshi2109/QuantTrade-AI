"""Stock insights document: section ids, titles, versions, access rules.

One JSON document per symbol (see docs/ai-insights-design.md). It is built
either by the model (validated point by point) or deterministically from the
structured data, and always has the same shape.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

SCHEMA_VERSION = 1
# Bump when the prompt, the metric set or validation changes what a cached
# document would contain: old cache entries are then simply never read again.
PROMPT_VERSION = "insights-v2"

SECTIONS: Tuple[Tuple[str, str], ...] = (
    ("summary", "Summary"),
    ("changes", "What changed in the latest filing"),
    ("growth", "Growth"),
    ("margins", "Margins"),
    ("cash_flow", "Cash flow"),
    ("balance_sheet", "Balance sheet"),
    ("risks", "Key risks from the filing"),
    ("events", "Upcoming dates"),
    ("watch", "What to watch"),
)
SECTION_IDS: Tuple[str, ...] = tuple(s for s, _ in SECTIONS)
SECTION_TITLES: Dict[str, str] = dict(SECTIONS)

# Written by the model (events are always built from the calendar feeds).
AI_SECTIONS: Tuple[str, ...] = ("summary", "changes", "growth", "margins", "cash_flow",
                                "balance_sheet", "risks", "watch")
# Signed-out visitors see these in full; every other section is "locked".
PREVIEW_SECTIONS: Tuple[str, ...] = ("summary", "changes")

MAX_POINTS = 4
MAX_POINT_CHARS = 280
MAX_SUMMARY_CHARS = 480

DISCLAIMER = ("Informational only, not investment advice. Figures come from the SEC filings and data "
              "providers listed under sources; check them before relying on them.")
LOCKED_MESSAGE = ("Sign in with a free account to see growth, margins, cash flow, balance sheet, "
                  "risks from the filing, upcoming dates and what to watch.")

UNAVAILABLE_TEXT = {
    "not_company": "Filing-based insights apply to operating companies. This symbol is a fund, index, "
                   "currency or crypto asset, which does not file 10-K or 10-Q reports.",
    "unknown_symbol": "This symbol is not in our database, so there are no filings to summarize.",
    "foreign_filer": "This company files annual 20-F and current 6-K reports as a foreign issuer, usually "
                     "under IFRS. We do not parse those statements yet, so there are no figures to summarize. "
                     "Open the filings list for the original documents.",
    "no_statements": "No 10-K or 10-Q financial statements have been parsed for this company yet. Recent "
                     "listings and companies that have not filed a periodic report have none.",
}


def point(text: str, metric_ids: Optional[List[str]] = None, source_ids: Optional[List[str]] = None,
          origin: str = "data") -> Dict[str, Any]:
    return {"text": text, "metric_ids": list(dict.fromkeys(metric_ids or [])),
            "source_ids": list(dict.fromkeys(source_ids or [])), "origin": origin}


def section(sid: str, points: List[Dict[str, Any]], note: Optional[str] = None,
            status: Optional[str] = None) -> Dict[str, Any]:
    st = status or ("ok" if points else "unavailable")
    return {"id": sid, "title": SECTION_TITLES[sid], "status": st, "points": points, "note": note}
