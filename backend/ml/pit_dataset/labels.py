"""L4 labels: next eligible session close to horizon exit close, from the realized view.

Definition
----------
For signal date ``t`` (a session; the signal is formed at its close) and
horizon ``h``:

    entry  = the session after ``t`` on the pipeline's trading calendar
    exit   = the session ``h`` sessions after the entry
    label  = total return from the close of entry to the close of exit

The value comes from ``PointInTimeMarketData.realized`` (the historical
realized-return accounting view: verified effective corporate actions of the
holding period, delisting outcome included), by security ID.

The execution convention is not a constant of this module. It is read from the
research backtest's config (``ml.research_backtest.config``): the label is
defined for the config's base execution mode, and only ``next_close`` is
implemented (``next_open`` would need a realized return from an open price,
which the realized view does not state). The calendar is the one the backtest
is filled from (``research_bridge.exchange_calendar`` reads the same
``TradingCalendar``). Costs are not part of a label; the cost config version is
recorded with the dataset so the two can be matched.

Eligibility: when there is a label and when there is none
---------------------------------------------------------
A label exists only where the backtest engine would have had a fill at the
entry and a defined value at the exit. Each case below yields NO label and a
reason; none of them is replaced by a stale or assumed price.

    entry_beyond_knowledge_date   the entry session is after the snapshot's knowledge date
    entry_no_bar                  no raw bar on the entry session (engine: no fill, "no_bar")
    entry_not_tradable            entry bar with zero volume (engine: no fill, "not_tradable")
    exit_beyond_knowledge_date    the exit session is after the snapshot's knowledge date
    ended_before_entry            the security's history ended on or before the entry
    terminal_return_unavailable   it was delisted / acquired / went bankrupt inside the holding
                                  period and no evidence states what holders received.
                                  FLAGGED: never an assumed loss, never a truncated return
    open_quality_exclusion        an open blocking quality event overlaps the holding period
    unverified_action             an effective split / dividend / spin-off has no verification
    not_covered                   a session of the period has no coverage (unknown is not covered)
    exit_no_bar                   no raw bar on the exit session and no terminal status explains it
    exit_not_tradable             exit bar with zero volume (engine: the sale would not fill)
    unconfirmed_action_bound_exceeded   the summed return-error bound of the reported dividends
                                  the prices cannot confirm is above the ``pit_policy`` limit
    undefined_return              a spin-off without a value, or a non-positive close
    no_holding_period             the realized view found no holding period (not expected for a
                                  label: entry and exit are different sessions). FLAGGED

Delisting inside the holding period, outcome evidenced: the label is the return
to the last bar compounded with the terminal return chosen by the evidence
priority (verified delisting return, final trading price, shareholder recovery
value), exactly as the realized view states it. ``includes_terminal`` is set.
When the entry session IS the last bar, the label is the terminal return alone
(the engine fills at that close and the next session has no bar).

Labels resting on small reported dividends the prices cannot confirm
-------------------------------------------------------------------
They are labels. ``rests_on_unconfirmed_actions`` and ``unconfirmed_error_bound``
(the most the value can be off by because of them, from the realized view) are
carried with the label and become dataset columns. Above the policy's
per-period limit the realized view refuses with
``unconfirmed_action_bound_exceeded``, which is a no-label reason here.

The "tradable bar" rule is the engine's own (``ml.research_backtest.data.Bar.tradable``),
not a copy of it.

Legacy label
------------
``legacy_same_close_log_return`` is the old definition, ``log(close[t+h] /
close[t])``: it assumes a fill at the signal bar's own close, which the
approved methodology cannot execute. It is kept under that explicit name for
comparison only; ``compare_label_definitions`` reports how the two differ.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

from data.security_master.market_data import (PointInTimeMarketData, RealizedReturn, RealizedReturnRefused,
                                              require_realized)
from ml.research_backtest.config import BacktestConfig, ExecutionMode, load_config
from ml.research_backtest.data import Bar

LABELLED = "labelled"
LEGACY_LABEL_NAME = "legacy_same_close_log_return"

# realized-view refusal code -> label reason, most specific first
_REFUSAL_PRIORITY: Tuple[Tuple[str, str], ...] = (
    ("terminal_return_unavailable", "terminal_return_unavailable"),
    ("ended_before_period", "ended_before_entry"),
    ("beyond_knowledge_date", "exit_beyond_knowledge_date"),
    ("open_quality_exclusion", "open_quality_exclusion"),
    ("unverified_action", "unverified_action"),
    ("not_covered", "not_covered"),
    ("unconfirmed_action_bound_exceeded", "unconfirmed_action_bound_exceeded"),
    ("missing_bar", "exit_no_bar"),
    ("undefined_return", "undefined_return"),
    ("no_holding_period", "no_holding_period"),
)
# Reasons that remove a security's ENDING from the labels. Dropping them quietly would
# bias the labels toward survivors, so they are flagged and block training authorization.
FLAGGED_REASONS = frozenset({"terminal_return_unavailable", "no_holding_period"})


class LabelDefinitionError(RuntimeError):
    """The shared execution config does not describe a label this module can build."""


class _BadBar(ValueError):
    pass


def execution_convention(execution: Optional[BacktestConfig] = None) -> BacktestConfig:
    """The research backtest's config, checked: the label follows its base execution mode."""
    cfg = execution or load_config()
    if cfg.base_mode is not ExecutionMode.NEXT_CLOSE:
        raise LabelDefinitionError(
            f"the research backtest's base execution mode is {cfg.base_mode.value!r}; labels are implemented "
            "for 'next_close' only (the realized view states close-to-close returns)")
    return cfg


def execution_record(execution: BacktestConfig) -> Dict[str, Any]:
    """What a dataset manifest records about the execution and cost conventions it matches."""
    return {"config_version": execution.config_version, "config_hash": execution.config_hash(),
            "base_mode": execution.base_mode.value, "base_cost_bps_per_side": execution.base_cost_bps_per_side,
            "costs_provisional": execution.costs_provisional, "status": execution.status}


@dataclass(frozen=True)
class LabelOutcome:
    security_id: str
    signal_date: date
    horizon: int
    entry_session: date
    exit_session: date                 # the planned exit: ``horizon`` sessions after the entry
    status: str                        # LABELLED or a reason code
    detail: str = ""
    value: Optional[float] = None
    exit_bar_date: Optional[date] = None   # the last bar actually held (earlier than exit_session on a delisting)
    includes_terminal: bool = False
    terminal_basis: Optional[str] = None
    realized: Optional[RealizedReturn] = None

    @property
    def labelled(self) -> bool:
        return self.status == LABELLED

    @property
    def rests_on_unconfirmed_actions(self) -> bool:
        return bool(self.realized is not None and self.realized.rests_on_unconfirmed_actions)

    @property
    def unconfirmed_error_bound(self) -> Optional[float]:
        """The most ``value`` can be off by because of unconfirmable small actions (None without a label)."""
        return float(self.realized.unconfirmed_error_bound) if self.realized is not None else None

    @property
    def flagged(self) -> bool:
        return self.status in FLAGGED_REASONS


def label_sessions(md: PointInTimeMarketData, signal_date: date, horizon: int) -> Tuple[date, date]:
    """(entry session, exit session) of a signal date on the authoritative calendar."""
    if horizon < 1:
        raise ValueError("horizon must be >= 1 session")
    if not md.calendar.is_session(signal_date):
        raise ValueError(f"{signal_date} is not a trading session; signals are stamped at a session close")
    entry = md.calendar.next_session(signal_date)
    return entry, md.calendar.shift(entry, horizon)


def _bar(md: PointInTimeMarketData, security_id: str, on: date) -> Optional[Bar]:
    """The pinned raw bar of one session as the engine's ``Bar``, so its ``tradable`` rule applies."""
    raw = md.pinned.raw_bars(security_id, start=on, end=on)
    if not raw:
        return None
    if not (math.isfinite(raw[0].close) and raw[0].close > 0):
        raise _BadBar(f"raw close {raw[0].close!r} on {on} is not a positive number")
    return Bar(close=raw[0].close, open=raw[0].open if raw[0].open and raw[0].open > 0 else None,
               volume=raw[0].volume)


def next_close_label(md: PointInTimeMarketData, security_id: str, signal_date: date, horizon: int, *,
                     execution: Optional[BacktestConfig] = None) -> LabelOutcome:
    """The label of one (security, signal date), or the reason there is none."""
    execution_convention(execution)
    entry, exit_ = label_sessions(md, signal_date, horizon)
    known = md.knowledge_date

    def none(status: str, detail: str) -> LabelOutcome:
        return LabelOutcome(security_id, signal_date, horizon, entry, exit_, status, detail)

    if entry > known:
        return none("entry_beyond_knowledge_date", f"entry session {entry} is after the knowledge date {known}")
    try:
        entry_bar = _bar(md, security_id, entry)
    except _BadBar as e:
        return none("undefined_return", str(e))
    if entry_bar is None:
        return none("entry_no_bar", f"no raw bar on the entry session {entry}: the order would not fill")
    if not entry_bar.tradable:
        return none("entry_not_tradable", f"zero volume on the entry session {entry}: the order would not fill")
    if exit_ > known:
        return none("exit_beyond_knowledge_date", f"exit session {exit_} is after the knowledge date {known}")
    try:
        realized = require_realized(md.realized(security_id, entry, exit_))
    except RealizedReturnRefused as e:
        for code, reason in _REFUSAL_PRIORITY:
            if code in e.codes:
                return none(reason, "; ".join(t for c, t in e.reasons if c == code))
        return none(e.codes[0], "; ".join(t for _, t in e.reasons))
    if realized.start_bar_date != entry:
        return none("entry_no_bar", f"the realized period starts {realized.start_bar_date}, not at the entry {entry}")
    if not realized.includes_terminal:
        try:
            exit_bar = _bar(md, security_id, exit_)
        except _BadBar as e:
            return none("undefined_return", str(e))
        if exit_bar is None or realized.end_bar_date != exit_:
            return none("exit_no_bar", f"no raw bar on the exit session {exit_}")
        if not exit_bar.tradable:
            return none("exit_not_tradable", f"zero volume on the exit session {exit_}: the sale would not fill")
    if not math.isfinite(realized.value):
        return none("undefined_return", "the realized return is not finite")
    return LabelOutcome(security_id, signal_date, horizon, entry, exit_, LABELLED, "", float(realized.value),
                        realized.end_bar_date, realized.includes_terminal,
                        realized.terminal_basis.value if realized.includes_terminal else None, realized)


# ---------------------------------------------------------------------------
# Legacy same-close label: comparison only
# ---------------------------------------------------------------------------

def legacy_same_close_log_return(md: PointInTimeMarketData, security_id: str, signal_date: date,
                                 horizon: int) -> Tuple[Optional[float], str]:
    """LEGACY, comparison only: ``log(close[t+h] / close[t])`` on a total-return
    basis, i.e. a fill at the signal bar's own close. Returns (value, "") or
    (None, reason). Not a training target: the canonical trainer entry refuses it."""
    if not md.calendar.is_session(signal_date):
        raise ValueError(f"{signal_date} is not a trading session")
    end = md.calendar.shift(signal_date, horizon)
    try:
        r = md.realized(security_id, signal_date, end)
    except RealizedReturnRefused as e:
        return None, e.codes[0]
    if r.includes_terminal or r.start_bar_date != signal_date or r.end_bar_date != end or r.value <= -1.0:
        return None, "no_same_close_bar_pair"
    return math.log1p(r.value), ""


def compare_label_definitions(md: PointInTimeMarketData, keys: Sequence[Tuple[str, date]], horizon: int, *,
                              execution: Optional[BacktestConfig] = None) -> Dict[str, Any]:
    """Canonical label next to the legacy same-close label for each (security, signal date).

    Both are reported as simple returns so they can be subtracted; the legacy
    value is also given in its native log form. The difference has two parts:
    the legacy label earns the move from the signal close to the entry close
    (which no order placed after the signal can capture), and it misses the
    last session before the canonical exit."""
    rows: List[Dict[str, Any]] = []
    for sid, t in keys:
        canon = next_close_label(md, sid, t, horizon, execution=execution)
        legacy_log, why = legacy_same_close_log_return(md, sid, t, horizon)
        legacy_simple = math.expm1(legacy_log) if legacy_log is not None else None
        diff = canon.value - legacy_simple if canon.labelled and legacy_simple is not None else None
        rows.append({
            "security_id": sid, "signal_date": t.isoformat(), "canonical_status": canon.status,
            "canonical_entry": canon.entry_session.isoformat(), "canonical_exit": canon.exit_session.isoformat(),
            "canonical_return": canon.value, "legacy_entry": t.isoformat(),
            "legacy_exit": md.calendar.shift(t, horizon).isoformat(), "legacy_status": why or LABELLED,
            LEGACY_LABEL_NAME: legacy_log, "legacy_simple_return": legacy_simple,
            "canonical_minus_legacy": diff,
        })
    both = [r["canonical_minus_legacy"] for r in rows if r["canonical_minus_legacy"] is not None]
    return {
        "horizon_sessions": horizon,
        "canonical": "close of the next session after t -> close of the session h sessions after that entry",
        "legacy": f"{LEGACY_LABEL_NAME}: log(close[t+h] / close[t]) (fill at the signal bar's own close; "
                  "NOT executable, NOT point-in-time safe as a training target)",
        "n_keys": len(rows), "n_both_defined": len(both),
        "n_canonical_only": sum(1 for r in rows if r["canonical_return"] is not None
                                and r["legacy_simple_return"] is None),
        "n_legacy_only": sum(1 for r in rows if r["canonical_return"] is None
                             and r["legacy_simple_return"] is not None),
        "mean_abs_difference": (sum(abs(x) for x in both) / len(both)) if both else None,
        "max_abs_difference": max((abs(x) for x in both), default=None),
        "rows": rows,
    }


__all__ = ["FLAGGED_REASONS", "LABELLED", "LEGACY_LABEL_NAME", "LabelDefinitionError", "LabelOutcome",
           "compare_label_definitions", "execution_convention", "execution_record", "label_sessions",
           "legacy_same_close_log_return", "next_close_label"]
