"""Point-in-time sectors for the canonical dataset, bound to its pinned snapshot.

``PointInTimeSectors.for_market_data(md)`` reads ``pit_security_sic_history``
(``data.security_master.sector``) through the snapshot's session with the
snapshot's knowledge date as a hard cap: nothing known after the close of that
date is read, whatever date is asked about.

``assign(security_ids, t)`` gives each security's sector on signal date ``t`` as
known at the close of ``t`` (``timing.date_knowledge``): the latest moment a
decision dated ``t`` could have used it. A security without a knowable,
current, classifiable SIC is ``unknown`` with the reason; nothing is defaulted.

Returns None when the snapshot's database has no sector tables, so a caller can
record why the sector share is not evaluated instead of inventing one.
"""
from __future__ import annotations

from datetime import date
from typing import Any, Dict, Iterable, Optional

from ml.pit_dataset import timing


class PointInTimeSectors:
    def __init__(self, reader: Any, calendar: Any) -> None:
        self.reader = reader
        self.calendar = calendar

    @classmethod
    def for_market_data(cls, md: Any, *, max_age_days: Optional[int] = None) -> Optional["PointInTimeSectors"]:
        from data.security_master.sector import DEFAULT_MAX_AGE_DAYS, SectorReader

        session = md.pinned.session
        if not SectorReader.available(session):
            return None
        reader = SectorReader(session, knowledge_date=md.knowledge_date,
                              max_age_days=max_age_days or DEFAULT_MAX_AGE_DAYS)
        return cls(reader, md.calendar)

    def knowledge_time(self, t: date):
        return timing.date_knowledge(self.calendar, t)

    def assign(self, security_ids: Iterable[str], t: date) -> Dict[str, Any]:
        k = self.knowledge_time(t)
        return {sid: self.reader.sector_as_of(sid, t, k) for sid in sorted(set(security_ids))}

    def lineage(self) -> Dict[str, Any]:
        out = self.reader.lineage()
        out["knowledge_rule"] = "sector known at the close of each rebalance date (timing.date_knowledge)"
        return out


__all__ = ["PointInTimeSectors"]
