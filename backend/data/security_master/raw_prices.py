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
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.security_master import RawPriceBar, Security, utcnow_naive
from data.research_db.guard import require_research_bind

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
        require_research_bind(session)       # never the production database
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

    def append_bars_bulk(
        self,
        security_id: str,
        source: str,
        bars: Iterable[RawBar],
        *,
        price_basis: str,
        recorded_at: Optional[datetime] = None,
        insert_rows: int = 1000,
    ) -> AppendReport:
        """``append_bars`` for a bulk backfill: the same rules, set-based.

        ``append_bars`` is the reference implementation and sends one SELECT per
        bar. This sends ONE SELECT for the delivery's date range (every stored
        version of every bar in it), decides insert / unchanged / restatement
        in memory with the same comparisons, and writes the new rows with
        multi-row INSERTs of at most ``insert_rows`` rows. Stored rows are
        identical to what ``append_bars`` would have stored
        (``tests/data/test_raw_prices_bulk.py`` proves it on randomised
        deliveries, restatements and duplicates included).

        One deliberate difference: every bar is validated before the first row
        is written, so a delivery that is rejected (a restatement recorded
        before the version it restates) writes nothing, where ``append_bars``
        raises with earlier bars of the delivery still pending in the session.
        """
        if price_basis != PRICE_BASIS_RAW:
            raise AdjustedPriceError(
                f"raw price store accepts only price_basis='raw'; got {price_basis!r} from {source}"
            )
        if self.session.get(Security, security_id) is None:
            raise KeyError(f"unknown security_id {security_id!r}")
        recorded = to_utc_naive(recorded_at)
        report = AppendReport()
        bars = list(bars)
        seen: set = set()
        for b in bars:
            if b.bar_date in seen:
                raise ValueError(f"duplicate bar date {b.bar_date} in one delivery for {security_id}/{source}")
            seen.add(b.bar_date)
        if not bars:
            return report
        self.session.flush()        # rows added through the ORM in this transaction must be visible below
        t = RawPriceBar.__table__
        latest: dict = {}           # bar_date -> (version, values, recorded_at) of the highest version
        stmt = (select(t.c.bar_date, t.c.version, t.c.open, t.c.high, t.c.low, t.c.close, t.c.volume, t.c.recorded_at)
                .where(t.c.security_id == security_id, t.c.source == source,
                       t.c.bar_date >= min(seen), t.c.bar_date <= max(seen)))
        for d, version, o, h, l, c, v, rec in self.session.execute(stmt):
            if d in seen and (d not in latest or version > latest[d][0]):
                latest[d] = (version, (o, h, l, c, v), rec)
        rows = []
        for bar in bars:
            prev = latest.get(bar.bar_date)
            if prev is not None:
                if prev[1] == bar.values():
                    report.unchanged += 1
                    continue
                if recorded < prev[2]:
                    raise ValueError(
                        f"restatement of {security_id}/{source}/{bar.bar_date} recorded_at {recorded} "
                        f"is before version {prev[0]} ({prev[2]})"
                    )
                report.restated += 1
            else:
                report.inserted += 1
            rows.append({"security_id": security_id, "source": source, "bar_date": bar.bar_date,
                         "open": bar.open, "high": bar.high, "low": bar.low, "close": bar.close,
                         "volume": bar.volume, "version": (prev[0] + 1) if prev is not None else 1,
                         "recorded_at": recorded})
        step = max(1, int(insert_rows))
        for i in range(0, len(rows), step):
            self.session.execute(t.insert(), rows[i:i + step])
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
