"""Data health of the point-in-time stores, in the shape the monitoring job reads.

``ml.monitoring.interfaces.DataHealthSource`` is a structural protocol with
five methods. ``PitDataHealth`` implements them over the raw price store, the
corporate action store, the coverage / quality records and the rename
lifecycle. It does not import the monitoring package (the data pipeline imports
nothing from ``ml`` except through ``research_bridge``); a test checks it
against the real protocol and runs the job's own checks on it.

What each method reports, as of ``as_of`` (a date) for ``universe`` (security IDs):

* ``newest_input_at``      ``raw_price_bars``: the close of the newest bar's session
                           (Eastern, 16:00 or the early close) over the universe;
                           ``corporate_actions``: when the newest action row was stored.
                           None when the input holds nothing.
* ``expected_universe``    the security IDs given
* ``covered``              the IDs whose latest ``lookback_sessions`` sessions on or before
                           ``as_of`` are ``COVERED`` by raw-bar coverage with no open blocking
                           event. Unknown is not covered.
* ``open_quality_events``  open *blocking* quality events of the universe. Informational
                           events (a halted session, a restated bar, a small dividend the
                           prices cannot confirm) are facts about the data, not faults,
                           and are not counted; ``open_informational_events`` has them.
* ``quarantined_items``    rename transitions of the universe currently QUARANTINED;
                           None when the rename-lifecycle tables do not exist.

Bound to a ``PinnedData`` (``from_snapshot``) every read is restricted to what
the snapshot pinned.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Dict, List, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from app.models.security_master import CorporateAction, RawPriceBar
from data.security_master.quality import CoverageKind, QualityStore
from data.security_master.trading_calendar import TradingCalendar

_ET = ZoneInfo("America/New_York")
INPUT_RAW_BARS = "raw_price_bars"
INPUT_ACTIONS = "corporate_actions"


class PitDataHealth:
    def __init__(self, session: Session, universe: Sequence[str], price_source: str, as_of: date, *,
                 lookback_sessions: int = 1, calendar: Optional[TradingCalendar] = None,
                 high_water: Optional[Mapping[str, int]] = None) -> None:
        if lookback_sessions < 1:
            raise ValueError("lookback_sessions must be at least 1")
        if not (price_source or "").strip():
            raise ValueError("price_source (the raw vendor series) is required")
        self.session = session
        self.universe = sorted(set(universe))
        self.price_source = price_source
        self.as_of = as_of
        self.lookback_sessions = lookback_sessions
        self.calendar = calendar or TradingCalendar()
        self.high_water = dict(high_water) if high_water is not None else None
        self.quality = QualityStore(session, calendar=self.calendar, high_water=self.high_water)

    @classmethod
    def from_snapshot(cls, pinned, *, as_of: Optional[date] = None, lookback_sessions: int = 1) -> "PitDataHealth":
        """Health of exactly what a snapshot pinned (``pinned`` is a ``snapshot.PinnedData``)."""
        return cls(pinned.session, pinned.manifest.universe.security_ids, pinned.price_source,
                   as_of or pinned.knowledge_date, lookback_sessions=lookback_sessions, calendar=pinned.calendar,
                   high_water=pinned.high_water)

    def _pin(self, q, model):
        if self.high_water is not None:
            q = q.filter(model.id <= self.high_water.get(model.__tablename__, 0))
        return q

    # ------------------------------------------------------------ the protocol

    def newest_input_at(self) -> Dict[str, Optional[datetime]]:
        out: Dict[str, Optional[datetime]] = {INPUT_RAW_BARS: None, INPUT_ACTIONS: None}
        if not self.universe:
            return out
        newest_bar = self._pin(self.session.query(func.max(RawPriceBar.bar_date)), RawPriceBar).filter(
            RawPriceBar.security_id.in_(self.universe), RawPriceBar.source == self.price_source,
            RawPriceBar.bar_date <= self.as_of).scalar()
        if newest_bar is not None:
            close = self.calendar.close_time(newest_bar) or self.calendar.close_time(
                self.calendar.on_or_before(newest_bar))
            out[INPUT_RAW_BARS] = datetime.combine(newest_bar, close, tzinfo=_ET).astimezone(timezone.utc)
        newest_action = self._pin(self.session.query(func.max(CorporateAction.recorded_at)), CorporateAction).filter(
            CorporateAction.security_id.in_(self.universe), CorporateAction.known_at <= self.as_of).scalar()
        if newest_action is not None:
            out[INPUT_ACTIONS] = newest_action.replace(tzinfo=timezone.utc)
        return out

    def expected_universe(self) -> List[str]:
        return list(self.universe)

    def covered(self) -> List[str]:
        last = self.calendar.on_or_before(self.as_of)
        first = self.calendar.shift(last, -(self.lookback_sessions - 1))
        return [sid for sid in self.universe
                if self.quality.query(sid, self.price_source, first, last, as_of=self.as_of,
                                      kinds=(CoverageKind.RAW_BARS,)).covered]

    def open_quality_events(self) -> Optional[int]:
        return self._open_events(blocking=True)

    def quarantined_items(self) -> Optional[int]:
        from app.models.security_lifecycle import AliasTransition, AliasTransitionEvent

        have = set(sa_inspect(self.session.connection()).get_table_names())
        if not {AliasTransition.__tablename__, AliasTransitionEvent.__tablename__} <= have:
            return None
        if not self.universe:
            return 0
        as_of_end = datetime.combine(self.as_of, datetime.max.time())
        n = 0
        for (tid,) in self.session.query(AliasTransition.id).filter(
                AliasTransition.security_id.in_(self.universe)).all():
            last = (self.session.query(AliasTransitionEvent)
                    .filter(AliasTransitionEvent.transition_id == tid, AliasTransitionEvent.at <= as_of_end)
                    .order_by(AliasTransitionEvent.seq.desc()).first())
            if last is not None and last.to_state == "quarantined":
                n += 1
        return n

    # -------------------------------------------------------------- beyond it

    def _open_events(self, *, blocking: bool) -> int:
        return sum(1 for sid in self.universe
                   for e in self.quality.events(sid, as_of=self.as_of, open_only=True) if e.blocking is blocking)

    def open_informational_events(self) -> int:
        return self._open_events(blocking=False)


__all__ = ["INPUT_ACTIONS", "INPUT_RAW_BARS", "PitDataHealth"]
