"""Corporate actions, stored apart from prices and versioned.

Each action has three dates that must not be confused:

* ``effective_date``  the ex-date / effective date (when it changes the price)
* ``known_at``        the date the action, or this revision of it, became public
* ``recorded_at``     when this system stored the row (bookkeeping only)

A revision (amount changed, date moved, action withdrawn) is a new version of
the same ``action_key``. ``known_as_of(d)`` returns, per action, the latest
version with ``known_at <= d``, minus withdrawn ones: exactly what could be
known on ``d``. Adjusted prices and total returns are derived from that on
read, so they are reproducible for any past knowledge date.

Units (all per share, on the share basis trading on the effective date):

* split            ``ratio`` = new shares per old share (2.0 for 2-for-1, 0.1 for 1-for-10)
* stock dividend   ``ratio`` = additional shares per share held (0.05 for 5%)
* cash dividend    ``cash_amount``
* spin-off         ``distribution_value`` = value of what is received per parent share
* symbol change    ``old_symbol`` / ``new_symbol`` (no effect on returns: same security ID)
* merger           terms in ``cash_amount`` / ``ratio`` / ``counterparty_security_id``;
                   the terminal return itself is recorded as history-status evidence
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from enum import Enum
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.security_master import CorporateAction, Security
from data.research_db.guard import require_research_bind


class ActionType(str, Enum):
    SPLIT = "split"
    CASH_DIVIDEND = "cash_dividend"
    STOCK_DIVIDEND = "stock_dividend"
    SPIN_OFF = "spin_off"
    SYMBOL_CHANGE = "symbol_change"
    MERGER = "merger"


@dataclass(frozen=True)
class CorporateActionRecord:
    action_key: str
    action_type: ActionType
    effective_date: date
    known_at: date
    source: str
    ratio: Optional[float] = None
    cash_amount: Optional[float] = None
    distribution_value: Optional[float] = None
    currency: Optional[str] = None
    old_symbol: Optional[str] = None
    new_symbol: Optional[str] = None
    counterparty_security_id: Optional[str] = None
    note: Optional[str] = None
    cancelled: bool = False
    version: int = 0                     # set by the store on read

    def __post_init__(self) -> None:
        object.__setattr__(self, "action_type", ActionType(self.action_type))
        if not (self.action_key or "").strip():
            raise ValueError("action_key is required")
        if not (self.source or "").strip():
            raise ValueError("source is required")
        t = self.action_type
        if t is ActionType.SPLIT and not (self.ratio is not None and self.ratio > 0):
            raise ValueError("split requires ratio > 0 (new shares per old share)")
        if t is ActionType.STOCK_DIVIDEND and not (self.ratio is not None and self.ratio > 0):
            raise ValueError("stock dividend requires ratio > 0 (additional shares per share)")
        if t is ActionType.CASH_DIVIDEND and not (self.cash_amount is not None and self.cash_amount >= 0):
            raise ValueError("cash dividend requires cash_amount >= 0")
        if t is ActionType.SPIN_OFF and self.distribution_value is not None and self.distribution_value < 0:
            raise ValueError("spin-off distribution_value cannot be negative")
        if t is ActionType.SYMBOL_CHANGE and not (self.new_symbol or "").strip():
            raise ValueError("symbol change requires new_symbol")

    def _content(self) -> tuple:
        return (self.action_type, self.effective_date, self.cancelled, self.ratio, self.cash_amount,
                self.distribution_value, self.currency, self.old_symbol, self.new_symbol,
                self.counterparty_security_id)


def _to_record(r: CorporateAction) -> CorporateActionRecord:
    return CorporateActionRecord(
        action_key=r.action_key, action_type=ActionType(r.action_type), effective_date=r.effective_date,
        known_at=r.known_at, source=r.source, ratio=r.ratio, cash_amount=r.cash_amount,
        distribution_value=r.distribution_value, currency=r.currency, old_symbol=r.old_symbol,
        new_symbol=r.new_symbol, counterparty_security_id=r.counterparty_security_id, note=r.note,
        cancelled=bool(r.cancelled), version=r.version,
    )


class CorporateActionStore:
    def __init__(self, session: Session) -> None:
        require_research_bind(session)       # never the production database
        self.session = session

    def record(self, security_id: str, action: CorporateActionRecord) -> int:
        """Store an action or a revision of it. Returns the version now current.

        Identical content to the current version is a no-op."""
        if self.session.get(Security, security_id) is None:
            raise KeyError(f"unknown security_id {security_id!r}")
        latest = (
            self.session.query(CorporateAction)
            .filter_by(security_id=security_id, action_key=action.action_key)
            .order_by(CorporateAction.version.desc())
            .first()
        )
        if latest is not None:
            if _to_record(latest)._content() == action._content():
                return latest.version
            if action.known_at < latest.known_at:
                raise ValueError(
                    f"action {action.action_key}: revision known_at {action.known_at} is before "
                    f"version {latest.version} known_at {latest.known_at}"
                )
        version = (latest.version + 1) if latest is not None else 1
        self.session.add(CorporateAction(
            security_id=security_id, action_key=action.action_key, version=version,
            action_type=action.action_type.value, effective_date=action.effective_date,
            known_at=action.known_at, cancelled=action.cancelled, ratio=action.ratio,
            cash_amount=action.cash_amount, distribution_value=action.distribution_value,
            currency=action.currency, old_symbol=action.old_symbol, new_symbol=action.new_symbol,
            counterparty_security_id=action.counterparty_security_id, source=action.source, note=action.note,
        ))
        self.session.flush()
        return version

    def cancel(self, security_id: str, action_key: str, known_at: date, source: str) -> int:
        """Record that an action was withdrawn, as a new version."""
        versions = self.versions(security_id, action_key)
        if not versions:
            raise KeyError(f"no action {action_key!r} for {security_id}")
        return self.record(security_id, replace(versions[-1], cancelled=True, known_at=known_at,
                                                source=source, version=0))

    def versions(self, security_id: str, action_key: str) -> List[CorporateActionRecord]:
        rows = (
            self.session.query(CorporateAction)
            .filter_by(security_id=security_id, action_key=action_key)
            .order_by(CorporateAction.version)
            .all()
        )
        return [_to_record(r) for r in rows]

    def known_as_of(self, security_id: str, as_of: date) -> List[CorporateActionRecord]:
        """Actions as they were known on ``as_of``: per action the latest
        version with ``known_at <= as_of``; withdrawn actions are dropped."""
        rows = (
            self.session.query(CorporateAction)
            .filter(CorporateAction.security_id == security_id, CorporateAction.known_at <= as_of)
            .all()
        )
        best: Dict[str, CorporateAction] = {}
        for r in rows:
            if r.action_key not in best or r.version > best[r.action_key].version:
                best[r.action_key] = r
        out = [_to_record(r) for r in best.values() if not r.cancelled]
        return sorted(out, key=lambda a: (a.effective_date, a.action_key))
