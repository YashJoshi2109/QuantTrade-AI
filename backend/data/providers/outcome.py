"""Explicit outcome of one OHLCV fetch.

An HTTP 200 with a null or empty body is NOT evidence that a security does not
exist. Free vendors answer 200-and-empty for an unknown symbol, a symbol they
dropped, a throttled client and a transient backend fault alike. So the result
of a fetch is one of five states, and only ``NOT_FOUND`` (the vendor said, in
so many words, that it has no such symbol) is a confirmed absence, and even
then only at that vendor for that symbol string.

    DATA          at least one bar in the requested range
    EMPTY_200     the vendor answered successfully with no bars: unresolved, retry later
    NOT_FOUND     the vendor explicitly reported the symbol as unknown (e.g. HTTP 404)
    RATE_LIMITED  the vendor throttled us (HTTP 429 or its quota message): retry later
    ERROR         transport, timeout, parse or library failure: retry later
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

import pandas as pd


class FetchStatus(str, Enum):
    DATA = "data"
    EMPTY_200 = "empty_200"
    NOT_FOUND = "not_found"
    RATE_LIMITED = "rate_limited"
    ERROR = "error"


RETRYABLE_STATUSES = frozenset({FetchStatus.EMPTY_200, FetchStatus.RATE_LIMITED, FetchStatus.ERROR})


@dataclass
class FetchResult:
    status: FetchStatus
    provider: str
    symbol: str
    bars: pd.DataFrame = field(default_factory=pd.DataFrame)
    http_status: Optional[int] = None
    detail: str = ""
    # "raw" (unadjusted), "adjusted" or "unknown". Only "raw" may enter the raw price store.
    price_basis: str = "unknown"
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        self.status = FetchStatus(self.status)
        if self.bars is None:
            self.bars = pd.DataFrame()
        if self.status is FetchStatus.DATA and self.bars.empty:
            raise ValueError("FetchStatus.DATA requires at least one bar")
        if self.status is not FetchStatus.DATA and not self.bars.empty:
            raise ValueError(f"{self.status.value} must not carry bars")

    @property
    def has_data(self) -> bool:
        return self.status is FetchStatus.DATA

    @property
    def retryable(self) -> bool:
        return self.status in RETRYABLE_STATUSES

    @property
    def unresolved(self) -> bool:
        """True when the fetch says nothing either way about the symbol."""
        return self.status in RETRYABLE_STATUSES

    @property
    def confirmed_absent_at_vendor(self) -> bool:
        """The vendor explicitly reported the symbol unknown. This is about one
        vendor and one symbol string; it is not proof the security never existed."""
        return self.status is FetchStatus.NOT_FOUND

    def summary(self) -> dict:
        return {
            "status": self.status.value,
            "provider": self.provider,
            "http_status": self.http_status,
            "detail": self.detail,
            "retryable": self.retryable,
            "confirmed_absent_at_vendor": self.confirmed_absent_at_vendor,
            "rows": int(len(self.bars)),
            "price_basis": self.price_basis,
        }


def combine_results(symbol: str, attempts: list) -> FetchResult:
    """Final outcome for a symbol after trying several providers.

    The first ``DATA`` wins. Otherwise the symbol is ``NOT_FOUND`` only when
    every provider that was tried said so; any throttle, error or empty-200
    keeps it unresolved (rate-limited > error > empty-200)."""
    for r in attempts:
        if r.has_data:
            return r
    if not attempts:
        return FetchResult(FetchStatus.ERROR, "none", symbol, detail="no provider configured")
    statuses = [r.status for r in attempts]
    if all(s is FetchStatus.NOT_FOUND for s in statuses):
        final = FetchStatus.NOT_FOUND
    elif FetchStatus.RATE_LIMITED in statuses:
        final = FetchStatus.RATE_LIMITED
    elif FetchStatus.ERROR in statuses:
        final = FetchStatus.ERROR
    else:
        final = FetchStatus.EMPTY_200
    detail = "; ".join(f"{r.provider}={r.status.value}" + (f" ({r.detail})" if r.detail else "") for r in attempts)
    return FetchResult(final, "+".join(r.provider for r in attempts), symbol, detail=detail)
