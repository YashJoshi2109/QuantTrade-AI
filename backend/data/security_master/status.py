"""Explicit history-status classification, with evidence.

Every security has exactly one status as of a date:

    active            positive evidence it trades (a recent raw bar, a listing record)
    missing_data      bars are absent or stopped and the cause is NOT established
    delisted          confirmed: removed from listing, no successor security
    acquired_merged   confirmed: acquired or merged; holders received consideration
    bankrupt          confirmed: bankruptcy / liquidation
    unresolved        no evidence. The default. Nothing is inferred from silence.

Each status is backed by a recorded evidence row (source + date). The three
terminal classes are only ever set by explicit evidence, so they are always
distinguishable from ``unresolved`` and ``missing_data``.

Confirmed failure: ``bankrupt`` always is one. ``delisted`` is one only when
the evidence row sets ``failure_confirmed`` (a Form 25 alone does not: it is
also filed for mergers, going-private deals and moves to another venue).
``acquired_merged``, ``missing_data`` and ``unresolved`` never are.

Status as of D = walk the evidence dated on or before D, oldest first:

* ``unresolved`` evidence (a failed or empty fetch) never replaces a status
* ``missing_data`` never replaces a terminal status
* anything else replaces what came before (so a later ``active`` can correct a
  wrong terminal call, but a fetch error cannot)

Terminal (delisting) return
---------------------------
Reported with its basis, chosen in this priority order among the evidence rows
for the current terminal status:

1. ``verified_delisting_return``   a return stated by a verified source; used as is
2. ``final_trading_price``         last price holders could trade at;
                                   return = price / last raw close - 1
3. ``shareholder_recovery_value``  value received per share (merger consideration,
                                   liquidation recovery); return = value / last raw close - 1
4. ``unavailable``                 explicit: the return is not known. ``value`` is None.
                                   It is never assumed to be 0 or -100%.

Non-terminal statuses carry ``not_applicable``. Per-share values are on the
share basis of the last raw bar.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from typing import Dict, List, Optional, Tuple

import pandas as pd
from sqlalchemy.orm import Session

from app.models.security_master import Security, SecurityIdentifierMapping, SecurityStatusEvidence
from data.providers.outcome import FetchResult, FetchStatus
from data.security_master.identifiers import IdentifierType, ValidationStatus
from data.security_master.raw_prices import RawPriceStore
from data.research_db.guard import require_research_bind


class HistoryStatus(str, Enum):
    ACTIVE = "active"
    MISSING_DATA = "missing_data"
    DELISTED = "delisted"
    ACQUIRED_MERGED = "acquired_merged"
    BANKRUPT = "bankrupt"
    UNRESOLVED = "unresolved"


TERMINAL_STATUSES = frozenset({HistoryStatus.DELISTED, HistoryStatus.ACQUIRED_MERGED, HistoryStatus.BANKRUPT})


class TerminalReturnBasis(str, Enum):
    VERIFIED_DELISTING_RETURN = "verified_delisting_return"
    FINAL_TRADING_PRICE = "final_trading_price"
    SHAREHOLDER_RECOVERY_VALUE = "shareholder_recovery_value"
    UNAVAILABLE = "unavailable"
    NOT_APPLICABLE = "not_applicable"


TERMINAL_BASIS_PRIORITY: Tuple[TerminalReturnBasis, ...] = (
    TerminalReturnBasis.VERIFIED_DELISTING_RETURN,
    TerminalReturnBasis.FINAL_TRADING_PRICE,
    TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE,
    TerminalReturnBasis.UNAVAILABLE,
)
_PRICE_BASES = (TerminalReturnBasis.FINAL_TRADING_PRICE, TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE)


@dataclass(frozen=True)
class StatusEvidence:
    """Input: one piece of evidence about a security's status."""
    status: HistoryStatus
    evidence_source: str
    evidence_date: date
    effective_date: Optional[date] = None
    terminal_basis: Optional[TerminalReturnBasis] = None
    terminal_return: Optional[float] = None
    terminal_value_per_share: Optional[float] = None
    successor_security_id: Optional[str] = None
    note: Optional[str] = None
    failure_confirmed: bool = False     # delisted only; bankrupt is always a confirmed failure

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", HistoryStatus(self.status))
        if self.status is HistoryStatus.BANKRUPT:
            object.__setattr__(self, "failure_confirmed", True)
        elif self.failure_confirmed and self.status is not HistoryStatus.DELISTED:
            raise ValueError(f"failure_confirmed applies to delisted or bankrupt, not {self.status.value}")
        if not (self.evidence_source or "").strip():
            raise ValueError("evidence_source is required: a status without a source is not evidence")
        if not isinstance(self.evidence_date, date) or isinstance(self.evidence_date, datetime):
            raise ValueError("evidence_date must be a date")
        terminal = self.status in TERMINAL_STATUSES
        basis = self.terminal_basis
        if basis is None:
            basis = TerminalReturnBasis.UNAVAILABLE if terminal else TerminalReturnBasis.NOT_APPLICABLE
        basis = TerminalReturnBasis(basis)
        object.__setattr__(self, "terminal_basis", basis)
        if not terminal:
            if basis is not TerminalReturnBasis.NOT_APPLICABLE or self.terminal_return is not None \
                    or self.terminal_value_per_share is not None:
                raise ValueError(f"{self.status.value} is not terminal and cannot carry a terminal return")
            return
        if basis is TerminalReturnBasis.NOT_APPLICABLE:
            raise ValueError(f"{self.status.value} is terminal: use 'unavailable' when the return is not known")
        if basis is TerminalReturnBasis.VERIFIED_DELISTING_RETURN:
            if self.terminal_return is None or self.terminal_return < -1.0 or self.terminal_value_per_share is not None:
                raise ValueError("verified_delisting_return requires terminal_return >= -1 and no per-share value")
            if self.effective_date is None:
                raise ValueError("verified_delisting_return requires effective_date")
        elif basis in _PRICE_BASES:
            v = self.terminal_value_per_share
            if v is None or v < 0 or self.terminal_return is not None:
                raise ValueError(f"{basis.value} requires terminal_value_per_share >= 0 and no stated return")
            if basis is TerminalReturnBasis.FINAL_TRADING_PRICE and v <= 0:
                raise ValueError("final_trading_price must be > 0")
        else:  # UNAVAILABLE
            if self.terminal_return is not None or self.terminal_value_per_share is not None:
                raise ValueError("unavailable must not carry a return or a per-share value")


@dataclass(frozen=True)
class TerminalReturn:
    """Output: the terminal return and what it rests on."""
    basis: TerminalReturnBasis
    value: Optional[float] = None               # the return; None unless available
    value_per_share: Optional[float] = None
    reference_close: Optional[float] = None     # last raw close the per-share value was compared with
    reference_date: Optional[date] = None
    evidence_source: Optional[str] = None
    evidence_date: Optional[date] = None
    detail: str = ""

    @property
    def available(self) -> bool:
        return self.value is not None


@dataclass(frozen=True)
class SecurityHistoryStatus:
    """Output: what a consumer (backtest, governance) reads per security."""
    security_id: str
    status: HistoryStatus
    evidence_source: Optional[str]              # None only for the default 'unresolved'
    evidence_date: Optional[date]
    effective_date: Optional[date]
    terminal: TerminalReturn
    successor_security_id: Optional[str] = None
    note: Optional[str] = None
    failure_confirmed: bool = False

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def confirmed_failure(self) -> bool:
        """Bankrupt, or delisted with evidence that it was a failure. Never
        true for unresolved, missing data, acquired/merged or a bare delisting."""
        return self.status is HistoryStatus.BANKRUPT or (
            self.status is HistoryStatus.DELISTED and self.failure_confirmed)

    @property
    def unresolved(self) -> bool:
        return self.status is HistoryStatus.UNRESOLVED


@dataclass(frozen=True)
class UniverseSnapshot:
    membership_date: date
    status_as_of: date
    members: Tuple[SecurityHistoryStatus, ...]
    status_counts: Dict[str, int]               # every HistoryStatus value is present, zero included

    @property
    def n_total(self) -> int:
        return len(self.members)

    @property
    def n_terminal(self) -> int:
        return sum(self.status_counts[s.value] for s in TERMINAL_STATUSES)

    @property
    def n_confirmed_failures(self) -> int:
        return sum(1 for m in self.members if m.confirmed_failure)

    @property
    def n_unresolved(self) -> int:
        return self.status_counts[HistoryStatus.UNRESOLVED.value]

    @property
    def includes_delisted(self) -> bool:
        """Survivorship gate: at least one member with a confirmed terminal status."""
        return self.n_terminal > 0


_NOT_APPLICABLE = TerminalReturn(TerminalReturnBasis.NOT_APPLICABLE)


class StatusStore:
    def __init__(self, session: Session) -> None:
        require_research_bind(session)       # never the production database
        self.session = session

    def record(self, security_id: str, evidence: StatusEvidence) -> None:
        if self.session.get(Security, security_id) is None:
            raise KeyError(f"unknown security_id {security_id!r}")
        self.session.add(SecurityStatusEvidence(
            security_id=security_id, status=evidence.status.value,
            evidence_source=evidence.evidence_source, evidence_date=evidence.evidence_date,
            effective_date=evidence.effective_date, terminal_basis=evidence.terminal_basis.value,
            terminal_return=evidence.terminal_return,
            terminal_value_per_share=evidence.terminal_value_per_share,
            successor_security_id=evidence.successor_security_id, note=evidence.note,
            failure_confirmed=evidence.failure_confirmed,
        ))
        self.session.flush()

    def _rows(self, security_id: str, as_of: date) -> List[SecurityStatusEvidence]:
        return (
            self.session.query(SecurityStatusEvidence)
            .filter(SecurityStatusEvidence.security_id == security_id,
                    SecurityStatusEvidence.evidence_date <= as_of)
            .order_by(SecurityStatusEvidence.evidence_date, SecurityStatusEvidence.id)
            .all()
        )

    def _reference_bar(self, security_id: str, price_source: str, as_of: date):
        """The last raw bar on or before ``as_of`` (a snapshot-pinned store overrides this read)."""
        bars = RawPriceStore(self.session).get_bars(security_id, price_source, end=as_of)
        return bars[-1] if bars else None

    def history(self, security_id: str, as_of: date) -> List[StatusEvidence]:
        return [StatusEvidence(
            status=HistoryStatus(r.status), evidence_source=r.evidence_source, evidence_date=r.evidence_date,
            effective_date=r.effective_date, terminal_basis=TerminalReturnBasis(r.terminal_basis),
            terminal_return=r.terminal_return, terminal_value_per_share=r.terminal_value_per_share,
            successor_security_id=r.successor_security_id, note=r.note,
            failure_confirmed=bool(r.failure_confirmed),
        ) for r in self._rows(security_id, as_of)]

    def _terminal_return(self, security_id: str, rows: List[SecurityStatusEvidence], as_of: date,
                         price_source: Optional[str]) -> TerminalReturn:
        ref_close = ref_date = None
        if price_source:
            ref = self._reference_bar(security_id, price_source, as_of)
            if ref is not None:
                ref_close, ref_date = ref.close, ref.bar_date
        misses: List[str] = []
        for basis in TERMINAL_BASIS_PRIORITY[:-1]:
            cands = [r for r in rows if r.terminal_basis == basis.value]
            if not cands:
                continue
            r = cands[-1]  # latest evidence for this basis
            if basis is TerminalReturnBasis.VERIFIED_DELISTING_RETURN:
                return TerminalReturn(basis, r.terminal_return, None, None, None,
                                      r.evidence_source, r.evidence_date, "return stated by the source")
            if ref_close is None or ref_close <= 0:
                misses.append(f"{basis.value}={r.terminal_value_per_share} recorded by {r.evidence_source} "
                              "but there is no raw close to compare it with")
                continue
            return TerminalReturn(basis, r.terminal_value_per_share / ref_close - 1.0,
                                  r.terminal_value_per_share, ref_close, ref_date,
                                  r.evidence_source, r.evidence_date,
                                  f"{r.terminal_value_per_share} / last raw close {ref_close} on {ref_date} - 1")
        last = rows[-1]
        return TerminalReturn(TerminalReturnBasis.UNAVAILABLE, None, None, None, None,
                              last.evidence_source, last.evidence_date,
                              "; ".join(misses) or "no evidence states a terminal return or value")

    def status_as_of(self, security_id: str, as_of: date,
                     price_source: Optional[str] = None) -> SecurityHistoryStatus:
        """Status on ``as_of`` using only evidence dated on or before it.

        ``price_source`` names the raw-price vendor series used to turn a
        final trading price or recovery value into a return."""
        if self.session.get(Security, security_id) is None:
            raise KeyError(f"unknown security_id {security_id!r}")
        current: Optional[SecurityStatusEvidence] = None
        for r in self._rows(security_id, as_of):
            st = HistoryStatus(r.status)
            if current is not None:
                if st is HistoryStatus.UNRESOLVED:
                    continue
                if st is HistoryStatus.MISSING_DATA and HistoryStatus(current.status) in TERMINAL_STATUSES:
                    continue
            current = r
        if current is None:
            return SecurityHistoryStatus(security_id, HistoryStatus.UNRESOLVED, None, None, None, _NOT_APPLICABLE,
                                         note="no evidence recorded")
        status = HistoryStatus(current.status)
        terminal = _NOT_APPLICABLE
        failure = False
        if status in TERMINAL_STATUSES:
            same = [r for r in self._rows(security_id, as_of) if r.status == current.status]
            terminal = self._terminal_return(security_id, same, as_of, price_source)
            # Any evidence row for this status may be the one that establishes the failure.
            failure = any(bool(r.failure_confirmed) for r in same)
        return SecurityHistoryStatus(
            security_id=security_id, status=status, evidence_source=current.evidence_source,
            evidence_date=current.evidence_date, effective_date=current.effective_date, terminal=terminal,
            successor_security_id=current.successor_security_id, note=current.note,
            failure_confirmed=failure,
        )

    def terminal_evidence(self, security_id: str, as_of: date) -> List[StatusEvidence]:
        """Evidence rows for the status current on ``as_of`` that state a
        terminal return or value (basis other than unavailable), oldest first."""
        st = self.status_as_of(security_id, as_of)
        if not st.is_terminal:
            return []
        return [e for e in self.history(security_id, as_of)
                if e.status is st.status and e.terminal_basis is not TerminalReturnBasis.UNAVAILABLE]


def universe_as_of(session: Session, membership_date: date, *, status_as_of: Optional[date] = None,
                   price_source: Optional[str] = None) -> UniverseSnapshot:
    """Universe on ``membership_date`` with status counts.

    Members are the securities that had a validated ticker mapping valid on
    ``membership_date`` (they were listed under some ticker that day), using
    the latest version of each mapping. Their status is evaluated on
    ``status_as_of`` (default: ``membership_date``). Pass a later date, such as
    the end of an evaluation window, to see how many of the securities that
    were in the universe then have since been delisted, acquired or gone
    bankrupt: a universe built without survivorship bias has ``n_terminal > 0``
    over any long window."""
    status_date = status_as_of or membership_date
    rows = session.query(SecurityIdentifierMapping).filter_by(id_type=IdentifierType.TICKER.value).all()
    best: Dict[Tuple[str, str], SecurityIdentifierMapping] = {}
    for r in rows:
        k = (r.security_id, r.mapping_key)
        if k not in best or r.version > best[k].version:
            best[k] = r
    member_ids = sorted({
        r.security_id for r in best.values()
        if r.validation_status == ValidationStatus.VALIDATED.value
        and (r.valid_from is None or r.valid_from <= membership_date)
        and (r.valid_to is None or membership_date <= r.valid_to)
    })
    store = StatusStore(session)
    members = tuple(store.status_as_of(sid, status_date, price_source) for sid in member_ids)
    counts = {s.value: 0 for s in HistoryStatus}
    for m in members:
        counts[m.status.value] += 1
    return UniverseSnapshot(membership_date, status_date, members, counts)


def evidence_from_fetch(result: FetchResult, observed_on: date, active_max_stale_days: int = 7) -> StatusEvidence:
    """What one fetch outcome is evidence of. It is never evidence of a terminal status.

    * data with a bar within ``active_max_stale_days`` of ``observed_on`` -> active
    * data whose last bar is older -> missing_data (bars stopped; cause not established)
    * not_found -> missing_data (this vendor does not know the symbol; says nothing more)
    * empty_200 / rate_limited / error -> unresolved (retry; no information)
    """
    src = f"ohlcv:{result.provider}:{result.status.value}"
    if result.status is FetchStatus.DATA:
        last_bar = pd.Timestamp(result.bars["date"].max()).date()
        if last_bar >= observed_on - timedelta(days=active_max_stale_days):
            return StatusEvidence(HistoryStatus.ACTIVE, src, min(last_bar, observed_on),
                                  note=f"last bar {last_bar}")
        return StatusEvidence(HistoryStatus.MISSING_DATA, src, observed_on,
                              note=f"bars end {last_bar}; cause not established")
    if result.status is FetchStatus.NOT_FOUND:
        return StatusEvidence(HistoryStatus.MISSING_DATA, src, observed_on,
                              note=f"vendor does not know symbol {result.symbol}; not proof of absence")
    return StatusEvidence(HistoryStatus.UNRESOLVED, src, observed_on,
                          note=f"{result.status.value}: {result.detail}"[:500])
