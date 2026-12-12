"""Bounded ingest of Alpaca corporate actions into the corporate action store.

    symbols + date range -> GET /v1/corporate-actions -> map_corporate_actions -> CorporateActionStore.record

By default only actions observed on or before their effective date are
recorded, with ``known_at`` = the day of this run (first-hand knowledge). The
vendor gives no announcement date, so history fetched after the fact has no
honest ``known_at`` and is skipped unless the caller opts in to the explicit
upper bound (see ``data.security_master.alpaca_actions``).

The caller says which security each symbol is: ``securities`` maps symbol ->
security ID. A record for a symbol that is not in the map is skipped and
counted. Nothing here creates a security or resolves a ticker by guessing.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Dict, Optional, Sequence

from sqlalchemy.orm import Session

from data.providers.alpaca_http import CORPORATE_ACTIONS_PATH, AlpacaMarketDataHttp
from data.security_master.alpaca_actions import KnownAtPolicy, map_corporate_actions
from data.security_master.corporate_actions import CorporateActionStore

MAX_SYMBOLS = 25
MAX_SPAN_DAYS = 366 * 3


@dataclass
class ActionIngestReport:
    status: str                                   # stored | error | rate_limited
    detail: str = ""
    http_status: Optional[int] = None
    recorded: int = 0                             # new versions written
    unchanged: int = 0
    skipped: Dict[str, int] = field(default_factory=dict)
    pagination_complete: bool = False


def ingest_corporate_actions(
    session: Session,
    http: AlpacaMarketDataHttp,
    securities: Dict[str, str],
    start_date: str,
    end_date: str,
    *,
    observed_on: date,
    policy: KnownAtPolicy = KnownAtPolicy.OBSERVED,
    types: Optional[Sequence[str]] = None,
    max_pages: int = 10,
) -> ActionIngestReport:
    start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if end < start or (end - start).days > MAX_SPAN_DAYS:
        raise ValueError(f"date range must be ordered and at most {MAX_SPAN_DAYS} days")
    symbols = sorted({s.strip().upper() for s in securities})
    if not symbols or len(symbols) > MAX_SYMBOLS:
        raise ValueError(f"between 1 and {MAX_SYMBOLS} symbols per run")
    by_symbol = {s.strip().upper(): sid for s, sid in securities.items()}

    params = {"symbols": ",".join(symbols), "start": start_date, "end": end_date, "limit": 1000, "sort": "asc"}
    if types:
        params["types"] = ",".join(types)
    paged = http.get_pages(CORPORATE_ACTIONS_PATH, params, max_pages=max_pages)
    if not paged.complete:
        # A partial list would silently miss actions; record nothing.
        code = paged.last.status
        return ActionIngestReport("rate_limited" if code == 429 else "error", http_status=code,
                                  detail=paged.last.error or "paging did not finish; nothing recorded")

    mapped = map_corporate_actions(paged.pages, observed_on=observed_on, policy=policy)
    report = ActionIngestReport("stored", http_status=200, skipped=dict(mapped.skipped), pagination_complete=True)
    store = CorporateActionStore(session)
    for item in mapped.mapped:
        security_id = by_symbol.get(item.symbol)
        if security_id is None:
            report.skipped["symbol not in the securities map"] = (
                report.skipped.get("symbol not in the securities map", 0) + 1)
            continue
        before = len(store.versions(security_id, item.record.action_key))
        store.record(security_id, item.record)
        if len(store.versions(security_id, item.record.action_key)) > before:
            report.recorded += 1
        else:
            report.unchanged += 1
    return report
