"""Trading calendar, price bars and the point-in-time view signals are built from.

Nothing here fetches data. Prices come through the small ``BarSource``
protocol; the security-master / total-return pipeline supplies the real
implementation, tests use ``InMemoryBarSource``.

Price units: ``open`` and ``close`` of one security must be on one consistent
total-return-adjusted basis, so that a ratio of two prices is the total return
between them. The engine never mixes prices of different securities.
"""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass
from datetime import date
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple


class LookaheadError(RuntimeError):
    """A signal tried to read data dated after its own decision time."""


@dataclass(frozen=True)
class Bar:
    """One session's bar for one security.

    ``volume`` is optional. When it is given and is not positive the bar is a
    non-trading print (halt): it can mark a position but cannot fill an order.
    """

    close: float
    open: Optional[float] = None
    volume: Optional[float] = None

    def __post_init__(self) -> None:
        if not (math.isfinite(self.close) and self.close > 0):
            raise ValueError(f"close must be a finite positive number, got {self.close!r}")
        if self.open is not None and not (math.isfinite(self.open) and self.open > 0):
            raise ValueError(f"open must be a finite positive number or None, got {self.open!r}")

    @property
    def tradable(self) -> bool:
        return self.volume is None or self.volume > 0


class BarSource(Protocol):
    def bar(self, security_id: str, session: date) -> Optional[Bar]:
        """The bar of ``security_id`` on ``session``, or None when it has none."""

    def last_session(self, security_id: str) -> Optional[date]:
        """The final session on which ``security_id`` has a bar (None: never)."""


class InMemoryBarSource:
    """Dict-backed ``BarSource`` for tests and small offline runs."""

    def __init__(self, bars: Mapping[str, Mapping[date, Bar]]):
        self._bars: Dict[str, Dict[date, Bar]] = {s: dict(b) for s, b in bars.items()}

    def bar(self, security_id: str, session: date) -> Optional[Bar]:
        return self._bars.get(security_id, {}).get(session)

    def last_session(self, security_id: str) -> Optional[date]:
        b = self._bars.get(security_id)
        return max(b) if b else None

    def security_ids(self) -> List[str]:
        return sorted(self._bars)

    def all_sessions(self) -> List[date]:
        return sorted({d for b in self._bars.values() for d in b})


class TradingCalendar:
    """An explicit, ordered list of trading sessions.

    "Next session" always means the next entry of this list, never the next
    calendar day: weekends and exchange holidays are simply absent. Supply the
    exchange's sessions (for example the benchmark's bar dates);
    ``from_bar_source`` derives them from the union of all bars as a fallback.
    """

    def __init__(self, sessions: Iterable[date]):
        self._sessions: List[date] = sorted(set(sessions))
        if not self._sessions:
            raise ValueError("a trading calendar needs at least one session")

    @classmethod
    def from_bar_source(cls, bars: InMemoryBarSource) -> "TradingCalendar":
        return cls(bars.all_sessions())

    @property
    def sessions(self) -> Tuple[date, ...]:
        return tuple(self._sessions)

    def is_session(self, d: date) -> bool:
        i = bisect.bisect_left(self._sessions, d)
        return i < len(self._sessions) and self._sessions[i] == d

    def next_session(self, d: date) -> Optional[date]:
        """The first session strictly after ``d`` (None past the end)."""
        i = bisect.bisect_right(self._sessions, d)
        return self._sessions[i] if i < len(self._sessions) else None

    def sessions_through(self, d: date) -> Tuple[date, ...]:
        return tuple(self._sessions[: bisect.bisect_right(self._sessions, d)])


class PointInTimeView:
    """Read-only view of the bars as known at the close of session ``as_of``.

    Any read dated after ``as_of`` raises ``LookaheadError``. A signal built
    through this view therefore cannot depend on its own execution bar (the
    next session) or on anything later.
    """

    def __init__(self, bars: BarSource, calendar: TradingCalendar, as_of: date):
        self._bars = bars
        self._calendar = calendar
        self.as_of = as_of

    def sessions(self) -> Tuple[date, ...]:
        return self._calendar.sessions_through(self.as_of)

    def bar(self, security_id: str, session: date) -> Optional[Bar]:
        if session > self.as_of:
            raise LookaheadError(
                f"signal as of {self.as_of} asked for the {session} bar of {security_id}"
            )
        return self._bars.bar(security_id, session)

    def history(self, security_id: str) -> List[Tuple[date, Bar]]:
        out = []
        for s in self.sessions():
            b = self._bars.bar(security_id, s)
            if b is not None:
                out.append((s, b))
        return out


Strategy = Callable[[PointInTimeView], Optional[Mapping[str, float]]]


def generate_signals(
    strategy: Strategy,
    bars: BarSource,
    calendar: TradingCalendar,
    signal_sessions: Optional[Sequence[date]] = None,
) -> Dict[date, Dict[str, float]]:
    """Run ``strategy`` at the close of each signal session.

    The strategy sees only a ``PointInTimeView`` ending at that session and
    returns target weights (or None for "no order"). The result is keyed by
    the signal session, which is what the engine expects.
    """
    out: Dict[date, Dict[str, float]] = {}
    for t in (signal_sessions if signal_sessions is not None else calendar.sessions):
        if not calendar.is_session(t):
            raise ValueError(f"{t} is not a trading session; signals are stamped at a session close")
        weights = strategy(PointInTimeView(bars, calendar, t))
        if weights is not None:
            out[t] = dict(weights)
    return out
