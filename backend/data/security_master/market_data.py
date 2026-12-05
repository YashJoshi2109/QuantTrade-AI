"""Point-in-time market data over a pinned snapshot: two views that must not be confused.

``PointInTimeMarketData`` reads only through ``PinnedData`` (one snapshot), by
security ID, and hands out two different things:

1. ``predictive(security_id, cutoff)`` -> ``PredictiveView``
   What was knowable at a signal cutoff: raw bars dated on or before the
   cutoff and the corporate actions with ``known_at <= cutoff``. **For
   features.** The view holds nothing later, its constructor rejects anything
   later, and its accessors refuse a date past the cutoff (``LookaheadError``).

2. ``realized(security_id, start, end)`` -> ``RealizedReturn``
   What actually happened over a holding period that is over: the total return
   from the close of ``start`` to the close of ``end`` using the *verified
   effective* actions of the period, whenever they became known. **For labels
   only.**

Why they differ
---------------
A feature is a forecast input: using an action nobody could know at the signal
date is look-ahead. A realized return is a fact about the past: the holder did
receive a dividend that was announced after the signal date, so leaving it out
because it was "not known yet" would make the label wrong, not safe. Take a
dividend announced after the signal date and paid inside the holding period: it
is invisible in the predictive view at the signal date and included in the
realized return. The two answers are both right, for different questions.

Because the realized view deliberately uses later knowledge, it is strict about
what it will state at all. It raises ``RealizedReturnRefused`` (with a reason
code per problem) instead of returning a number when

* ``beyond_knowledge_date``      the period ends after the snapshot's knowledge date
* ``no_holding_period``          ``start``/``end`` do not span two different sessions (a
                                 security whose last bar is the base session and whose
                                 ending inside the period is evidenced is not refused: its
                                 return is the terminal return alone)
* ``not_covered``                a session of the period has no raw-bar coverage, or its
                                 actions were never reconciled (unknown is not covered)
* ``open_quality_exclusion``     an open blocking quality event overlaps the period, which
                                 includes every unresolved action interval
* ``unverified_action``          a split, dividend or spin-off effective in the period has no
                                 verification attestation (neither verified nor reported-unconfirmable)
* ``unconfirmed_action_bound_exceeded``   the summed return-error bound of the
                                 reported-unconfirmable actions of the period is above
                                 ``PitPolicy.max_unconfirmed_error_bound_per_period``
* ``missing_bar``                the start or end session has no pinned bar
* ``undefined_return``           a spin-off without a recorded value, or a non-positive close
* ``ended_before_period`` / ``terminal_return_unavailable``   the security's history ended and
                                 the return cannot be stated (never assumed 0 or -100%)

Small actions the prices cannot confirm
--------------------------------------
A reported dividend too small for the prices to confirm and contradicted by
nothing (verification status ``reported_unconfirmable``, see
``action_reconcile``) does not make the view refuse. It is applied, and the
result says so: ``rests_on_unconfirmed_actions`` is True,
``unconfirmed_actions`` lists them and ``unconfirmed_error_bound`` is the sum
of their recorded bounds, the most the stated return can be off by because of
them. Above the policy's per-period limit the view refuses. The predictive
view treats such an action like any other, by its known-at date.

The period convention is the one of ``returns.py``: the return runs from the
close of the last session on or before ``start`` (the base) to the close of the
last session on or before ``end``, and an action applies when
``base < effective_date <= end``. Coverage and exclusions are therefore checked
over (base, end], plus the base bar itself.

The two results are unrelated ``final`` classes with no common base, so a
function typed for one cannot be handed the other without a type error, and
``require_predictive`` / ``require_realized`` enforce it at run time.

L3 stays derived
----------------
Adjusted OHLCV is computed on read from L1 raw bars and L2 actions
(``adjusted_ohlcv``). ``DerivedFrameCache`` is optional and never
authoritative: an entry is used only when its snapshot id, the hash of the
exact inputs and its own checksum all match; anything else (miss, other
snapshot, stale inputs, damaged payload) recomputes and overwrites it.

Known limit: the predictive view is point-in-time in market dates and in action
knowledge. For raw bars it reads the version pinned by the snapshot, not the
version that was stored at the cutoff: a vendor restatement recorded between
the cutoff and the snapshot is visible. Restatements are flagged as
``restated_bar`` quality events.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Dict, List, MutableMapping, Optional, Sequence, Tuple, final

import pandas as pd
from sqlalchemy.orm import Session

from data.security_master.action_reconcile import PRICE_AFFECTING
from data.security_master.corporate_actions import CorporateActionRecord
from data.security_master.pit_policy import DEFAULT_POLICY, PitPolicy
from data.security_master.quality import CoverageAnswer, CoverageKind, QualityEventType
from data.security_master.raw_prices import RawBar
from data.security_master.returns import compute_total_returns
from data.security_master.snapshot import PinnedData, SnapshotManifest
from data.security_master.status import TerminalReturnBasis
from data.security_master.trading_calendar import TradingCalendar

ADJUSTED_COLUMNS = ["date", "open", "high", "low", "close", "volume", "adj_open", "adj_high", "adj_low",
                    "adj_close", "total_return", "tri"]


class LookaheadError(RuntimeError):
    """Something dated or known after the cutoff was asked of, or offered to, a predictive view."""


class RealizedReturnRefused(RuntimeError):
    """The realized return of the period cannot be stated. ``reasons`` is a tuple of (code, text)."""

    def __init__(self, security_id: str, start: date, end: date, reasons: Sequence[Tuple[str, str]]) -> None:
        self.security_id, self.start, self.end = security_id, start, end
        self.reasons: Tuple[Tuple[str, str], ...] = tuple(reasons)
        super().__init__(f"realized return of {security_id} {start}..{end} refused: "
                         + "; ".join(f"[{c}] {t}" for c, t in self.reasons))

    @property
    def codes(self) -> Tuple[str, ...]:
        return tuple(c for c, _ in self.reasons)


def adjusted_frame(bars: Sequence[RawBar], actions: Sequence[CorporateActionRecord]) -> pd.DataFrame:
    """L3: raw OHLCV plus total-return-adjusted OHLC, derived from L1 bars and L2 actions.

    High and low carry the same per-day factor as open and close; volume stays raw."""
    bars = sorted(bars, key=lambda b: b.bar_date)
    tr = compute_total_returns(bars, actions)
    df = pd.DataFrame({
        "date": [b.bar_date for b in bars], "open": [b.open for b in bars], "high": [b.high for b in bars],
        "low": [b.low for b in bars], "close": [b.close for b in bars], "volume": [b.volume for b in bars],
    }, columns=ADJUSTED_COLUMNS[:6])
    if df.empty:
        for c in ADJUSTED_COLUMNS[6:]:
            df[c] = pd.Series(dtype=float)
        return df[ADJUSTED_COLUMNS]
    factor = tr["adj_close"].to_numpy() / df["close"].to_numpy()
    for c in ("open", "high", "low", "close"):
        df[f"adj_{c}"] = df[c].to_numpy() * factor
    df["total_return"] = tr["total_return"].to_numpy()
    df["tri"] = tr["tri"].to_numpy()
    return df[ADJUSTED_COLUMNS]


@final
@dataclass(frozen=True)
class PredictiveView:
    """What was knowable about one security at ``cutoff``. For features."""
    security_id: str
    cutoff: date
    snapshot_id: str
    price_source: str
    bars: Tuple[RawBar, ...]
    actions: Tuple[CorporateActionRecord, ...]

    def __post_init__(self) -> None:
        late_bars = [b.bar_date for b in self.bars if b.bar_date > self.cutoff]
        if late_bars:
            raise LookaheadError(f"bar dated {min(late_bars)} is after the cutoff {self.cutoff}")
        late = [a for a in self.actions if a.known_at > self.cutoff]
        if late:
            raise LookaheadError(f"action {late[0].action_key} became known {late[0].known_at}, "
                                 f"after the cutoff {self.cutoff}")

    def _check(self, d: Optional[date]) -> None:
        if d is not None and d > self.cutoff:
            raise LookaheadError(f"{d} is after the cutoff {self.cutoff}; the predictive view holds nothing later")

    def raw_bars(self, start: Optional[date] = None, end: Optional[date] = None) -> List[RawBar]:
        self._check(start)
        self._check(end)
        return [b for b in self.bars if (start is None or b.bar_date >= start) and (end is None or b.bar_date <= end)]

    def bar(self, on: date) -> Optional[RawBar]:
        self._check(on)
        return next((b for b in self.bars if b.bar_date == on), None)

    def adjusted(self) -> pd.DataFrame:
        """Adjusted OHLCV as it could be computed at the cutoff (derived, not stored)."""
        return adjusted_frame(self.bars, self.actions)

    def input_hash(self) -> str:
        h = hashlib.sha256(f"{self.security_id}|{self.price_source}|{self.cutoff.isoformat()}".encode())
        for b in self.bars:
            h.update(repr((b.bar_date, b.open, b.high, b.low, b.close, b.volume)).encode())
        for a in self.actions:
            h.update(repr((a.action_key, a.version, a.action_type.value, a.effective_date, a.known_at, a.ratio,
                           a.cash_amount, a.distribution_value)).encode())
        return h.hexdigest()


@final
@dataclass(frozen=True)
class RealizedReturn:
    """What happened over a finished holding period. For labels only."""
    security_id: str
    start: date
    end: date
    value: float
    start_bar_date: date
    end_bar_date: date
    actions_applied: Tuple[CorporateActionRecord, ...]
    includes_terminal: bool
    terminal_basis: TerminalReturnBasis
    snapshot_id: str
    price_source: str
    # Applied actions that were reported but are too small for the prices to confirm.
    unconfirmed_actions: Tuple[CorporateActionRecord, ...] = ()
    unconfirmed_error_bound: float = 0.0     # the most ``value`` can be off by because of them
    policy_version: str = DEFAULT_POLICY.version

    @property
    def rests_on_unconfirmed_actions(self) -> bool:
        return bool(self.unconfirmed_actions)


def require_predictive(obj: Any) -> PredictiveView:
    """Feature builders call this on their input: anything but a ``PredictiveView`` is a type error."""
    if type(obj) is not PredictiveView:
        raise TypeError(f"features take a PredictiveView, not {type(obj).__name__}: a realized return "
                        "contains information from after the signal date")
    return obj


def require_realized(obj: Any) -> RealizedReturn:
    if type(obj) is not RealizedReturn:
        raise TypeError(f"labels take a RealizedReturn, not {type(obj).__name__}")
    return obj


# ---------------------------------------------------------------------------
# Optional cache for derived frames
# ---------------------------------------------------------------------------

class DerivedFrameCache:
    """A cache of derived frames keyed by snapshot. Never authoritative.

    ``get`` returns a frame only when the entry's snapshot id, the hash of the
    inputs the caller is about to use, and the entry's checksum all match. The
    caller recomputes on None. The backend is any string-to-string mapping (a
    dict by default); what is in it is treated as untrusted."""

    def __init__(self, backend: Optional[MutableMapping[str, str]] = None) -> None:
        self.backend: MutableMapping[str, str] = backend if backend is not None else {}
        self.hits = self.misses = self.rejected = 0

    @staticmethod
    def _checksum(snapshot_id: str, input_hash: str, payload: str) -> str:
        return hashlib.sha256(f"{snapshot_id}|{input_hash}|{payload}".encode()).hexdigest()

    def get(self, key: str, snapshot_id: str, input_hash: str) -> Optional[pd.DataFrame]:
        raw = self.backend.get(key)
        if raw is None:
            self.misses += 1
            return None
        try:
            entry = json.loads(raw)
            payload = entry["payload"]
            if (entry["snapshot_id"] != snapshot_id or entry["input_hash"] != input_hash
                    or entry["checksum"] != self._checksum(snapshot_id, input_hash, payload)):
                raise ValueError("stale or damaged entry")
            body = json.loads(payload)
            if body["columns"] != ADJUSTED_COLUMNS:
                raise ValueError("unexpected columns")
            df = pd.DataFrame(body["rows"], columns=ADJUSTED_COLUMNS)
            df["date"] = [date.fromisoformat(d) for d in df["date"]]
            for c in ADJUSTED_COLUMNS[1:]:
                df[c] = df[c].astype(float)
        except (KeyError, TypeError, ValueError):
            self.rejected += 1
            return None
        self.hits += 1
        return df

    def put(self, key: str, snapshot_id: str, input_hash: str, frame: pd.DataFrame) -> None:
        rows = [[r[0].isoformat()] + [float(v) for v in r[1:]]
                for r in frame[ADJUSTED_COLUMNS].itertuples(index=False, name=None)]
        payload = json.dumps({"columns": ADJUSTED_COLUMNS, "rows": rows})
        self.backend[key] = json.dumps({"snapshot_id": snapshot_id, "input_hash": input_hash, "payload": payload,
                                        "checksum": self._checksum(snapshot_id, input_hash, payload)})


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------

_BAR_PROBLEMS = (QualityEventType.MISSING_SESSION, QualityEventType.FETCH_UNRESOLVED,
                 QualityEventType.QUARANTINED_RENAME, QualityEventType.FINGERPRINT_MISMATCH,
                 QualityEventType.OFF_CALENDAR_BAR)


class PointInTimeMarketData:
    def __init__(self, session: Session, manifest: SnapshotManifest, *,
                 calendar: Optional[TradingCalendar] = None, cache: Optional[DerivedFrameCache] = None,
                 verify: bool = True, policy: PitPolicy = DEFAULT_POLICY) -> None:
        self.calendar = calendar or TradingCalendar()
        self.policy = policy
        self.pinned = PinnedData(session, manifest, calendar=self.calendar, verify=verify)
        self.manifest = manifest
        self.snapshot_id = manifest.snapshot_id
        self.cache = cache

    @property
    def knowledge_date(self) -> date:
        return self.manifest.knowledge_date

    # -------------------------------------------------------------- predictive

    def predictive(self, security_id: str, cutoff: date) -> PredictiveView:
        if cutoff > self.knowledge_date:
            raise LookaheadError(f"cutoff {cutoff} is after the snapshot's knowledge date {self.knowledge_date}: "
                                 "the snapshot knows nothing that late")
        return PredictiveView(
            security_id=security_id, cutoff=cutoff, snapshot_id=self.snapshot_id,
            price_source=self.manifest.price_source,
            bars=tuple(self.pinned.raw_bars(security_id, end=cutoff)),
            actions=tuple(self.pinned.actions_known_as_of(security_id, cutoff)))

    def adjusted_ohlcv(self, view: PredictiveView) -> pd.DataFrame:
        """L3 for a predictive view, through the cache when one is configured."""
        view = require_predictive(view)
        if view.snapshot_id != self.snapshot_id:
            raise ValueError("the view belongs to another snapshot")
        if self.cache is None:
            return view.adjusted()
        key = f"{self.snapshot_id}|{view.security_id}|predictive|{view.cutoff.isoformat()}"
        inputs = view.input_hash()
        cached = self.cache.get(key, self.snapshot_id, inputs)
        if cached is not None:
            return cached
        frame = view.adjusted()
        self.cache.put(key, self.snapshot_id, inputs, frame)
        return frame

    def quality(self, security_id: str, start: date, end: date, *, as_of: Optional[date] = None,
                kinds: Sequence[CoverageKind] = (CoverageKind.RAW_BARS,)) -> CoverageAnswer:
        """Coverage and open events of [start, end] as they stood on ``as_of`` (default and
        upper bound: the knowledge date), from the pinned quality records."""
        as_of = as_of or self.knowledge_date
        if as_of > self.knowledge_date:
            raise LookaheadError(f"as_of {as_of} is after the snapshot's knowledge date {self.knowledge_date}")
        return self.pinned.quality.query(security_id, self.manifest.price_source, start, end, as_of=as_of,
                                         kinds=kinds)

    # ---------------------------------------------------------------- realized

    def realized(self, security_id: str, start: date, end: date) -> RealizedReturn:
        """Total return from the close of ``start`` to the close of ``end``, or ``RealizedReturnRefused``."""
        source, known = self.manifest.price_source, self.knowledge_date
        self.pinned._member(security_id)

        def refuse(*reasons: Tuple[str, str]) -> RealizedReturnRefused:
            return RealizedReturnRefused(security_id, start, end, reasons)

        if end > known:
            raise refuse(("beyond_knowledge_date",
                          f"the period ends {end}, after the snapshot's knowledge date {known}: what happened "
                          "after that is not in the snapshot"))
        if start >= end:
            raise refuse(("no_holding_period", f"start {start} is not before end {end}"))
        base, last = self.calendar.on_or_before(start), self.calendar.on_or_before(end)
        if base >= last:
            raise refuse(("no_holding_period", f"{start}..{end} does not span two trading sessions"))

        # A security whose history ended inside the period: the bars stop, and the
        # terminal return (when one is evidenced) completes the period.
        status = self.pinned.status_as_of(security_id, known)
        event_date = status.effective_date or status.evidence_date
        terminal = False
        if status.is_terminal and event_date is not None:
            if event_date <= base:
                raise refuse(("ended_before_period",
                              f"{status.status.value} on {event_date}, on or before the period's base {base}"))
            if event_date <= end:
                if not status.terminal.available:
                    raise refuse(("terminal_return_unavailable",
                                  f"{status.status.value} on {event_date}: {status.terminal.detail}"))
                terminal = True
                held = [b.bar_date for b in self.pinned.raw_bars(security_id, start=base, end=last)]
                if not held or held[0] != base:
                    raise refuse(("missing_bar", f"no pinned raw bar on the base session {base}"))
                last = held[-1]
        # A terminal-only period: the base session is the security's last bar and its
        # ending is evidenced, so the whole return is the terminal return (measured
        # from that same last raw close). Without a terminal status a second bar is needed.
        if base >= last and not terminal:
            raise refuse(("no_holding_period", f"no bar after the base session {base} before the security ended"))

        problems: List[Tuple[str, str]] = []
        after_base = base + timedelta(days=1)
        period_events, period_uncovered = [], []
        if after_base <= last:
            period = self.pinned.quality.query(
                security_id, source, after_base, last, as_of=known,
                kinds=(CoverageKind.RAW_BARS, CoverageKind.ACTION_RECONCILIATION))
            period_events, period_uncovered = list(period.blocking_events), list(period.uncovered_sessions)
        base_day = self.pinned.quality.query(security_id, source, base, base, as_of=known)
        for e in period_events + [e for e in base_day.blocking_events if e.event_type in _BAR_PROBLEMS]:
            problems.append(("open_quality_exclusion",
                             f"{e.event_type.value} {e.start}..{e.end} (event {e.id}): {e.reason}"))
        if period_uncovered or base_day.uncovered_sessions:
            missing = list(base_day.uncovered_sessions) + period_uncovered
            kinds = sorted({k for k, _ in missing})
            problems.append(("not_covered",
                             f"{len(missing)} session/kind pair(s) without coverage ({', '.join(kinds)}); first "
                             f"{min(d for _, d in missing)}. Unknown is not covered."))

        effective = [a for a in self.pinned.effective_actions_with_status(security_id, base, last)
                     if a.record.action_type in PRICE_AFFECTING]
        applied_verified = [a.record for a in effective if a.status == "verified"]
        unconfirmed = [a for a in effective if a.status == "reported_unconfirmable"]
        for a in effective:
            if a.status not in ("verified", "reported_unconfirmable"):
                problems.append(("unverified_action",
                                 f"{a.record.action_type.value} {a.record.action_key} effective "
                                 f"{a.record.effective_date} has no verification"))
        limit = self.policy.max_unconfirmed_error_bound_per_period
        if any(a.return_error_bound is None for a in unconfirmed):
            problems.append(("unconfirmed_action_bound_exceeded",
                             "an unconfirmable action of the period has no recorded error bound"))
            bound = math.inf
        else:
            bound = float(sum(a.return_error_bound for a in unconfirmed))
            if bound > limit:
                problems.append(("unconfirmed_action_bound_exceeded",
                                 f"{len(unconfirmed)} reported action(s) the prices cannot confirm carry a summed "
                                 f"return error bound of {bound:.2e}, above the limit {limit:.2e} "
                                 f"(policy {self.policy.version})"))
        bars = self.pinned.raw_bars(security_id, start=base, end=last)
        dates = {b.bar_date for b in bars}
        for d in (base, last):
            if d not in dates:
                problems.append(("missing_bar", f"no pinned raw bar on {d}"))
        if problems:
            raise refuse(*problems)

        applied = tuple(sorted(applied_verified + [a.record for a in unconfirmed],
                               key=lambda r: (r.effective_date, r.action_key)))
        frame = compute_total_returns(bars, applied)
        value = float(frame["tri"].iloc[-1] / frame["tri"].iloc[0] - 1.0)
        if not math.isfinite(value):
            raise refuse(("undefined_return", "a spin-off in the period has no recorded value, or a close is "
                                              "not positive"))
        basis = TerminalReturnBasis.NOT_APPLICABLE
        if terminal:
            value = (1.0 + value) * (1.0 + status.terminal.value) - 1.0
            basis = status.terminal.basis
        return RealizedReturn(security_id, start, end, value, base, last, applied, terminal, basis,
                              self.snapshot_id, source,
                              unconfirmed_actions=tuple(a.record for a in unconfirmed),
                              unconfirmed_error_bound=bound, policy_version=self.policy.version)


__all__ = ["ADJUSTED_COLUMNS", "DerivedFrameCache", "LookaheadError", "PointInTimeMarketData", "PredictiveView",
           "RealizedReturn", "RealizedReturnRefused", "adjusted_frame", "require_predictive", "require_realized"]
