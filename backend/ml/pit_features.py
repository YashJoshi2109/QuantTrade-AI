"""Point-in-time (PIT) cross-sectional features from SEC filings, keyed by ``available_at``.

Every value a feature uses carries the time it became public:

* FSDS facts       -> EDGAR acceptance time of the filing that reported them
* Form 4 trades    -> filing date 18:00 ET (the insider data set has no acceptance time)
* 13F breadth      -> report period end + 45 days, 18:00 ET (the filing deadline; only
                      reports filed by then are counted)
* Lazy Prices      -> EDGAR acceptance time of the 10-K / 10-Q

A feature on trading day ``t`` may use a record only if ``available_at <=
cutoff(t)`` where ``cutoff(t)`` = 09:30 ET on ``t`` (``decision_cutoff``): the
record was public before the market opened on the day whose close is the entry
price. Nothing reported later is ever joined, so ``as_of`` before a filing
returns nothing (``tests/ml/test_pit_features.py``).

Feature families (all computed with what was known at the time):

``sue``               standardized unexpected earnings, seasonal random walk:
                      (EPS_q - EPS_{q-4}) / std of the last 8 such changes (>= 4 needed)
``days_since_earn``   trading-calendar days since the latest 10-K/10-Q was public
``sue_x_recency``     sue * exp(-days_since_earn / 30)   (drift is strongest right after)
``accruals``          (NI_ttm - CFO_ttm) / average total assets          (Sloan 1996)
``cfo_to_assets``     CFO_ttm / total assets   (cash-flow vs earnings quality, with accruals)
``gross_prof``        gross profit_ttm / total assets                     (Novy-Marx 2013)
``asset_growth``      assets / assets 12 months earlier - 1               (Cooper et al. 2008)
``ep`` ``bp`` ``fcf_ev``  E/P, B/P, FCF/EV with price x shares outstanding at t
``ep_sr`` ``bp_sr`` ``fcf_ev_sr``  the same, percentile-ranked within sector on each date
``ins_net_90d``       open-market insider buys - sells (codes P/S, non-derivative, Form 4,
                      10b5-1 plan trades excluded) over 90 days / market cap
``ins_cluster_buy``   1 if >= 3 distinct insiders bought in the last 90 days
``breadth_chg``       change in the fraction of 13F filers holding the stock (Chen-Hong-Stein)
``lazy_sim_10k`` ``lazy_sim_10q``  cosine similarity of the latest 10-K / 10-Q to the
                      previous filing of the same form (Cohen-Malloy-Nguyen "Lazy Prices")

FINRA data (short interest, short volume) is not used: its licence does not allow it.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Dict, Iterable, Optional, Sequence

import numpy as np
import pandas as pd

ET = "America/New_York"
CUTOFF_HOUR, CUTOFF_MINUTE = 9, 30

# logical concept -> FSDS tags in priority order
FLOW_TAGS: Dict[str, tuple[str, ...]] = {
    "ni": ("NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic",
           "IncomeLossFromContinuingOperations"),
    "rev": ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
            "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueGoodsNet"),
    "cogs": ("CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold", "CostOfServices"),
    "gp": ("GrossProfit",),
    "cfo": ("NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"),
    "capex": ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"),
    "eps": ("EarningsPerShareDiluted", "EarningsPerShareBasic", "EarningsPerShareBasicAndDiluted"),
    "wsh": ("WeightedAverageNumberOfDilutedSharesOutstanding", "WeightedAverageNumberOfSharesOutstandingBasic"),
}
INSTANT_TAGS: Dict[str, tuple[str, ...]] = {
    "assets": ("Assets",),
    "equity": ("StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"),
    "cash": ("CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"),
    "ltd": ("LongTermDebtNoncurrent", "LongTermDebt"),
    "std": ("DebtCurrent", "LongTermDebtCurrent", "ShortTermBorrowings"),
    "pref": ("PreferredStockValue",),
    "shares_bs": ("CommonStockSharesOutstanding",),
}
COVER_SHARES = "EntityCommonStockSharesOutstanding"
TAGS = sorted({t for v in (*FLOW_TAGS.values(), *INSTANT_TAGS.values()) for t in v} | {COVER_SHARES})
EARNINGS_FORMS = {"10-K", "10-Q", "10-KT", "10-QT"}
SUE_MIN_SD, SUE_CLIP = 0.01, 20.0          # scale floor (EPS is reported in cents) and cap

FUNDAMENTAL_FEATURES = ["sue", "days_since_earn", "sue_x_recency", "accruals", "cfo_to_assets", "gross_prof",
                        "asset_growth", "ep", "bp", "fcf_ev", "ep_sr", "bp_sr", "fcf_ev_sr"]
INSIDER_FEATURES = ["ins_net_90d", "ins_cluster_buy", "ins_buyers_90d"]
F13_FEATURES = ["breadth_chg", "breadth"]
LANG_FEATURES = ["lazy_sim_10k", "lazy_sim_10q"]
PIT_FEATURES = FUNDAMENTAL_FEATURES + INSIDER_FEATURES + F13_FEATURES + LANG_FEATURES


# ── time ─────────────────────────────────────────────────────────────────────

def decision_cutoff(dates: pd.Series | pd.DatetimeIndex) -> pd.Series:
    """Trading date -> 09:30 US Eastern that day, as UTC: the latest
    ``available_at`` a feature on that date may use."""
    d = pd.to_datetime(pd.Series(dates)).dt.normalize() + pd.Timedelta(hours=CUTOFF_HOUR, minutes=CUTOFF_MINUTE)
    return d.dt.tz_localize(ET).dt.tz_convert("UTC")


def _naive_utc(s) -> pd.Series:
    s = _utc(pd.Series(s))
    return s.dt.tz_convert(None)


def _utc(s: pd.Series) -> pd.Series:
    s = pd.to_datetime(s)
    return s.dt.tz_localize("UTC") if s.dt.tz is None else s.dt.tz_convert("UTC")


def _months(m: int, n: int) -> int:
    """Month index ``n`` months from month index ``m`` (FSDS rounds ddate/period to month ends)."""
    return m + n


def _midx(s: pd.Series) -> np.ndarray:
    """Dates -> month index (year * 12 + month - 1)."""
    d = pd.to_datetime(s)
    return (d.dt.year * 12 + d.dt.month - 1).to_numpy()


# ── 1. per-filing fundamental snapshots ─────────────────────────────────────

def filing_snapshots(num: pd.DataFrame, sub: pd.DataFrame, ciks: Optional[Iterable[str]] = None) -> pd.DataFrame:
    """One row per filing (cik, adsh): fundamentals as known right after that
    filing was accepted, built only from facts of filings accepted no later.

    ``num``: adsh, tag, ddate, qtrs, value (``ml.pit_backfill.parse_fsds_zip``)
    ``sub``: adsh, cik, form, period, sic, available_at
    """
    sub = sub[["adsh", "cik", "form", "period", "sic", "available_at"]].copy()
    if ciks is not None:
        sub = sub[sub["cik"].isin(set(ciks))]
    sub["available_at"] = _utc(sub["available_at"])
    sub = sub.dropna(subset=["period", "available_at"])
    sub["pm"] = _midx(sub["period"])
    sub = sub.sort_values(["cik", "available_at", "adsh"])
    num = num[num["tag"].isin(set(TAGS)) & num["adsh"].isin(set(sub["adsh"]))]
    num = num.dropna(subset=["ddate", "value"]).sort_values("adsh", kind="stable")
    n_adsh = num["adsh"].to_numpy()
    n_tag = num["tag"].to_numpy()
    n_m = _midx(num["ddate"])
    n_q = num["qtrs"].astype(int).to_numpy()
    n_v = num["value"].astype(float).to_numpy()
    starts = {}
    if len(n_adsh):
        brk = np.flatnonzero(np.r_[True, n_adsh[1:] != n_adsh[:-1], True])
        starts = {n_adsh[i]: (i, j) for i, j in zip(brk[:-1], brk[1:])}
    rows = []
    for cik, subs in sub.groupby("cik", sort=False):
        known: Dict[tuple, float] = {}        # (tag, month, qtrs) -> value, latest accepted wins
        shares_cover: list[tuple] = []        # (month, value) for the cover-page share count
        d_hist: list[float] = []              # past seasonal EPS changes (for SUE scale)
        last_event_q: Optional[int] = None
        for f in subs.itertuples(index=False):
            sl = starts.get(f.adsh)
            if sl is not None:
                for k in range(sl[0], sl[1]):
                    if n_tag[k] == COVER_SHARES:
                        shares_cover.append((int(n_m[k]), float(n_v[k])))
                    else:
                        known[(n_tag[k], int(n_m[k]), int(n_q[k]))] = float(n_v[k])
            snap = _snapshot(known, shares_cover, int(f.pm))
            ev = f.form in EARNINGS_FORMS
            sue = np.nan
            if ev and np.isfinite(snap["d_eps"]) and f.pm != last_event_q:
                hist = d_hist[-8:]
                if len(hist) >= 4:
                    sd = max(float(np.std(hist, ddof=1)), SUE_MIN_SD)   # EPS moves in cents
                    sue = float(np.clip(snap["d_eps"] / sd, -SUE_CLIP, SUE_CLIP))
                d_hist.append(snap["d_eps"])
                last_event_q = f.pm
            rows.append({"cik": cik, "adsh": f.adsh, "form": f.form, "period": f.period,
                         "available_at": f.available_at, "sic": f.sic, "earn_event": ev, "sue": sue, **snap})
    out = pd.DataFrame(rows)
    return out.sort_values(["cik", "available_at"]).reset_index(drop=True) if len(out) else out


def _val(known: dict, concept: Dict[str, tuple], name: str, ddate: int, qtrs: int) -> float:
    for t in concept[name]:
        v = known.get((t, ddate, qtrs))
        if v is not None:
            return v
    return np.nan


def _ttm(known: dict, name: str, P: int) -> float:
    """Trailing-twelve-month flow ending at period ``P``."""
    a = _val(known, FLOW_TAGS, name, P, 4)
    if np.isfinite(a):
        return a
    for k in (3, 2, 1):
        ytd = _val(known, FLOW_TAGS, name, P, k)
        if not np.isfinite(ytd):
            continue
        ytd_ly = _val(known, FLOW_TAGS, name, _months(P, -12), k)
        ann = _val(known, FLOW_TAGS, name, _months(P, -3 * k), 4)
        if np.isfinite(ytd_ly) and np.isfinite(ann):
            return ann + ytd - ytd_ly
    qs = [_quarter(known, name, _months(P, -3 * i)) for i in range(4)]   # Q4 derived from the 10-K
    return float(np.sum(qs)) if all(np.isfinite(qs)) else np.nan


def _quarter(known: dict, name: str, P: int) -> float:
    """Single fiscal-quarter flow ending at ``P`` (Q4 = annual - 9-month YTD)."""
    q = _val(known, FLOW_TAGS, name, P, 1)
    if np.isfinite(q):
        return q
    a = _val(known, FLOW_TAGS, name, P, 4)
    y9 = _val(known, FLOW_TAGS, name, _months(P, -3), 3)
    return a - y9 if np.isfinite(a) and np.isfinite(y9) else np.nan


def _instant(known: dict, name: str, P: int) -> float:
    return _val(known, INSTANT_TAGS, name, P, 0)


def _snapshot(known: dict, shares_cover: list, P: int) -> dict:
    ni, cfo, capex = _ttm(known, "ni", P), _ttm(known, "cfo", P), _ttm(known, "capex", P)
    rev, cogs, gp = _ttm(known, "rev", P), _ttm(known, "cogs", P), _ttm(known, "gp", P)
    if not np.isfinite(gp) and np.isfinite(rev) and np.isfinite(cogs):
        gp = rev - cogs
    assets, assets_ly = _instant(known, "assets", P), _instant(known, "assets", _months(P, -12))
    debt = np.nansum([_instant(known, "ltd", P), _instant(known, "std", P)])
    eps_q, eps_ly = _quarter(known, "eps", P), _quarter(known, "eps", _months(P, -12))
    if not (np.isfinite(eps_q) and np.isfinite(eps_ly)):   # fall back to NI / weighted shares
        ws = _val(known, FLOW_TAGS, "wsh", P, 1)
        ws_ly = _val(known, FLOW_TAGS, "wsh", _months(P, -12), 1)
        nq, nq_ly = _quarter(known, "ni", P), _quarter(known, "ni", _months(P, -12))
        if all(np.isfinite([ws, ws_ly, nq, nq_ly])) and ws > 0 and ws_ly > 0:
            eps_q, eps_ly = nq / ws, nq_ly / ws_ly
    shares = np.nan
    if shares_cover:
        dd, v = max(shares_cover, key=lambda x: x[0])
        if dd >= _months(P, -6) and v > 0:
            shares = v
    if not np.isfinite(shares):
        for cand in (_instant(known, "shares_bs", P), _val(known, FLOW_TAGS, "wsh", P, 1),
                     _val(known, FLOW_TAGS, "wsh", P, 4)):
            if np.isfinite(cand) and cand > 0:
                shares = cand
                break
    return {"ni_ttm": ni, "cfo_ttm": cfo, "capex_ttm": capex, "rev_ttm": rev, "gp_ttm": gp,
            "assets": assets, "assets_ly": assets_ly, "equity": _instant(known, "equity", P),
            "cash": _instant(known, "cash", P), "debt": debt, "pref": _instant(known, "pref", P),
            "shares": shares, "eps_q": eps_q, "eps_q_ly": eps_ly,
            "d_eps": eps_q - eps_ly if np.isfinite(eps_q) and np.isfinite(eps_ly) else np.nan}


# ── 2. joins onto a daily (symbol, date) grid ───────────────────────────────

def asof_join(grid: pd.DataFrame, events: pd.DataFrame, key: str, cols: Sequence[str],
              suffix: str = "") -> pd.DataFrame:
    """For each grid row (``key``, date) attach ``cols`` of the latest event with
    ``available_at <= decision_cutoff(date)``. Grid order is preserved."""
    g = grid[[key, "date"]].copy()
    g["_cut"] = _naive_utc(decision_cutoff(g["date"])).to_numpy()     # naive UTC internally
    g["_i"] = np.arange(len(g))
    e = events[[key, "available_at", *cols]].dropna(subset=["available_at"]).copy()
    e["available_at"] = _naive_utc(e["available_at"])
    e = e.sort_values("available_at")
    g[key] = g[key].astype(str).astype(object)      # one key dtype on both sides
    e[key] = e[key].astype(str).astype(object)
    g = g.sort_values("_cut")
    m = pd.merge_asof(g, e, left_on="_cut", right_on="available_at", by=key, direction="backward",
                      allow_exact_matches=True)
    m = m.sort_values("_i")
    out = grid.copy()
    for c in cols:
        out[c + suffix] = m[c].to_numpy()
    if "available_at" in m:
        out["_avail" + suffix] = m["available_at"].to_numpy()
    return out


def sector_from_sic(sic) -> str:
    """SIC code -> broad sector (SIC divisions, with tech / healthcare / finance split out)."""
    try:
        s = int(sic)
    except (TypeError, ValueError):
        return "Unknown"
    if 1 <= s < 1000:
        return "Agriculture"
    if 1000 <= s < 1500:
        return "Energy & Mining" if s not in range(1300, 1400) else "Energy"
    if 1500 <= s < 1800:
        return "Construction"
    if s in range(2830, 2840) or s in range(3840, 3852) or 8000 <= s < 8100:
        return "Healthcare"
    if s in range(3570, 3580) or s in range(3660, 3680) or s in range(7370, 7380) or s == 3825:
        return "Technology"
    if s in range(2900, 3000):
        return "Energy"
    if 2000 <= s < 4000:
        return "Manufacturing"
    if 4800 <= s < 4900:
        return "Telecom & Media"
    if 4900 <= s < 5000:
        return "Utilities"
    if 4000 <= s < 4800:
        return "Transportation"
    if 5000 <= s < 5200:
        return "Wholesale"
    if 5200 <= s < 6000:
        return "Retail"
    if 6000 <= s < 6800:
        return "Finance"
    if 7000 <= s < 9000:
        return "Services"
    return "Other"


def fundamental_features(grid: pd.DataFrame, snaps: pd.DataFrame) -> pd.DataFrame:
    """``grid``: symbol, cik, date, raw_close (as-traded price). Adds FUNDAMENTAL_FEATURES."""
    cols = ["sue", "ni_ttm", "cfo_ttm", "capex_ttm", "gp_ttm", "assets", "assets_ly", "equity", "cash",
            "debt", "pref", "shares", "sic"]
    s = snaps.copy()
    out = asof_join(grid, s, "cik", cols)
    ev = s[s["earn_event"]]
    e2 = asof_join(grid, ev.rename(columns={"sue": "sue_ev"}), "cik", ["sue_ev"], suffix="")
    out["sue"] = e2["sue_ev"].to_numpy()
    # trading days since the latest earnings filing was public
    avail = pd.to_datetime(e2["_avail"]).to_numpy()            # naive UTC
    cut = _naive_utc(decision_cutoff(out["date"])).to_numpy()
    out["days_since_earn"] = ((cut - avail) / np.timedelta64(1, "D")) * (252 / 365.25)
    out.loc[out["days_since_earn"] > 400, ["sue"]] = np.nan          # stale: no filing for > 1.5y
    out["sue_x_recency"] = out["sue"] * np.exp(-out["days_since_earn"] / 30.0)
    avg_a = out[["assets", "assets_ly"]].mean(axis=1, skipna=False)
    pos = lambda x: x.where(x > 0)       # noqa: E731
    out["accruals"] = (out["ni_ttm"] - out["cfo_ttm"]) / pos(avg_a)
    out["cfo_to_assets"] = out["cfo_ttm"] / pos(out["assets"])
    out["gross_prof"] = out["gp_ttm"] / pos(out["assets"])
    out["asset_growth"] = out["assets"] / pos(out["assets_ly"]) - 1
    mcap = out["raw_close"] * out["shares"]
    out["mcap"] = mcap
    ev_ = mcap + out["debt"].fillna(0) + out["pref"].fillna(0) - out["cash"].fillna(0)
    out["ep"] = out["ni_ttm"] / pos(mcap)
    out["bp"] = out["equity"] / pos(mcap)
    out["fcf_ev"] = (out["cfo_ttm"] - out["capex_ttm"].fillna(0)) / pos(ev_)
    out["sector"] = out["sic"].map(sector_from_sic)
    for c in ("ep", "bp", "fcf_ev"):
        out[f"{c}_sr"] = out.groupby(["date", "sector"])[c].rank(pct=True) - 0.5
    for c in ("accruals", "cfo_to_assets", "gross_prof", "asset_growth", "ep", "bp", "fcf_ev", "sue"):
        out[c] = winsorize_by_date(out, c)
    return out


def winsorize_by_date(df: pd.DataFrame, col: str, q: float = 0.01) -> pd.Series:
    g = df.groupby("date")[col]
    lo, hi = g.transform(lambda s: s.quantile(q)), g.transform(lambda s: s.quantile(1 - q))
    return df[col].clip(lo, hi)


# ── insiders (Form 4) ────────────────────────────────────────────────────────

def insider_events(form4: pd.DataFrame) -> pd.DataFrame:
    """Discretionary open-market trades: Form 4/4A, code P or S, positive shares and
    price, NOT under a Rule 10b5-1 plan. value > 0 for buys, < 0 for sells."""
    f = form4[form4["form"].isin(["4", "4/A"]) & form4["code"].isin(["P", "S"]) & ~form4["plan_10b5_1"]]
    f = f[(f["shares"] > 0) & (f["price"] > 0)]
    v = f["shares"] * f["price"]
    return pd.DataFrame({"cik": f["issuer_cik"], "owner": f["owner_cik"], "available_at": _utc(f["available_at"]),
                         "value": np.where(f["code"] == "P", v, -v), "buy": f["code"] == "P"}).reset_index(drop=True)


def insider_features(grid: pd.DataFrame, events: pd.DataFrame, window_days: int = 90,
                     cluster_min: int = 3) -> pd.DataFrame:
    """``grid``: cik, date, mcap. Rolling ``window_days`` calendar-day window of
    trades public by the decision cutoff."""
    out = grid.copy()
    net = np.full(len(out), np.nan)
    nbuy = np.zeros(len(out))
    cut_all = _naive_utc(decision_cutoff(out["date"])).to_numpy().astype("datetime64[ns]").astype(np.int64)
    win = np.int64(window_days * 86400 * 1e9)
    ev_by = {c: g.sort_values("available_at") for c, g in events.groupby("cik")}
    for cik, idx in out.groupby("cik").indices.items():
        g = ev_by.get(cik)
        if g is None:
            net[idx] = 0.0
            continue
        t = _naive_utc(g["available_at"]).to_numpy().astype("datetime64[ns]").astype(np.int64)
        cv = np.concatenate([[0.0], np.cumsum(g["value"].to_numpy())])
        c = cut_all[idx]
        hi = np.searchsorted(t, c, side="right")
        lo = np.searchsorted(t, c - win, side="right")
        net[idx] = cv[hi] - cv[lo]
        b = g[g["buy"].to_numpy()]
        if len(b):
            bt = _naive_utc(b["available_at"]).to_numpy().astype("datetime64[ns]").astype(np.int64)
            own = b["owner"].to_numpy()
            # distinct buyers in (c - win, c]: for each owner, its latest buy <= c must be > c - win
            for o in np.unique(own):
                ot = np.sort(bt[own == o])
                k = np.searchsorted(ot, c, side="right")
                last = np.where(k > 0, ot[np.maximum(k - 1, 0)], np.iinfo(np.int64).min)
                nbuy[idx] += (k > 0) & (last > c - win)
    mc = out["mcap"].where(out["mcap"] > 0) if "mcap" in out else np.nan
    out["ins_net_90d"] = net / mc
    out["ins_buyers_90d"] = nbuy
    out["ins_cluster_buy"] = (nbuy >= cluster_min).astype(float)
    return out


# ── 13F breadth ──────────────────────────────────────────────────────────────

_SUFFIX = {"INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LIMITED", "PLC", "NV", "SA",
           "AG", "LP", "THE", "COM", "NEW", "DEL", "DE", "CL", "A", "B", "CLASS", "ORD", "SHS", "N", "V", "HLDGS",
           "HOLDINGS", "GROUP", "GRP"}


def norm_name(s: str) -> str:
    s = re.sub(r"[^A-Z0-9 ]", " ", (s or "").upper().replace("&", " AND "))
    w = s.split()
    while w and w[-1] in _SUFFIX:
        w.pop()
    while w and w[0] == "THE":
        w.pop(0)
    return " ".join(w)


def map_cusip_to_cik(f13: pd.DataFrame, names: pd.DataFrame) -> pd.DataFrame:
    """CUSIP -> CIK by exact normalized issuer name (13F NAMEOFISSUER vs every
    name a CIK has filed under in FSDS + SEC's current titles). Names shared by
    several CIKs are dropped. Returns cusip, cik."""
    nm = names.assign(n=names["name"].map(norm_name))
    nm = nm[nm["n"].str.len() >= 3].drop_duplicates(["n", "cik"])
    uniq = nm.groupby("n")["cik"].nunique()
    nm = nm[nm["n"].isin(uniq[uniq == 1].index)].drop_duplicates("n").set_index("n")["cik"]
    c = f13[["cusip", "name", "holders"]].copy()
    c["n"] = c["name"].map(norm_name)
    c["cik"] = c["n"].map(nm)
    c = c.dropna(subset=["cik"])
    best = c.groupby(["cusip", "cik"])["holders"].sum().reset_index()
    best = best.sort_values("holders").drop_duplicates("cusip", keep="last")   # one CIK per CUSIP
    return best[["cusip", "cik"]]


def breadth_events(f13: pd.DataFrame, cusip_cik: pd.DataFrame) -> pd.DataFrame:
    """Per CIK and report period: breadth = holders / filers that period (main
    share class = the CUSIP with the most holders), and its change versus the
    previous period. ``available_at`` from the data set (period end + 45 days)."""
    d = f13.merge(cusip_cik, on="cusip", how="inner")
    d = d.sort_values("holders").drop_duplicates(["cik", "period"], keep="last")
    d["breadth"] = d["holders"] / d["n_filers"]
    d = d.sort_values(["cik", "period"])
    prev_p = d.groupby("cik")["period"].shift(1)
    gap = (d["period"] - prev_p).dt.days
    d["breadth_chg"] = (d["breadth"] - d.groupby("cik")["breadth"].shift(1)).where(gap.between(80, 100))
    return d[["cik", "period", "available_at", "breadth", "breadth_chg"]].reset_index(drop=True)


# ── Lazy Prices ──────────────────────────────────────────────────────────────

def lang_features(grid: pd.DataFrame, lang: pd.DataFrame) -> pd.DataFrame:
    """Latest 10-K / 10-Q similarity known at the cutoff. 10-Qs are compared with the
    same fiscal quarter a year earlier (``similarity_yoy``) when available."""
    out = grid.copy()
    for form, col in (("10-K", "lazy_sim_10k"), ("10-Q", "lazy_sim_10q")):
        src = "similarity_yoy" if "similarity_yoy" in lang.columns else "similarity_prev"
        e = lang[(lang["form"] == form)][["ticker", "available_at", src]].dropna(subset=[src]).rename(
            columns={src: col, "ticker": "symbol"})
        if e.empty:
            out[col] = np.nan
            continue
        out = asof_join(out, e, "symbol", [col], suffix="").drop(columns=["_avail"], errors="ignore")
    return out


# ── universe ─────────────────────────────────────────────────────────────────

def pit_universe(prices: pd.DataFrame, top_n: int = 1000, lookback: int = 63, min_price: float = 3.0,
                 min_history: int = 252) -> pd.DataFrame:
    """Monthly point-in-time liquidity universe: at each month's last trading
    day, the ``top_n`` symbols by median dollar volume (split-adjusted close x
    volume) over the last ``lookback`` days, with as-traded price >= ``min_price``
    and >= ``min_history`` days of history. Membership applies to the next
    month's trading days. Uses only data up to the formation date.

    ``prices``: symbol, date, close, raw_close, volume.  Returns (symbol, date) rows."""
    p = prices[["symbol", "date", "close", "raw_close", "volume"]].copy()
    p["dv"] = p["close"] * p["volume"]
    dv = p.pivot(index="date", columns="symbol", values="dv").sort_index()
    rc = p.pivot(index="date", columns="symbol", values="raw_close").reindex(dv.index)
    med = dv.rolling(lookback, min_periods=int(lookback * 0.8)).median()
    hist = dv.notna().cumsum()
    dates = dv.index
    month = dates.to_period("M")
    form_days = dates[np.r_[month[1:] != month[:-1], True]]
    rows = []
    for i, fd in enumerate(form_days[:-1]):
        ok = (hist.loc[fd] >= min_history) & (rc.loc[fd] >= min_price) & med.loc[fd].notna()
        top = med.loc[fd][ok].nlargest(top_n).index
        nxt = dates[(dates > fd) & (dates <= form_days[i + 1])]
        rows.append(pd.DataFrame({"date": np.repeat(nxt.to_numpy(), len(top)),
                                  "symbol": np.tile(top.to_numpy(), len(nxt))}))
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame(columns=["date", "symbol"])


def coverage_report(universe: pd.DataFrame, sub: pd.DataFrame, cik_by_symbol: Dict[str, str],
                    priced_ciks: Iterable[str]) -> dict:
    """How survivorship-biased is the price data? Per year: 10-K filers in FSDS
    (any size) vs those with price data; filers that stopped filing (proxy for
    delisted / acquired) with and without prices."""
    priced = set(priced_ciks)
    s = sub[sub["form"].isin(["10-K", "10-K/A"])].copy()
    s["year"] = pd.to_datetime(s["filed"]).dt.year
    last_year = s.groupby("cik")["year"].max()
    rep = {}
    for y, g in s.groupby("year"):
        ciks = set(g["cik"])
        gone = {c for c in ciks if last_year.get(c, y) <= y and y < s["year"].max() - 1}
        rep[int(y)] = {"10k_filers": len(ciks), "with_prices": len(ciks & priced),
                       "stopped_filing_after": len(gone), "stopped_with_prices": len(gone & priced)}
    u = universe.groupby(universe["date"].dt.year)["symbol"].nunique().to_dict() if len(universe) else {}
    return {"by_year": rep, "universe_names_by_year": {int(k): int(v) for k, v in u.items()},
            "note": ("Free price data (yfinance) covers listed names only: companies that were delisted, "
                     "acquired or went bankrupt before 2026 have no prices, so they cannot enter the "
                     "universe. 'stopped_with_prices' near 0 measures that survivorship bias.")}


# ── assemble ─────────────────────────────────────────────────────────────────

def build_panel(prices: pd.DataFrame, universe: pd.DataFrame, cik_by_symbol: Dict[str, str],
                snaps: pd.DataFrame, insider_ev: Optional[pd.DataFrame] = None,
                breadth_ev: Optional[pd.DataFrame] = None, lang: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    """Universe rows (symbol, date) + raw_close -> PIT feature columns."""
    g = universe.merge(prices[["symbol", "date", "raw_close"]], on=["symbol", "date"], how="left")
    g["cik"] = g["symbol"].map(cik_by_symbol)
    g = g.dropna(subset=["cik"]).reset_index(drop=True)
    g = fundamental_features(g, snaps)
    if insider_ev is not None:
        g = insider_features(g, insider_ev)
    if breadth_ev is not None:
        g = asof_join(g, breadth_ev, "cik", ["breadth", "breadth_chg"], suffix="").drop(columns=["_avail"],
                                                                                        errors="ignore")
    if lang is not None and len(lang):
        g = lang_features(g, lang)
    for c in PIT_FEATURES:
        if c not in g:
            g[c] = np.nan
    return g
