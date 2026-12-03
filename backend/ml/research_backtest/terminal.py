"""Terminal return of a position whose security stopped trading.

This module does NOT decide whether a company failed. It consumes the history
status classification (active, missing data, delisted, acquired, bankrupt,
unresolved) through ``HistoryStatusProvider`` and the outcome evidence through
``TerminalEvidenceProvider``; both are owned by the security-master pipeline.

Priority rule for the terminal return, each with its evidence source recorded:

1. verified delisting return
2. final trading price
3. shareholder recovery value
4. unavailable

When the outcome is unavailable the result is flagged ESTIMATED. Only a
CONFIRMED failure then gets the assumed-loss sensitivity (-30/-50/-75/-100 %
by default, never one level alone). Everything else (unresolved, missing
data, acquired or delisted without a confirmed failure) is never assumed to
be a failure: the position is held at its last mark and reported separately.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Dict, Mapping, Optional, Protocol, Sequence, Tuple


class HistoryStatus(str, Enum):
    ACTIVE = "active"
    MISSING_DATA = "missing_data"
    DELISTED = "delisted"
    ACQUIRED = "acquired"
    BANKRUPT = "bankrupt"
    UNRESOLVED = "unresolved"


# Statuses for which the security is known to have stopped trading for good.
TERMINAL_STATUSES = frozenset({HistoryStatus.DELISTED, HistoryStatus.ACQUIRED, HistoryStatus.BANKRUPT})


@dataclass(frozen=True)
class SecurityStatus:
    """What this module needs from the history status classification.

    ``failure_confirmed`` is the classifier's statement that a DELISTED
    security was a failure (not a voluntary delisting, a going-private deal or
    a move to another venue). BANKRUPT is a confirmed failure by definition.
    """

    security_id: str
    status: HistoryStatus
    effective_date: Optional[date] = None
    failure_confirmed: bool = False
    evidence_source: Optional[str] = None

    @property
    def is_confirmed_failure(self) -> bool:
        if self.status is HistoryStatus.BANKRUPT:
            return True
        return self.status is HistoryStatus.DELISTED and self.failure_confirmed


class HistoryStatusProvider(Protocol):
    def get_status(self, security_id: str) -> Optional[SecurityStatus]:
        """The classification of ``security_id`` (None: not classified)."""


class TerminalBasis(str, Enum):
    VERIFIED_DELISTING_RETURN = "verified_delisting_return"
    FINAL_TRADING_PRICE = "final_trading_price"
    SHAREHOLDER_RECOVERY_VALUE = "shareholder_recovery_value"
    UNAVAILABLE = "unavailable"


PRIORITY: Tuple[TerminalBasis, ...] = (
    TerminalBasis.VERIFIED_DELISTING_RETURN,
    TerminalBasis.FINAL_TRADING_PRICE,
    TerminalBasis.SHAREHOLDER_RECOVERY_VALUE,
)


@dataclass(frozen=True)
class TerminalEvidence:
    """One piece of evidence about what a holder finally received.

    * ``VERIFIED_DELISTING_RETURN``: ``value`` is a simple return relative to
      the last regular close (-0.6 = lost 60 %). Used only when ``verified``.
    * ``FINAL_TRADING_PRICE`` / ``SHAREHOLDER_RECOVERY_VALUE``: ``value`` is a
      per-share amount and ``reference_price`` is the last regular close in
      the SAME units, so the return ``value / reference_price - 1`` does not
      depend on how the backtest's own prices are adjusted.

    ``source`` is mandatory: evidence without a recorded source is not used.
    """

    kind: TerminalBasis
    value: float
    source: str
    reference_price: Optional[float] = None
    as_of: Optional[date] = None
    verified: bool = False


class TerminalEvidenceProvider(Protocol):
    def get_terminal_evidence(self, security_id: str) -> Sequence[TerminalEvidence]:
        """All known terminal evidence for ``security_id`` (may be empty)."""


class Treatment(str, Enum):
    EVIDENCE = "evidence"                                  # realised at an evidenced return
    FAILURE_SENSITIVITY = "failure_sensitivity"            # confirmed failure, outcome unavailable
    HELD_AT_LAST_MARK = "held_at_last_mark"                # not a confirmed failure, outcome unavailable


@dataclass(frozen=True)
class TerminalOutcome:
    security_id: str
    status: HistoryStatus
    basis: TerminalBasis
    treatment: Treatment
    terminal_return: Optional[float]      # None unless treatment is EVIDENCE
    estimated: bool                       # True whenever basis is UNAVAILABLE
    confirmed_failure: bool
    evidence_source: Optional[str] = None
    evidence_as_of: Optional[date] = None
    rejected: Tuple[Tuple[str, str, str], ...] = ()   # (kind, source, reason)


def _evidence_return(ev: TerminalEvidence) -> Tuple[Optional[float], str]:
    """(return, "") when usable, (None, reason) when not."""
    if not ev.source or not str(ev.source).strip():
        return None, "no evidence source recorded"
    if not isinstance(ev.value, (int, float)) or not math.isfinite(ev.value):
        return None, "value is not a finite number"
    if ev.kind is TerminalBasis.VERIFIED_DELISTING_RETURN:
        if not ev.verified:
            return None, "delisting return is not verified"
        if ev.value < -1.0:
            return None, "return below -100%"
        return float(ev.value), ""
    if ev.value < 0:
        return None, "negative per-share amount"
    ref = ev.reference_price
    if ref is None or not math.isfinite(ref) or ref <= 0:
        return None, "missing or non-positive reference_price"
    return float(ev.value) / float(ref) - 1.0, ""


def resolve_terminal_outcome(
    status: SecurityStatus, evidence: Sequence[TerminalEvidence] = ()
) -> TerminalOutcome:
    """Apply the priority rule to one security.

    Evidence is consulted only for a terminal status (delisted, acquired,
    bankrupt). For any other status the classification says the security is
    not known to have ended, so no terminal return is taken from evidence and
    no failure is assumed.
    """
    if status.status not in TERMINAL_STATUSES:
        return TerminalOutcome(
            security_id=status.security_id, status=status.status, basis=TerminalBasis.UNAVAILABLE,
            treatment=Treatment.HELD_AT_LAST_MARK, terminal_return=None, estimated=True,
            confirmed_failure=False,
        )

    rejected = []
    for kind in PRIORITY:
        candidates = [e for e in evidence if e.kind is kind]
        # Deterministic choice within one kind: verified first, then the latest.
        candidates.sort(key=lambda e: (e.verified, e.as_of or date.min, str(e.source)), reverse=True)
        for ev in candidates:
            r, reason = _evidence_return(ev)
            if r is None:
                rejected.append((kind.value, str(ev.source), reason))
                continue
            return TerminalOutcome(
                security_id=status.security_id, status=status.status, basis=kind,
                treatment=Treatment.EVIDENCE, terminal_return=r, estimated=False,
                confirmed_failure=status.is_confirmed_failure, evidence_source=str(ev.source),
                evidence_as_of=ev.as_of, rejected=tuple(rejected),
            )
    for ev in evidence:
        if ev.kind is TerminalBasis.UNAVAILABLE:
            rejected.append((ev.kind.value, str(ev.source), "not an evidence kind"))

    confirmed = status.is_confirmed_failure
    return TerminalOutcome(
        security_id=status.security_id, status=status.status, basis=TerminalBasis.UNAVAILABLE,
        treatment=Treatment.FAILURE_SENSITIVITY if confirmed else Treatment.HELD_AT_LAST_MARK,
        terminal_return=None, estimated=True, confirmed_failure=confirmed, rejected=tuple(rejected),
    )


class InMemoryStatusProvider:
    """Dict-backed fake of the history status classification."""

    def __init__(self, statuses: Mapping[str, SecurityStatus]):
        self._statuses: Dict[str, SecurityStatus] = dict(statuses)

    def get_status(self, security_id: str) -> Optional[SecurityStatus]:
        return self._statuses.get(security_id)


class InMemoryEvidenceProvider:
    """Dict-backed fake of the terminal evidence records."""

    def __init__(self, evidence: Mapping[str, Sequence[TerminalEvidence]]):
        self._evidence: Dict[str, Tuple[TerminalEvidence, ...]] = {k: tuple(v) for k, v in evidence.items()}

    def get_terminal_evidence(self, security_id: str) -> Sequence[TerminalEvidence]:
        return self._evidence.get(security_id, ())
