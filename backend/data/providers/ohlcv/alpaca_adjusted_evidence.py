"""Vendor-adjusted closes, fetched ONLY as evidence for corporate-action reconciliation.

This is the one place in the offline pipeline that asks Alpaca for
``adjustment=all``. It exists because the ratio of the vendor's adjusted close
to its raw close steps on every split and dividend ex-date, which is an
independent witness of the corporate actions the vendor applied (measured
2026-12-03: the factor for MSFT stepped on four 2024 ex-dates while the
corporate-actions endpoint returned three of those dividends).

It is deliberately separate from ``AlpacaRawProvider`` and shares no code path
with it: the raw provider still cannot send anything but ``adjustment=raw``.
What this module returns cannot be stored as a price:

* the result type is ``AdjustedCloseEvidence``, a date -> close mapping. It is
  not a ``RawBar``, not a provider frame and has no open/high/low/volume, so
  ``bars_from_frame`` and ``RawPriceStore.append_bars`` have nothing to take.
* its ``price_basis`` is ``"adjusted:all"``, which ``RawPriceStore`` refuses.
* nothing is cached to disk.

Only ``data.security_master.action_reconcile`` (and the owner-run script that
drives it) may import this module; a test enforces that.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, Optional

from data.providers.alpaca_http import BARS_PATH, AlpacaMarketDataHttp
from data.providers.ohlcv.alpaca import PAGE_LIMIT, SUPPORTED_FEEDS, et_date

EVIDENCE_ADJUSTMENT = "all"
PRICE_BASIS_ADJUSTED_EVIDENCE = "adjusted:all"
_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,15}$")
_ASOF_RE = re.compile(r"^(-|\d{4}-\d{2}-\d{2})$")


@dataclass(frozen=True)
class AdjustedCloseEvidence:
    """Adjusted closes of one symbol and range. Evidence, never a price series to store."""
    symbol: str
    feed: str
    start: date
    end: date
    asof: str
    complete: bool                                   # every page arrived; False = do not rely on it
    http_status: Optional[int]
    detail: str
    closes: Dict[date, float] = field(default_factory=dict)
    request: Dict[str, Any] = field(default_factory=dict)
    price_basis: str = PRICE_BASIS_ADJUSTED_EVIDENCE
    adjustment: str = EVIDENCE_ADJUSTMENT

    @property
    def usable(self) -> bool:
        return self.complete and bool(self.closes)


class AlpacaAdjustedEvidence:
    """GET /v2/stocks/bars with ``adjustment=all``; keeps the closes only."""

    def __init__(self, http: AlpacaMarketDataHttp, *, feed: str = "sip", max_pages: int = 20) -> None:
        if feed not in SUPPORTED_FEEDS:
            raise ValueError(f"feed must be one of {SUPPORTED_FEEDS}, got {feed!r}")
        self.http = http
        self.feed = feed
        self.max_pages = int(max_pages)

    def fetch_adjusted_closes_for_reconciliation(self, symbol: str, start: date, end: date, *,
                                                 asof: Optional[str] = None) -> AdjustedCloseEvidence:
        """Use the same ``asof`` the raw bars of the range were fetched with, so
        both series are the same company's."""
        sym = str(symbol or "").strip().upper()
        label = asof if asof is not None else "vendor-default"

        def result(complete: bool, status: Optional[int], detail: str, closes=None, request=None):
            return AdjustedCloseEvidence(sym, self.feed, start, end, label, complete, status, detail,
                                         closes or {}, request or {})

        if not _SYMBOL_RE.match(sym):
            return result(False, None, f"symbol {symbol!r} is not a valid request symbol; nothing was requested")
        if asof is not None and not _ASOF_RE.match(asof):
            return result(False, None, f"asof must be '-' or YYYY-MM-DD, got {asof!r}; nothing was requested")
        if end < start:
            return result(False, None, "end is before start; nothing was requested")
        params: Dict[str, Any] = {
            "symbols": sym, "timeframe": "1Day", "start": f"{start.isoformat()}T00:00:00Z",
            "end": f"{end.isoformat()}T23:59:59Z", "adjustment": EVIDENCE_ADJUSTMENT, "feed": self.feed,
            "limit": PAGE_LIMIT, "sort": "asc",
        }
        if asof is not None:
            params["asof"] = asof
        paged = self.http.get_pages(BARS_PATH, params, max_pages=self.max_pages)
        if not paged.complete:
            return result(False, paged.last.status,
                          paged.last.error or "paging did not finish; partial evidence discarded", request=params)
        closes: Dict[date, float] = {}
        try:
            for body in paged.pages:
                for key, items in ((body.get("bars") or {}).items()):
                    if str(key).upper() != sym:
                        continue
                    for r in items or []:
                        d = et_date(r["t"])
                        if d in closes:
                            raise ValueError(f"two adjusted bars for {d}")
                        if start <= d <= end:
                            closes[d] = float(r["c"])
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            return result(False, 200, f"malformed response: {type(e).__name__}: {e}", request=params)
        if not closes:
            return result(True, 200, "HTTP 200 with no adjusted bars for the symbol", request=params)
        return result(True, 200, f"feed={self.feed} adjustment={EVIDENCE_ADJUSTMENT} asof={label}", closes, params)


__all__ = ["AdjustedCloseEvidence", "AlpacaAdjustedEvidence", "EVIDENCE_ADJUSTMENT",
           "PRICE_BASIS_ADJUSTED_EVIDENCE"]
