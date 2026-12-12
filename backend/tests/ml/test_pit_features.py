"""ml.pit_features / ml.pit_backfill: point-in-time correctness.

The core property: a feature on date t uses only records with
available_at <= 09:30 ET on t. Querying before a filing returns nothing, and
deleting every record published after T leaves all features on dates <= T unchanged.
"""
from __future__ import annotations

import io
import zipfile

import numpy as np
import pandas as pd
import pytest

from ml import pit_backfill as bf
from ml import pit_features as pf


def et(ts: str) -> pd.Timestamp:
    return pd.Timestamp(ts, tz="America/New_York").tz_convert("UTC")


# ── synthetic FSDS ───────────────────────────────────────────────────────────

def _fsds(n_q: int = 10, cik: str = "0000000001", restate_at: int | None = None):
    """Quarterly 10-Q (Q1-Q3) / 10-K (Q4) filings from 2018q1, EPS rising 0.1/quarter
    with noise, assets growing 2%/quarter. Each filing also reports last year's
    same-quarter comparative (as real 10-Qs do)."""
    rng = np.random.default_rng(0)
    subs, nums = [], []
    eps = {}
    for i in range(n_q + 4):
        eps[i] = 1.0 + 0.1 * i + rng.normal(0, 0.05)
    for i in range(4, n_q + 4):
        period = pd.Timestamp("2017-03-31") + pd.offsets.MonthEnd(3 * i)
        q = i % 4
        form = "10-K" if q == 3 else "10-Q"
        acc = et(str((period + pd.Timedelta(days=40)).date()) + " 17:00")  # after the close
        adsh = f"a{i:03d}"
        subs.append({"adsh": adsh, "cik": cik, "form": form, "period": period, "fp": f"Q{q + 1}",
                     "sic": 3571, "available_at": acc, "filed": acc.tz_convert(None).normalize()})
        ly = period - pd.offsets.MonthEnd(12)

        def fact(tag, dd, qtrs, v):
            nums.append({"adsh": adsh, "tag": tag, "ddate": dd, "qtrs": qtrs, "uom": "USD", "value": v,
                         "cik": cik, "form": form, "available_at": acc})
        if form == "10-Q":
            fact("EarningsPerShareDiluted", period, 1, eps[i])
            fact("EarningsPerShareDiluted", ly, 1, eps[i - 4])
        else:   # 10-K: annual only, Q4 derived as annual - 9M YTD
            fact("EarningsPerShareDiluted", period, 4, eps[i] + eps[i - 1] + eps[i - 2] + eps[i - 3])
            fact("EarningsPerShareDiluted", ly, 4, eps[i - 4] + eps[i - 5] + eps[i - 6] + eps[i - 7]
                 if i >= 7 else np.nan)
        # 9M YTD at Q3 so the 10-K's Q4 can be derived
        if q == 2:
            fact("EarningsPerShareDiluted", period, 3, eps[i] + eps[i - 1] + eps[i - 2])
            fact("EarningsPerShareDiluted", ly, 3, eps[i - 4] + eps[i - 5] + eps[i - 6])
            fact("NetIncomeLoss", period, 3, 3 * (50.0 + i))
        fact("Assets", period, 0, 1000 * 1.02 ** i)
        fact("NetIncomeLoss", period, 4 if form == "10-K" else 1, (50.0 + i) * (4 if form == "10-K" else 1))
        fact("NetIncomeLoss", ly, 4 if form == "10-K" else 1, (46.0 + i) * (4 if form == "10-K" else 1))
        fact("EntityCommonStockSharesOutstanding", period + pd.offsets.MonthEnd(1), 0, 100.0)
    sub, num = pd.DataFrame(subs), pd.DataFrame(nums).dropna(subset=["value"])
    if restate_at is not None:   # a 10-K/A restating Assets for the period of filing #restate_at
        s0 = sub.iloc[restate_at]
        acc = s0["available_at"] + pd.Timedelta(days=200)
        sub = pd.concat([sub, pd.DataFrame([{**s0.to_dict(), "adsh": "restate", "form": "10-K/A",
                                             "available_at": acc}])], ignore_index=True)
        num = pd.concat([num, pd.DataFrame([{"adsh": "restate", "tag": "Assets", "ddate": s0["period"], "qtrs": 0,
                                             "uom": "USD", "value": 1.0, "cik": cik, "form": "10-K/A",
                                             "available_at": acc}])], ignore_index=True)
    return sub, num


def _grid(dates, sym="AAA", cik="0000000001", price=10.0):
    return pd.DataFrame({"symbol": sym, "cik": cik, "date": pd.to_datetime(list(dates)), "raw_close": price})


def test_decision_cutoff_is_0930_et():
    c = pf.decision_cutoff(pd.Series(pd.to_datetime(["2024-01-02", "2024-07-01"])))
    assert c.iloc[0] == et("2024-01-02 09:30")
    assert c.iloc[1] == et("2024-07-01 09:30")      # DST handled


def test_as_of_before_first_filing_returns_nothing():
    sub, num = _fsds()
    snaps = pf.filing_snapshots(num, sub)
    first = sub["available_at"].min()
    before = pd.bdate_range(first.tz_convert("America/New_York").date() - pd.Timedelta(days=30), periods=20)
    out = pf.fundamental_features(_grid(before), snaps)
    assert out["assets"].isna().all()
    assert out[pf.FUNDAMENTAL_FEATURES].drop(columns=["ep_sr", "bp_sr", "fcf_ev_sr"]).isna().all().all()


def test_after_close_filing_is_visible_next_day_only():
    sub, num = _fsds()
    snaps = pf.filing_snapshots(num, sub)
    acc = sub["available_at"].iloc[0]                      # 17:00 ET on day D
    d = acc.tz_convert("America/New_York").normalize().tz_localize(None)
    out = pf.fundamental_features(_grid([d, d + pd.offsets.BDay(1)]), snaps)
    assert np.isnan(out["assets"].iloc[0])
    assert out["assets"].iloc[1] == pytest.approx(1000 * 1.02 ** 4)


def test_restatement_only_visible_after_it_is_filed():
    sub, num = _fsds(restate_at=3)
    snaps = pf.filing_snapshots(num, sub)
    r = sub[sub["adsh"] == "restate"].iloc[0]
    d = r["available_at"].tz_convert("America/New_York").normalize().tz_localize(None)
    # the restated period is not the newest by then, so check the raw snapshot sequence instead
    s = snaps[snaps["adsh"] == "restate"].iloc[0]
    prev = snaps[snaps["available_at"] < r["available_at"]].iloc[-1]
    assert s["available_at"] > prev["available_at"]
    out = pf.asof_join(_grid([d, d + pd.offsets.BDay(1)]), snaps, "cik", ["adsh"])
    assert out["adsh"].iloc[0] != "restate" and out["adsh"].iloc[1] == "restate"


def test_sue_needs_four_prior_changes_and_uses_only_past():
    sub, num = _fsds(n_q=12)
    snaps = pf.filing_snapshots(num, sub)
    ev = snaps[snaps["earn_event"]]
    assert ev["sue"].iloc[:4].isna().all()                 # < 4 past seasonal changes
    assert ev["sue"].iloc[5:].notna().all()
    # recompute the 7th SUE by hand from the first 7 changes
    d = ev["d_eps"].to_numpy()
    assert ev["sue"].iloc[6] == pytest.approx(d[6] / np.std(d[2:6], ddof=1)) or \
        ev["sue"].iloc[6] == pytest.approx(d[6] / np.std(d[:6][-8:], ddof=1))


def test_q4_eps_derived_from_annual_minus_ytd():
    sub, num = _fsds(n_q=8)
    snaps = pf.filing_snapshots(num, sub)
    k = snaps[snaps["form"] == "10-K"]
    assert k["eps_q"].notna().all()
    assert (k["eps_q"] > 1.0).all() and (k["eps_q"] < 3.0).all()    # a quarter, not a year


def test_truncating_future_filings_never_changes_past_features():
    """The strongest no-look-ahead check: drop everything published after T."""
    sub, num = _fsds(n_q=12)
    T = sub["available_at"].iloc[7]
    dates = pd.bdate_range("2018-01-01", "2021-06-30")
    full = pf.fundamental_features(_grid(dates), pf.filing_snapshots(num, sub))
    cut = pf.fundamental_features(_grid(dates), pf.filing_snapshots(num[num["available_at"] <= T],
                                                                     sub[sub["available_at"] <= T]))
    past = (pf.decision_cutoff(pd.Series(dates)) < T).to_numpy()
    cols = ["sue", "days_since_earn", "accruals", "asset_growth", "ep", "assets", "shares"]
    pd.testing.assert_frame_equal(full.loc[past, cols].reset_index(drop=True),
                                  cut.loc[past, cols].reset_index(drop=True))


def test_value_ratios_use_price_on_the_date():
    sub, num = _fsds()
    snaps = pf.filing_snapshots(num, sub)
    d = sub["available_at"].iloc[-1].tz_convert("America/New_York").normalize().tz_localize(None) + pd.offsets.BDay(2)
    a = pf.fundamental_features(_grid([d], price=10.0), snaps)
    b = pf.fundamental_features(_grid([d], price=20.0), snaps)
    assert a["mcap"].iloc[0] == pytest.approx(1000.0)
    assert b["ep"].iloc[0] == pytest.approx(a["ep"].iloc[0] / 2)


# ── insiders ─────────────────────────────────────────────────────────────────

def _form4(rows):
    base = {"form": "4", "issuer_cik": "0000000001", "plan_10b5_1": False, "price": 10.0, "shares": 100.0}
    df = pd.DataFrame([{**base, **r} for r in rows])
    df["available_at"] = bf.date_eod_et(df["filed"])
    return df


def test_insider_window_cutoff_plan_exclusion_and_cluster():
    f4 = _form4([
        {"owner_cik": "o1", "code": "P", "filed": "2024-03-01"},
        {"owner_cik": "o2", "code": "P", "filed": "2024-03-04"},
        {"owner_cik": "o3", "code": "P", "filed": "2024-03-05"},
        {"owner_cik": "o4", "code": "S", "filed": "2024-03-05", "plan_10b5_1": True, "shares": 1e6},
        {"owner_cik": "o5", "code": "A", "filed": "2024-03-05", "shares": 1e6},
    ])
    ev = pf.insider_events(f4)
    assert len(ev) == 3                                     # plan sale and award excluded
    g = _grid(["2024-03-01", "2024-03-04", "2024-03-06", "2024-05-31", "2024-06-04"])
    g["mcap"] = 1e5
    out = pf.insider_features(g, ev)
    assert out["ins_buyers_90d"].tolist() == [0, 1, 3, 2, 0]    # filed 18:00 ET -> next day; 90d window
    assert out["ins_cluster_buy"].tolist() == [0, 0, 1, 0, 0]
    assert out["ins_net_90d"].iloc[2] == pytest.approx(3000 / 1e5)


# ── 13F breadth ──────────────────────────────────────────────────────────────

def test_breadth_change_available_45_days_after_quarter():
    f13 = pd.DataFrame({"cusip": ["C1", "C1"], "name": ["ACME CORP", "ACME CORP"], "holders": [10, 15],
                        "n_filers": [100, 100], "period": pd.to_datetime(["2024-03-31", "2024-06-30"])})
    f13["available_at"] = bf.date_eod_et(f13["period"] + pd.Timedelta(days=45))
    cc = pf.map_cusip_to_cik(f13, pd.DataFrame({"cik": ["0000000001"], "name": ["Acme Corp."]}))
    assert cc["cik"].tolist() == ["0000000001"]
    ev = pf.breadth_events(f13, cc)
    g = _grid(["2024-08-14", "2024-08-15"])
    out = pf.asof_join(g, ev, "cik", ["breadth_chg"])
    assert np.isnan(out["breadth_chg"].iloc[0])                  # 2024-06-30 + 45d = 08-14 18:00 ET
    assert out["breadth_chg"].iloc[1] == pytest.approx(0.05)


# ── Lazy Prices ──────────────────────────────────────────────────────────────

def test_lazy_prices_asof():
    lang = pd.DataFrame({"ticker": ["AAA", "AAA"], "form": ["10-K", "10-K"],
                         "available_at": [et("2023-02-10 16:30"), et("2024-02-09 16:30")],
                         "similarity_prev": [None, 0.8], "similarity_yoy": [None, 0.8]})
    out = pf.lang_features(_grid(["2024-02-09", "2024-02-12"]), lang)
    assert np.isnan(out["lazy_sim_10k"].iloc[0]) and out["lazy_sim_10k"].iloc[1] == pytest.approx(0.8)


# ── universe ─────────────────────────────────────────────────────────────────

def test_pit_universe_uses_only_past_dollar_volume():
    dates = pd.bdate_range("2020-01-01", "2021-06-30")
    rows = []
    for s, vol in (("BIG", 1e7), ("MID", 1e6), ("LATE", 1e3)):
        for i, d in enumerate(dates):
            v = vol if not (s == "LATE" and d >= pd.Timestamp("2021-03-01")) else 1e9   # LATE spikes in March
            rows.append({"symbol": s, "date": d, "close": 10.0, "raw_close": 10.0, "volume": v})
    u = pf.pit_universe(pd.DataFrame(rows), top_n=2, lookback=21, min_history=252)
    feb = u[(u["date"] >= "2021-02-01") & (u["date"] < "2021-03-01")]
    assert set(feb["symbol"]) == {"BIG", "MID"}
    mar = u[(u["date"] >= "2021-03-01") & (u["date"] < "2021-04-01")]
    assert "LATE" not in set(mar["symbol"])                 # formed on Feb data
    apr = u[(u["date"] >= "2021-04-01") & (u["date"] < "2021-05-01")]
    assert "LATE" in set(apr["symbol"])
    assert u["date"].min() > dates[251]                     # needs a year of history


# ── backfill parsers ────────────────────────────────────────────────────────

def _zip(files: dict) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n, rows in files.items():
            z.writestr(n, "\n".join("\t".join(r) for r in rows) + "\n")
    return b.getvalue()


def test_parse_fsds_zip_keeps_standard_non_dimensional_facts(tmp_path):
    p = tmp_path / "q.zip"
    p.write_bytes(_zip({
        "sub.txt": [["adsh", "cik", "name", "sic", "form", "period", "fy", "fp", "filed", "accepted"],
                    ["A1", "320193", "APPLE INC", "3571", "10-Q", "20240331", "2024", "Q2", "20240503",
                     "2024-05-02 18:04:00.0"],
                    ["A2", "1", "X", "1000", "8-K", "20240331", "2024", "Q2", "20240503", "2024-05-02 18:04:00.0"]],
        "num.txt": [["adsh", "tag", "version", "ddate", "qtrs", "uom", "segments", "coreg", "value", "footnote"],
                    ["A1", "Assets", "us-gaap/2023", "20240331", "0", "USD", "", "", "100", ""],
                    ["A1", "Assets", "us-gaap/2023", "20240331", "0", "USD", "Segment=X;", "", "5", ""],
                    ["A1", "Assets", "0000320193-24-000069", "20240331", "0", "USD", "", "", "7", ""],
                    ["A1", "Foo", "us-gaap/2023", "20240331", "0", "USD", "", "", "7", ""],
                    ["A2", "Assets", "us-gaap/2023", "20240331", "0", "USD", "", "", "9", ""]]}))
    sub, num = bf.parse_fsds_zip(p)
    assert sub["adsh"].tolist() == ["A1"] and sub["cik"].iloc[0] == "0000320193"
    assert sub["available_at"].iloc[0] == et("2024-05-02 18:04")
    assert num["value"].tolist() == [100.0]


def test_parse_form345_flags_10b5_1_from_footnotes(tmp_path):
    p = tmp_path / "f.zip"
    p.write_bytes(_zip({
        "SUBMISSION.tsv": [["ACCESSION_NUMBER", "FILING_DATE", "DOCUMENT_TYPE", "ISSUERCIK", "ISSUERTRADINGSYMBOL",
                            "REMARKS"],
                           ["X1", "05-MAR-2012", "4", "1", "aaa", ""], ["X2", "05-MAR-2012", "4", "1", "aaa", ""],
                           ["X3", "05-MAR-2012", "3", "1", "aaa", ""]],
        "NONDERIV_TRANS.tsv": [["ACCESSION_NUMBER", "TRANS_DATE", "TRANS_CODE", "TRANS_SHARES", "TRANS_PRICEPERSHARE",
                                "TRANS_ACQUIRED_DISP_CD", "SHRS_OWND_FOLWNG_TRANS", "DIRECT_INDIRECT_OWNERSHIP"],
                               ["X1", "01-MAR-2012", "S", "10", "5", "D", "0", "D"],
                               ["X2", "01-MAR-2012", "P", "10", "5", "A", "10", "D"],
                               ["X3", "01-MAR-2012", "P", "10", "5", "A", "10", "D"]],
        "REPORTINGOWNER.tsv": [["ACCESSION_NUMBER", "RPTOWNERCIK", "RPTOWNER_RELATIONSHIP"],
                               ["X1", "9", "Officer"], ["X2", "8", "Director"]],
        "FOOTNOTES.tsv": [["ACCESSION_NUMBER", "FOOTNOTE_ID", "FOOTNOTE_TXT"],
                          ["X1", "F1", "Sold pursuant to a Rule 10b5-1 trading plan adopted 2011."]]}))
    df = bf.parse_form345_zip(p).set_index("accession")
    assert list(df.index) == ["X1", "X2"]                   # Form 3 dropped
    assert bool(df.loc["X1", "plan_10b5_1"]) and not bool(df.loc["X2", "plan_10b5_1"])
    assert df.loc["X2", "available_at"] == et("2012-03-05 18:00")


def test_parse_13f_counts_only_on_time_original_share_positions(tmp_path):
    p = tmp_path / "t.zip"
    p.write_bytes(_zip({
        "SUBMISSION.tsv": [["ACCESSION_NUMBER", "FILING_DATE", "SUBMISSIONTYPE", "CIK", "PERIODOFREPORT"],
                           ["B1", "10-MAY-2024", "13F-HR", "1", "31-MAR-2024"],
                           ["B2", "14-MAY-2024", "13F-HR", "2", "31-MAR-2024"],
                           ["B3", "20-JUN-2024", "13F-HR", "3", "31-MAR-2024"],      # late: excluded
                           ["B4", "11-MAY-2024", "13F-HR", "4", "31-MAR-2024"]],     # amendment
        "COVERPAGE.tsv": [["ACCESSION_NUMBER", "ISAMENDMENT"], ["B1", "N"], ["B2", "N"], ["B3", "N"], ["B4", "Y"]],
        "INFOTABLE.tsv": [["ACCESSION_NUMBER", "NAMEOFISSUER", "CUSIP", "SSHPRNAMT", "SSHPRNAMTTYPE", "PUTCALL"],
                          ["B1", "ACME CORP", "c1", "10", "SH", ""], ["B2", "ACME CORP", "c1", "5", "SH", ""],
                          ["B2", "ACME CORP", "c1", "5", "SH", "Put"], ["B3", "ACME CORP", "c1", "5", "SH", ""],
                          ["B4", "ACME CORP", "c1", "5", "SH", ""], ["B1", "OTHER", "c2", "1", "PRN", ""]]}))
    df = bf.parse_13f_zip(p).set_index("cusip")
    assert df.loc["C1", "holders"] == 2 and df.loc["C1", "shares"] == 15
    assert df.loc["C1", "available_at"] == et("2024-05-15 18:00")
    assert "C2" not in df.index


def test_unadjust_splits_restores_as_traded_close():
    df = pd.DataFrame({"close": [10.0, 10.0, 10.0, 10.0], "split": [0.0, 0.0, 4.0, 0.0]})
    assert bf.unadjust_splits(df).tolist() == [40.0, 40.0, 10.0, 10.0]


def test_store_manifest_resumes(tmp_path):
    from ml.pit_store import PitStore
    s = PitStore(tmp_path)
    w = s.write_parquet(pd.DataFrame({"a": [1]}), "fsds/num", "2020q1")
    assert not s.done("fsds", "2020q1")
    s.mark("fsds", "2020q1", status="done", files=[w["file"]])
    assert s.done("fsds", "2020q1")
    (tmp_path / w["file"]).unlink()
    assert not s.done("fsds", "2020q1")                     # file gone -> redo
