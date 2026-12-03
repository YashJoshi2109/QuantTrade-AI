"""Immutable raw price bars.

Bars are the vendor's raw, unadjusted values, keyed by security ID (never by
ticker) and by vendor. They are append-only:

* the first time a (security, source, date) is seen it is stored as version 1
* the same values again are a no-op, so re-ingesting is safe
* different values are a vendor restatement, stored as the next version; the
  earlier version stays readable

Reads return the latest version, or the latest version recorded on or before
``recorded_as_of`` so that a past research run can be reproduced exactly.

Adjusted prices never enter this store: an adjusted series is rewritten end to
end after every split or dividend, which would look like a restatement of every
bar. Adjusted series are derived on read (``data.security_master.returns``).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Iterable, List, Optional, Tuple

import pandas as pd
from sqlalchemy.orm import Session

from app.models.security_master import RawPriceBar, Security, utcnow_naive

PRICE_BASIS_RAW = "raw"


class AdjustedPriceError(ValueError):
    """Raised when a series that is not known to be raw is offered to the raw store."""


@dataclass(frozen=True)
class RawBar:
    bar_date: date
    open: float
    high: float
    low: float
    close: float
    volume: float

    def values(self) -> Tuple[float, float, float, float, float]:
        return (self.open, self.high, self.low, self.close, self.volume)


@dataclass
class AppendReport:
    inserted: int = 0
    unchanged: int = 0
    restated: int = 0


def to_utc_naive(ts: Optional[datetime]) -> datetime:
    if ts is None:
        return utcnow_naive()
    if ts.tzinfo is not None:
        ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
    return ts


def bars_from_frame(df: pd.DataFrame) -> Tuple[List[RawBar], int]:
    """Provider frame (date, open, high, low, close, volume) -> raw bars.

    Rows with a null in any OHLCV field are not bars and are returned as a
    count, not stored and not guessed."""
    bars: List[RawBar] = []
    skipped = 0
    if df is None or df.empty:
        return bars, skipped
    for row in df.sort_values("date").itertuples(index=False):
        vals = [getattr(row, c) for c in ("open", "high", "low", "close", "volume")]
        if any(v is None or (isinstance(v, float) and math.isnan(v)) or pd.isna(v) for v in vals):
            skipped += 1
            continue
        bars.append(RawBar(pd.Timestamp(row.date).date(), *[float(v) for v in vals]))
    return bars, skipped


class RawPriceStore:
    def __init__(self, session: Session) -> None:
        self.session = session

    def append_bars(
        self,
        security_id: str,
        source: str,
        bars: Iterable[RawBar],
        *,
        price_basis: str,
        recorded_at: Optional[datetime] = None,
    ) -> AppendReport:
        if price_basis != PRICE_BASIS_RAW:
            raise AdjustedPriceError(
                f"raw price store accepts only price_basis='raw'; got {price_basis!r} from {source}"
            )
        if self.session.get(Security, security_id) is None:
            raise KeyError(f"unknown security_id {security_id!r}")
        recorded = to_utc_naive(recorded_at)
        report = AppendReport()
        bars = list(bars)
        dates = [b.bar_date for b in bars]
        if len(set(dates)) != len(dates):
            dup = next(d for d in dates if dates.count(d) > 1)
            raise ValueError(f"duplicate bar date {dup} in one delivery for {security_id}/{source}")
        for bar in bars:
            latest = (
                self.session.query(RawPriceBar)
                .filter_by(security_id=security_id, source=source, bar_date=bar.bar_date)
                .order_by(RawPriceBar.version.desc())
                .first()
            )
            if latest is not None:
                if (latest.open, latest.high, latest.low, latest.close, latest.volume) == bar.values():
                    report.unchanged += 1
                    continue
                if recorded < latest.recorded_at:
                    raise ValueError(
                        f"restatement of {security_id}/{source}/{bar.bar_date} recorded_at {recorded} "
                        f"is before version {latest.version} ({latest.recorded_at})"
                    )
                report.restated += 1
            else:
                report.inserted += 1
            self.session.add(RawPriceBar(
                security_id=security_id, source=source, bar_date=bar.bar_date,
                open=bar.open, high=bar.high, low=bar.low, close=bar.close, volume=bar.volume,
                version=(latest.version + 1) if latest is not None else 1,
                recorded_at=recorded,
            ))
        self.session.flush()
        return report

    def _rows(self, security_id: str, source: str, start: Optional[date], end: Optional[date],
              recorded_as_of: Optional[datetime]) -> List[RawPriceBar]:
        q = self.session.query(RawPriceBar).filter_by(security_id=security_id, source=source)
        if start is not None:
            q = q.filter(RawPriceBar.bar_date >= start)
        if end is not None:
            q = q.filter(RawPriceBar.bar_date <= end)
        if recorded_as_of is not None:
            q = q.filter(RawPriceBar.recorded_at <= to_utc_naive(recorded_as_of))
        best: dict = {}
        for r in q.all():
            if r.bar_date not in best or r.version > best[r.bar_date].version:
                best[r.bar_date] = r
        return [best[d] for d in sorted(best)]

    def get_bars(
        self,
        security_id: str,
        source: str,
        *,
        start: Optional[date] = None,
        end: Optional[date] = None,
        recorded_as_of: Optional[datetime] = None,
    ) -> List[RawBar]:
        """Latest version of each bar (as recorded on or before ``recorded_as_of``), oldest first."""
        return [RawBar(r.bar_date, r.open, r.high, r.low, r.close, r.volume)
                for r in self._rows(security_id, source, start, end, recorded_as_of)]

    def versions(self, security_id: str, source: str, bar_date: date) -> List[Tuple[int, RawBar, datetime]]:
        rows = (
            self.session.query(RawPriceBar)
            .filter_by(security_id=security_id, source=source, bar_date=bar_date)
            .order_by(RawPriceBar.version)
            .all()
        )
        return [(r.version, RawBar(r.bar_date, r.open, r.high, r.low, r.close, r.volume), r.recorded_at)
                for r in rows]
