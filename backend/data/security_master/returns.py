"""Point-in-time total returns, derived on read from raw prices + corporate actions.

Inputs for a computation "as of D":

* raw bars with ``bar_date <= D`` (optionally pinned to the versions recorded
  on or before ``recorded_as_of``)
* corporate actions with ``known_at <= D`` (latest version known by D,
  withdrawn ones dropped)
* history-status evidence with ``evidence_date <= D``

Nothing dated or announced after D is read, so there is no look-ahead: a
dividend announced after D does not change a return computed as of D, even if
its ex-date is on or before D.

Convention
----------
For consecutive bars t-1 and t, every action with
``date(t-1) < effective_date <= date(t)`` applies to bar t (an ex-date on a
non-trading day rolls forward to the next bar):

    f    = product(split ratios) * product(1 + stock dividend ratios)
    cash = sum(cash dividends)           per share, on the ex-date share basis
    dist = sum(spin-off distribution values)

    total_return(t) = f * (close(t) + cash + dist) / close(t-1) - 1

That is: cash dividends and spin-off proceeds are reinvested in the security at
the ex-date close, with no tax and no cost. ``tri`` compounds the returns from
1.0 at the first bar. ``adj_close(t) = close(last) * tri(t) / tri(last)`` is
the back-adjusted total-return price as known on D, and
``adj_open(t) = open(t) * adj_close(t) / close(t)`` puts the open on the same
basis. ``open`` and ``close`` are the raw values.

A spin-off with no recorded ``distribution_value`` makes that day's return, and
the index from there on, NaN. It is not treated as zero. Symbol changes do not
affect returns (same security ID). Actions effective on or before the first bar
or after the last bar are not applied.

Delisting return
----------------
The series ends at the last raw bar. If the security has a terminal status
(delisted, acquired/merged, bankrupt) effective within the requested period,
the terminal return from ``status.py`` is compounded after the last bar when it
is available. When its basis is ``unavailable`` the period return is reported
as incomplete with ``value=None``. It is never silently truncated at the last
bar, and never assumed to be 0 or -100%.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import List, Optional, Sequence

import pandas as pd
from sqlalchemy.orm import Session

from data.security_master.corporate_actions import ActionType, CorporateActionRecord, CorporateActionStore
from data.security_master.raw_prices import RawBar, RawPriceStore
from data.security_master.status import StatusStore, TerminalReturnBasis

FRAME_COLUMNS = ["date", "open", "close", "split_factor", "cash", "distribution", "total_return", "tri",
                 "adj_open", "adj_close"]


def compute_total_returns(bars: Sequence[RawBar], actions: Sequence[CorporateActionRecord]) -> pd.DataFrame:
    """Pure function: raw bars + the actions known to the caller -> daily total returns."""
    bars = sorted(bars, key=lambda b: b.bar_date)
    rows: List[dict] = []
    tri = 1.0
    for i, bar in enumerate(bars):
        f, cash, dist, unknown = 1.0, 0.0, 0.0, False
        if i > 0:
            prev = bars[i - 1]
            for a in actions:
                if not (prev.bar_date < a.effective_date <= bar.bar_date):
                    continue
                if a.action_type is ActionType.SPLIT:
                    f *= a.ratio
                elif a.action_type is ActionType.STOCK_DIVIDEND:
                    f *= 1.0 + a.ratio
                elif a.action_type is ActionType.CASH_DIVIDEND:
                    cash += a.cash_amount
                elif a.action_type is ActionType.SPIN_OFF:
                    if a.distribution_value is None:
                        unknown = True
                    else:
                        dist += a.distribution_value
            if unknown or prev.close <= 0:
                ret = math.nan
            else:
                ret = f * (bar.close + cash + dist) / prev.close - 1.0
            tri = tri * (1.0 + ret)  # NaN propagates
        else:
            ret = math.nan
        rows.append({"date": bar.bar_date, "open": bar.open, "close": bar.close, "split_factor": f, "cash": cash,
                     "distribution": dist, "total_return": ret, "tri": tri})
    df = pd.DataFrame(rows, columns=FRAME_COLUMNS[:-2])
    if df.empty:
        df["adj_open"] = pd.Series(dtype=float)
        df["adj_close"] = pd.Series(dtype=float)
        return df
    last = df.iloc[-1]
    df["adj_close"] = last["close"] * df["tri"] / last["tri"]
    # Same factor as the close of the same day, so open and close share one basis.
    df["adj_open"] = df["open"] * df["adj_close"] / df["close"]
    return df[FRAME_COLUMNS]


def total_return_frame(session: Session, security_id: str, source: str, as_of: date, *,
                       recorded_as_of: Optional[datetime] = None) -> pd.DataFrame:
    """Daily total returns for one vendor series as they could be computed on ``as_of``."""
    bars = RawPriceStore(session).get_bars(security_id, source, end=as_of, recorded_as_of=recorded_as_of)
    actions = CorporateActionStore(session).known_as_of(security_id, as_of)
    return compute_total_returns(bars, actions)


@dataclass(frozen=True)
class PeriodReturn:
    value: Optional[float]                  # None when the return cannot be stated
    complete: bool
    reason: str
    start_bar_date: Optional[date]
    end_bar_date: Optional[date]
    includes_terminal: bool = False
    terminal_basis: TerminalReturnBasis = TerminalReturnBasis.NOT_APPLICABLE


def period_total_return(session: Session, security_id: str, source: str, start: date, end: date, *,
                        as_of: Optional[date] = None,
                        recorded_as_of: Optional[datetime] = None) -> PeriodReturn:
    """Total return from the last bar on or before ``start`` to the last bar on
    or before ``end``, as known on ``as_of`` (default ``end``), including the
    terminal return when the security ended inside the period."""
    as_of = as_of or end
    if end > as_of:
        raise ValueError(f"end {end} is after as_of {as_of}: that would be look-ahead")
    if start > end:
        raise ValueError("start is after end")
    df = total_return_frame(session, security_id, source, as_of, recorded_as_of=recorded_as_of)
    base = df[df["date"] <= start]
    upto = df[df["date"] <= end]
    if base.empty:
        return PeriodReturn(None, False, f"no raw bar on or before {start}", None,
                            upto["date"].iloc[-1] if not upto.empty else None)
    b, e = base.iloc[-1], upto.iloc[-1]
    value = e["tri"] / b["tri"] - 1.0
    if math.isnan(value):
        return PeriodReturn(None, False, "a spin-off in the period has no recorded distribution value",
                            b["date"], e["date"])

    st = StatusStore(session).status_as_of(security_id, as_of, price_source=source)
    event_date = st.effective_date or st.evidence_date
    if st.is_terminal and event_date is not None and event_date < start:
        return PeriodReturn(None, False, f"{st.status.value} on {event_date}, before the period starts",
                            b["date"], e["date"], False, st.terminal.basis)
    if st.is_terminal and event_date is not None and event_date <= end:
        t = st.terminal
        if not t.available:
            return PeriodReturn(None, False,
                                f"{st.status.value} on {event_date}: terminal return unavailable ({t.detail})",
                                b["date"], e["date"], False, t.basis)
        return PeriodReturn((1.0 + value) * (1.0 + t.value) - 1.0, True,
                            f"includes terminal return ({t.basis.value})", b["date"], e["date"], True, t.basis)
    return PeriodReturn(value, True, "", b["date"], e["date"])
