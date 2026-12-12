"""Market regimes from information available on each date.

Definition (the same rule as the legacy research, ``ml.phase9_ic.detect_regimes``,
applied to a point-in-time index instead of SPY): for a signal date ``t``

1. take the point-in-time universe members of ``t`` (``BuiltDataset.universe[t]``,
   decided with what was known on ``t``);
2. read each member through the PREDICTIVE view at ``t`` (bars dated <= t,
   corporate actions known <= t) and its adjusted closes over the last
   ``LOOKBACK_SESSIONS`` bars;
3. the index return of a session is the equal-weight mean of the members' daily
   adjusted-close returns on that session (names with no return that day are left
   out); the index level is their compounded product;
4. ``detect_regimes`` on that level series; the regime of ``t`` is its last label:

       high_vol       60-session annualised vol >= 25%
       correction     high_vol and 20-session return < -3%
       trending_up    vol < 25% and 20-session return > +3%
       trending_down  vol < 25% and 20-session return < -3%
       range_bound    otherwise
       unknown        fewer than 61 index levels (not used in any statistic)

Nothing dated after ``t`` and no action learnt after ``t`` enters the regime of
``t``. SPY is not in the pinned snapshot, so it is not used.
"""
from __future__ import annotations

from datetime import date
from typing import Dict, Iterable

import numpy as np
import pandas as pd

from ml import phase9_ic as p9

LOOKBACK_SESSIONS = 81           # 61 levels are needed for a 60-session vol and a 20-session return
DEFINITION = ("ml.phase9_ic.detect_regimes on a point-in-time equal-weight index of the universe members of "
              "each date, from the predictive view at that date (bars <= t, actions known <= t)")


def regime_on(md, member_ids: Iterable[str], t: date) -> str:
    rets = {}
    for sid in member_ids:
        frame = md.adjusted_ohlcv(md.predictive(sid, t))
        if frame.empty:
            continue
        s = pd.Series(frame["adj_close"].to_numpy(dtype=float), index=list(frame["date"])).tail(LOOKBACK_SESSIONS)
        rets[sid] = s.pct_change()
    if not rets:
        return "unknown"
    ew = pd.DataFrame(rets).sort_index().mean(axis=1, skipna=True).dropna()
    if ew.empty:
        return "unknown"
    level = pd.concat([pd.Series([1.0]), (1.0 + ew).cumprod().reset_index(drop=True)], ignore_index=True)
    return str(p9.detect_regimes(level).iloc[-1])


def regimes_by_date(md, dataset, dates: Iterable[date]) -> Dict[date, str]:
    return {t: regime_on(md, dataset.universe[t].member_ids, t) for t in sorted(set(dates))}


__all__ = ["DEFINITION", "LOOKBACK_SESSIONS", "regime_on", "regimes_by_date"]
