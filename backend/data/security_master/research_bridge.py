"""Security master -> research backtest, against the backtest's real types.

``data.security_master.adapters`` is duck-typed and imports neither neighbour.
This module is the one place that imports both sides, so the shapes are checked
by the interpreter and not by a stand-in:

* ``discovery_mappings``        discovery records -> registry rows, limited to the
                                discovery layer's mappable security classes
* ``backtest_history_adapter``  ``HistoryStatusProvider`` + ``TerminalEvidenceProvider``
                                returning ``ml.research_backtest`` enum members
                                (the engine compares them by identity)
* ``TotalReturnBarSource``      ``BarSource`` over ``RawPriceStore`` +
                                ``total_return_frame``: open and close of one
                                security on one total-return basis
* ``point_in_time_signals``     signals built from prices adjusted only with the
                                corporate actions known on each signal date
* ``exchange_calendar``         the backtest's session-list calendar filled from the
                                pipeline's one authoritative ``trading_calendar``

Offline research code. ``ml.research_backtest`` is pure Python and imports
nothing from here; the web app imports neither (tests enforce both).

Seam for a rename state machine: every read here is keyed by security ID and
by date. Nothing in this module resolves a ticker, so gating an ingest across
a rename date belongs in ``data.ingestion`` in front of
``RawPriceStore.append_bars``; no function here needs to change for it.
"""
from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import pandas as pd
from sqlalchemy.orm import Session

from app.models.security_master import Security
from data.providers.identifiers.cusip import MAPPABLE_CLASSES
from data.security_master.adapters import (BacktestEvidenceRow, BacktestHistoryAdapter, BacktestStatusRow,
                                           mappings_from_discovery_records)
from data.security_master.identifiers import IdentifierMapping
from data.security_master.raw_prices import RawPriceStore
from data.security_master.returns import total_return_frame
from data.security_master.trading_calendar import TradingCalendar as ExchangeCalendar
from ml.research_backtest import terminal as bt
from ml.research_backtest.data import Bar, PointInTimeView, Strategy, TradingCalendar


class BarBasisError(ValueError):
    """A security's bars cannot be put on one total-return basis as of the date asked for."""


def discovery_mappings(records: Iterable[Any]) -> Tuple[List[IdentifierMapping], List[Tuple[Any, str]]]:
    """Discovery mapping records -> registry rows, for the classes the discovery
    layer itself treats as mappable (equity, ADR, fund, other). Notes, warrants,
    preferred shares and option pseudo-CUSIPs get no security ID."""
    return mappings_from_discovery_records(records, security_classes=MAPPABLE_CLASSES)


def _status(row: BacktestStatusRow) -> bt.SecurityStatus:
    return bt.SecurityStatus(security_id=row.security_id, status=bt.HistoryStatus(row.status),
                             effective_date=row.effective_date, failure_confirmed=row.failure_confirmed,
                             evidence_source=row.evidence_source)


def _evidence(row: BacktestEvidenceRow) -> bt.TerminalEvidence:
    return bt.TerminalEvidence(kind=bt.TerminalBasis(row.kind), value=row.value, source=row.source,
                               reference_price=row.reference_price, as_of=row.as_of, verified=row.verified)


def backtest_history_adapter(session: Session, as_of: date, price_source: str) -> BacktestHistoryAdapter:
    """The history adapter wired to the backtest's own ``SecurityStatus`` /
    ``TerminalEvidence`` types. ``price_source`` is required: without it a final
    trading price or a recovery value has no reference close and the backtest
    rejects it."""
    if not (price_source or "").strip():
        raise ValueError("price_source is required: price-based terminal evidence needs a reference close")
    return BacktestHistoryAdapter(session, as_of, price_source, status_factory=_status,
                                  evidence_factory=_evidence)


class TotalReturnBarSource:
    """``ml.research_backtest.data.BarSource`` over the raw price store.

    A bar is ``Bar(close=adj_close, open=adj_open, volume=raw volume)`` from
    ``total_return_frame(session, security_id, source, as_of)``: both prices
    carry the same back-adjustment factor, so a ratio of any two prices of one
    security is the total return between them, with dividends reinvested at
    the ex-date close. The last bar's close is the raw close, which is also the
    reference price ``backtest_history_adapter`` hands to terminal evidence
    when it is bound to the same ``as_of`` and ``source``.

    Only bars dated on or before ``as_of`` and corporate actions known on or
    before ``as_of`` are read. Fail-closed cases:

    * a security ID that is not in the security master raises ``KeyError``
      (a typo must not look like a security without bars)
    * a spin-off with no recorded value makes the whole adjusted series
      undefined: ``BarBasisError``, not a silently unadjusted price
    """

    def __init__(self, session: Session, source: str, as_of: date, *,
                 recorded_as_of: Optional[datetime] = None) -> None:
        if not (source or "").strip():
            raise ValueError("source (the raw vendor series) is required")
        self.session = session
        self.source = source
        self.as_of = as_of
        self.recorded_as_of = recorded_as_of
        self._bars: Dict[str, Dict[date, Bar]] = {}

    def known_on(self, as_of: date) -> "TotalReturnBarSource":
        """The same series as it could be computed on another date."""
        return TotalReturnBarSource(self.session, self.source, as_of, recorded_as_of=self.recorded_as_of)

    def _load(self, security_id: str) -> Dict[date, Bar]:
        if security_id in self._bars:
            return self._bars[security_id]
        if self.session.get(Security, security_id) is None:
            raise KeyError(f"unknown security_id {security_id!r}")
        frame = total_return_frame(self.session, security_id, self.source, self.as_of,
                                   recorded_as_of=self.recorded_as_of)
        volumes = {b.bar_date: b.volume for b in RawPriceStore(self.session).get_bars(
            security_id, self.source, end=self.as_of, recorded_as_of=self.recorded_as_of)}
        out: Dict[date, Bar] = {}
        for row in frame.itertuples(index=False):
            d = pd.Timestamp(row.date).date()
            if not (math.isfinite(row.adj_close) and math.isfinite(row.adj_open)):
                raise BarBasisError(
                    f"{security_id}/{self.source} as of {self.as_of}: adjusted price on {d} is undefined "
                    "(a spin-off without a recorded value, or a non-positive raw close)")
            out[d] = Bar(close=float(row.adj_close), open=float(row.adj_open), volume=volumes.get(d))
        self._bars[security_id] = out
        return out

    def bar(self, security_id: str, session: date) -> Optional[Bar]:
        return self._load(security_id).get(session)

    def last_session(self, security_id: str) -> Optional[date]:
        bars = self._load(security_id)
        return max(bars) if bars else None

    def sessions(self, security_ids: Iterable[str]) -> List[date]:
        """Union of the bar dates of ``security_ids`` (a fallback calendar; an
        exchange calendar is better when one is available)."""
        return sorted({d for sid in security_ids for d in self._load(sid)})

    def calendar(self, security_ids: Iterable[str]) -> TradingCalendar:
        return TradingCalendar(self.sessions(security_ids))


def point_in_time_signals(
    strategy: Strategy,
    bars: TotalReturnBarSource,
    calendar: TradingCalendar,
    signal_sessions: Optional[Sequence[date]] = None,
) -> Dict[date, Dict[str, float]]:
    """``generate_signals`` with prices as they could be computed on each signal date.

    ``bars`` bound to the evaluation date is right for marks and fills (the
    holder did receive a dividend that the data vendor published late), but a
    signal at session ``t`` must not see an adjustment for an action that
    became known after ``t``. Here the strategy at ``t`` reads
    ``bars.known_on(t)``."""
    out: Dict[date, Dict[str, float]] = {}
    for t in (signal_sessions if signal_sessions is not None else calendar.sessions):
        if not calendar.is_session(t):
            raise ValueError(f"{t} is not a trading session; signals are stamped at a session close")
        weights: Optional[Mapping[str, float]] = strategy(PointInTimeView(bars.known_on(t), calendar, t))
        if weights is not None:
            out[t] = dict(weights)
    return out


def exchange_calendar(start: date, end: date, *, calendar: Optional[ExchangeCalendar] = None) -> TradingCalendar:
    """The research backtest's calendar for [start, end], taken from the pipeline's
    authoritative trading calendar (``data.security_master.trading_calendar``).

    The backtest calendar holds no rule of its own: it is an explicit session
    list. This adapter is the one place that fills it from the exchange
    calendar, so a backtest and the data pipeline cannot disagree about which
    days are sessions. The backtest's behaviour is unchanged: it still receives
    an ``ml.research_backtest.data.TradingCalendar`` and is bounded by its list
    (``next_session`` past ``end`` is None)."""
    return TradingCalendar((calendar or ExchangeCalendar()).sessions(start, end))


def history_status_name_map() -> Dict[str, str]:
    """Security-master status value -> backtest status value, for every status.
    The two packages name one class differently (acquired_merged / acquired)."""
    from data.security_master.adapters import _BACKTEST_STATUS_NAME
    from data.security_master.status import HistoryStatus

    return {s.value: _BACKTEST_STATUS_NAME.get(s, s.value) for s in HistoryStatus}


__all__ = ["BarBasisError", "TotalReturnBarSource", "backtest_history_adapter", "discovery_mappings",
           "exchange_calendar", "history_status_name_map", "point_in_time_signals"]
