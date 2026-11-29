"""Backfill the offline point-in-time research store (``ml.pit_store``).

Never writes to the production database. Every SEC request goes through
``app.services.public_data.http.LiveFetcher``: declared User-Agent
(``EDGAR_USER_AGENT`` setting), the shared ~8 req/s EDGAR throttle with
back-off on 403/429/503, and a disk cache. Each source period is one unit of
work recorded in ``manifest.json``; re-running skips finished units, so an
interrupted backfill resumes where it stopped.

    cd backend
    python -m ml.pit_backfill fsds   --start 2009q1 --end 2026q1      # Financial Statement Data Sets
    python -m ml.pit_backfill form4  --start 2009q1 --end 2026q1      # Insider Transactions Data Sets
    python -m ml.pit_backfill f13    --start 2013q2 --end 2026q1      # Form 13F data sets (per CUSIP)
    python -m ml.pit_backfill prices --max-tickers 4000               # daily OHLCV (yfinance)
    python -m ml.pit_backfill lang   --tickers-file top.txt           # 10-K/10-Q similarity (EDGAR docs)
    python -m ml.pit_backfill status                                  # sizes / rows / time per dataset
    python -m ml.pit_backfill push   --sub fsds                       # mirror to s3://$ML_S3_BUCKET/pit-store/

Options common to all: ``--root`` (store directory), ``--keep-raw`` (keep the
downloaded ZIPs; default deletes each once parsed), ``--force``.

Measured on a 10-core laptop, 2026-11 (see docs/ML_PIT_FEATURES.md for the
full table): FSDS 2009q1-2026q1 = 69 ZIPs, 5.6 GB download, 10 min, 237 MB parquet;
insider data sets 0.74 GB, 2 min, 104 MB; 13F 3.1 GB, 7 min, 21 MB; prices 7,184 tickers, 13 min.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import re
import sys
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable, Optional, Sequence

import numpy as np
import pandas as pd

from ml.pit_store import PitStore

logger = logging.getLogger("ml.pit_backfill")

FSDS_BASE = "https://www.sec.gov/files/dera/data/financial-statement-data-sets"
F345_BASE = "https://www.sec.gov/files/structureddata/data/insider-transactions-data-sets"
FSDS_FORMS = {"10-K", "10-K/A", "10-Q", "10-Q/A", "10-KT", "10-KT/A", "10-QT", "10-QT/A",
              "20-F", "20-F/A", "40-F", "40-F/A"}
# Tags the PIT feature builder reads (``ml.pit_features.TAGS``) plus a few spares.
FSDS_TAGS = {
    # income statement (flows)
    "NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic",
    "IncomeLossFromContinuingOperations",
    "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
    "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueGoodsNet",
    "CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold", "CostOfServices",
    "GrossProfit", "OperatingIncomeLoss",
    "EarningsPerShareDiluted", "EarningsPerShareBasic", "EarningsPerShareBasicAndDiluted",
    "WeightedAverageNumberOfDilutedSharesOutstanding", "WeightedAverageNumberOfSharesOutstandingBasic",
    # cash flow (flows)
    "NetCashProvidedByUsedInOperatingActivities",
    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
    "PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
    "DepreciationDepletionAndAmortization",
    # balance sheet (instants)
    "Assets", "AssetsCurrent", "Liabilities", "LiabilitiesCurrent",
    "StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    "CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    "LongTermDebt", "LongTermDebtNoncurrent", "LongTermDebtCurrent", "DebtCurrent", "ShortTermBorrowings",
    "CommonStockSharesOutstanding", "EntityCommonStockSharesOutstanding",
    "PreferredStockValue",
}
STD_TAXONOMIES = ("us-gaap", "dei", "ifrs-full")


# ── fetcher ──────────────────────────────────────────────────────────────────

def make_fetcher(store: PitStore, max_bytes: int = 2 * 1024 ** 3):
    """SEC fair-access fetcher writing its download cache under ``<root>/raw``."""
    from app.services.public_data import http
    http.MAX_BYTES = max(http.MAX_BYTES, max_bytes)       # bulk ZIPs are larger than API responses
    return http.LiveFetcher(cache_dir=store.raw_dir, timeout=300.0)


def quarters(start: str, end: str) -> list[str]:
    y, q = int(start[:4]), int(start[-1])
    ey, eq = int(end[:4]), int(end[-1])
    out = []
    while (y, q) <= (ey, eq):
        out.append(f"{y}q{q}")
        y, q = (y + 1, 1) if q == 4 else (y, q + 1)
    return out


def _tsv(z: zipfile.ZipFile, name: str, usecols=None, chunksize: Optional[int] = None):
    return pd.read_csv(z.open(name), sep="\t", dtype=str, quoting=csv.QUOTE_NONE, usecols=usecols,
                       keep_default_na=False, na_values=[], encoding="utf-8", encoding_errors="replace",
                       on_bad_lines="skip", chunksize=chunksize, low_memory=False)


def et_series_to_utc(s: pd.Series) -> pd.Series:
    """'2019-08-01 16:05:00.0' (US Eastern) -> tz-aware UTC timestamps."""
    t = pd.to_datetime(s.str.slice(0, 19), errors="coerce", format="mixed")
    return t.dt.tz_localize("America/New_York", ambiguous="NaT", nonexistent="shift_forward").dt.tz_convert("UTC")


def date_eod_et(d: pd.Series) -> pd.Series:
    """A date with no time -> 18:00 US Eastern that day (after the close), as UTC."""
    t = pd.to_datetime(d, errors="coerce").dt.normalize() + pd.Timedelta(hours=18)
    return t.dt.tz_localize("America/New_York", ambiguous="NaT", nonexistent="shift_forward").dt.tz_convert("UTC")


# ── FSDS ─────────────────────────────────────────────────────────────────────

def parse_fsds_zip(path: str | Path, tags: set[str] = FSDS_TAGS) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(submissions, facts) from one FSDS quarterly ZIP. Facts: standard
    taxonomy tags in ``tags``, no segments / co-registrant, 10-K/10-Q/20-F/40-F."""
    with zipfile.ZipFile(path) as z:
        sub = _tsv(z, "sub.txt", usecols=lambda c: c in {"adsh", "cik", "name", "sic", "countryba", "form",
                                                        "period", "fy", "fp", "filed", "accepted", "prevrpt",
                                                        "afs", "fye"})
        sub = sub[sub["form"].isin(FSDS_FORMS)].copy()
        if sub.empty:
            return sub, pd.DataFrame()
        sub["cik"] = sub["cik"].str.zfill(10)
        sub["available_at"] = et_series_to_utc(sub["accepted"])
        sub["filed"] = pd.to_datetime(sub["filed"], format="%Y%m%d", errors="coerce")
        sub["period"] = pd.to_datetime(sub["period"], format="%Y%m%d", errors="coerce")
        sub["fy"] = pd.to_numeric(sub["fy"], errors="coerce").astype("Int16")
        sub["sic"] = pd.to_numeric(sub["sic"], errors="coerce").astype("Int16")
        sub = sub.dropna(subset=["available_at"]).drop(columns=["accepted"])
        keep = set(sub["adsh"])
        parts = []
        for ch in _tsv(z, "num.txt", chunksize=2_000_000):
            ch = ch[ch["tag"].isin(tags) & ch["adsh"].isin(keep)]
            if "segments" in ch.columns:
                ch = ch[ch["segments"] == ""]
            if "coreg" in ch.columns:
                ch = ch[ch["coreg"] == ""]
            tax = ch["version"].str.split("/", n=1).str[0]
            ch = ch[tax.isin(STD_TAXONOMIES)]
            if ch.empty:
                continue
            parts.append(pd.DataFrame({
                "adsh": ch["adsh"].to_numpy(), "tag": ch["tag"].to_numpy(),
                "ddate": pd.to_datetime(ch["ddate"], format="%Y%m%d", errors="coerce").to_numpy(),
                "qtrs": pd.to_numeric(ch["qtrs"], errors="coerce").astype("Int16").to_numpy(),
                "uom": ch["uom"].str.slice(0, 16).to_numpy(),
                "value": pd.to_numeric(ch["value"], errors="coerce").to_numpy(),
            }))
    num = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(
        columns=["adsh", "tag", "ddate", "qtrs", "uom", "value"])
    num = num.dropna(subset=["ddate", "value"])
    num = num.merge(sub[["adsh", "cik", "form", "available_at"]], on="adsh", how="inner")
    return sub.reset_index(drop=True), num.reset_index(drop=True)


def backfill_fsds(store: PitStore, qs: Sequence[str], *, keep_raw: bool = False, force: bool = False,
                  fetcher=None) -> list[dict]:
    fetcher = fetcher or make_fetcher(store)
    out = []
    for key in qs:
        if not force and store.done("fsds", key):
            continue
        t0 = time.time()
        url = f"{FSDS_BASE}/{key}.zip"
        try:
            path = fetcher.download(url, ttl_h=None)
        except Exception as e:                       # a quarter not yet published, or SEC refused
            store.mark("fsds", key, status="error", error=str(e)[:300], url=url)
            logger.warning("fsds %s: %s", key, e)
            continue
        zbytes = Path(path).stat().st_size
        sub, num = parse_fsds_zip(path)
        a = store.write_parquet(sub, "fsds/sub", key)
        b = store.write_parquet(num, "fsds/num", key)
        if not keep_raw:
            fetcher.release(path)
        info = dict(status="done", url=url, zip_bytes=zbytes, seconds=round(time.time() - t0, 1),
                    files=[a["file"], b["file"]], rows=b["rows"], submissions=a["rows"],
                    bytes=a["bytes"] + b["bytes"], sha256=b["sha256"])
        store.mark("fsds", key, **info)
        out.append({"key": key, **info})
        logger.info("fsds %s: %d subs, %d facts, %.0fs", key, a["rows"], b["rows"], info["seconds"])
    return out


# ── Insider Transactions Data Sets (Form 3/4/5) ─────────────────────────────

PLAN_RE = re.compile(r"10b5-?1", re.I)


def parse_form345_zip(path: str | Path) -> pd.DataFrame:
    """Non-derivative transactions from Form 4 / 4/A with issuer, owner, plan flag.

    ``plan_10b5_1`` = the AFF10B5ONE checkbox (since 2023-04) OR any footnote /
    remark of that filing mentioning Rule 10b5-1 (before 2023 the only signal).
    ``available_at`` = filing date 18:00 ET (the data set has no acceptance time).
    """
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        sub = _tsv(z, "SUBMISSION.tsv")
        sub = sub[sub["DOCUMENT_TYPE"].isin(["4", "4/A"])]
        tx = _tsv(z, "NONDERIV_TRANS.tsv", usecols=lambda c: c in {
            "ACCESSION_NUMBER", "TRANS_DATE", "TRANS_CODE", "TRANS_SHARES", "TRANS_PRICEPERSHARE",
            "TRANS_ACQUIRED_DISP_CD", "SHRS_OWND_FOLWNG_TRANS", "DIRECT_INDIRECT_OWNERSHIP"})
        own = _tsv(z, "REPORTINGOWNER.tsv", usecols=lambda c: c in {
            "ACCESSION_NUMBER", "RPTOWNERCIK", "RPTOWNER_RELATIONSHIP"})
        plan_acc: set[str] = set()
        if "FOOTNOTES.tsv" in names:
            fn = _tsv(z, "FOOTNOTES.tsv", usecols=["ACCESSION_NUMBER", "FOOTNOTE_TXT"])
            plan_acc = set(fn.loc[fn["FOOTNOTE_TXT"].str.contains(PLAN_RE, na=False), "ACCESSION_NUMBER"])
    if "REMARKS" in sub.columns:
        plan_acc |= set(sub.loc[sub["REMARKS"].str.contains(PLAN_RE, na=False), "ACCESSION_NUMBER"])
    aff = sub["AFF10B5ONE"].isin(["1", "true", "True"]) if "AFF10B5ONE" in sub.columns else False
    sub = sub.assign(plan_10b5_1=aff | sub["ACCESSION_NUMBER"].isin(plan_acc))
    own = own.groupby("ACCESSION_NUMBER").agg(owner_cik=("RPTOWNERCIK", "first"),
                                              relationship=("RPTOWNER_RELATIONSHIP", "first")).reset_index()
    df = tx.merge(sub[["ACCESSION_NUMBER", "FILING_DATE", "DOCUMENT_TYPE", "ISSUERCIK", "ISSUERTRADINGSYMBOL",
                       "plan_10b5_1"]], on="ACCESSION_NUMBER", how="inner").merge(own, on="ACCESSION_NUMBER", how="left")
    filed = pd.to_datetime(df["FILING_DATE"], format="%d-%b-%Y", errors="coerce")
    return pd.DataFrame({
        "accession": df["ACCESSION_NUMBER"], "form": df["DOCUMENT_TYPE"],
        "issuer_cik": df["ISSUERCIK"].str.zfill(10), "issuer_symbol": df["ISSUERTRADINGSYMBOL"].str.upper().str.strip(),
        "owner_cik": df["owner_cik"].fillna("").str.zfill(10), "relationship": df["relationship"].fillna(""),
        "filed": filed, "available_at": date_eod_et(filed),
        "tx_date": pd.to_datetime(df["TRANS_DATE"], format="%d-%b-%Y", errors="coerce"),
        "code": df["TRANS_CODE"].str.strip(), "ad": df["TRANS_ACQUIRED_DISP_CD"].str.strip(),
        "shares": pd.to_numeric(df["TRANS_SHARES"], errors="coerce"),
        "price": pd.to_numeric(df["TRANS_PRICEPERSHARE"], errors="coerce"),
        "shares_after": pd.to_numeric(df["SHRS_OWND_FOLWNG_TRANS"], errors="coerce"),
        "plan_10b5_1": df["plan_10b5_1"].astype(bool),
    }).dropna(subset=["filed"]).reset_index(drop=True)


def backfill_form4(store: PitStore, qs: Sequence[str], *, keep_raw: bool = False, force: bool = False,
                   fetcher=None) -> list[dict]:
    fetcher = fetcher or make_fetcher(store)
    out = []
    for key in qs:
        if not force and store.done("form4", key):
            continue
        t0 = time.time()
        url = f"{F345_BASE}/{key}_form345.zip"
        try:
            path = fetcher.download(url, ttl_h=None)
        except Exception as e:
            store.mark("form4", key, status="error", error=str(e)[:300], url=url)
            logger.warning("form4 %s: %s", key, e)
            continue
        zbytes = Path(path).stat().st_size
        df = parse_form345_zip(path)
        a = store.write_parquet(df, "form4", key)
        if not keep_raw:
            fetcher.release(path)
        info = dict(status="done", url=url, zip_bytes=zbytes, seconds=round(time.time() - t0, 1),
                    files=[a["file"]], rows=a["rows"], bytes=a["bytes"], sha256=a["sha256"])
        store.mark("form4", key, **info)
        out.append({"key": key, **info})
        logger.info("form4 %s: %d rows, %.0fs", key, a["rows"], info["seconds"])
    return out


# ── Form 13F data sets (aggregated per CUSIP) ───────────────────────────────

F13_PAGE = "https://www.sec.gov/data-research/sec-markets-data/form-13f-data-sets"
F13_LAG_DAYS = 45


def list_13f_datasets(fetcher) -> list[dict]:
    html = fetcher.get(F13_PAGE, ttl_h=24, accept="text/html").decode("utf-8", errors="replace")
    out, seen = [], set()
    for href, key in re.findall(r'href="([^"]*?([0-9a-z]+(?:-[0-9a-z]+)?)_form13f\.zip)"', html):
        if key in seen:
            continue
        seen.add(key)
        out.append({"key": key, "url": href if href.startswith("http") else f"https://www.sec.gov{href}"})
    return out


def parse_13f_zip(path: str | Path, lag_days: int = F13_LAG_DAYS) -> pd.DataFrame:
    """Per CUSIP for the window's main report period: number of distinct 13F-HR
    filers holding it (shares, no options), total shares, modal issuer name.

    Point in time: only original 13F-HR reports filed within ``lag_days`` of
    the period end are counted, and ``available_at`` = period end + lag_days
    (18:00 ET) -- the filing deadline, by which every counted report was public.
    """
    with zipfile.ZipFile(path) as z:
        names = {n.rsplit("/", 1)[-1].upper(): n for n in z.namelist()}   # newer ZIPs nest a folder
        sub = _tsv(z, names["SUBMISSION.TSV"])
        cov = _tsv(z, names["COVERPAGE.TSV"], usecols=lambda c: c in {"ACCESSION_NUMBER", "ISAMENDMENT"})
        sub = sub[sub["SUBMISSIONTYPE"] == "13F-HR"].merge(cov, on="ACCESSION_NUMBER", how="left")
        sub = sub[sub["ISAMENDMENT"].fillna("N").str.upper() != "Y"]
        sub["period"] = pd.to_datetime(sub["PERIODOFREPORT"], format="%d-%b-%Y", errors="coerce")
        sub["filed"] = pd.to_datetime(sub["FILING_DATE"], format="%d-%b-%Y", errors="coerce")
        if sub.empty or sub["period"].isna().all():
            return pd.DataFrame()
        period = sub["period"].mode().iloc[0]
        sub = sub[(sub["period"] == period) & (sub["filed"] <= period + pd.Timedelta(days=lag_days))]
        sub = sub.sort_values(["CIK", "filed", "ACCESSION_NUMBER"]).drop_duplicates("CIK", keep="last")
        acc = dict(zip(sub["ACCESSION_NUMBER"], sub["CIK"]))
        parts = []
        for ch in _tsv(z, names["INFOTABLE.TSV"], usecols=lambda c: c in {
                "ACCESSION_NUMBER", "NAMEOFISSUER", "CUSIP", "SSHPRNAMT", "SSHPRNAMTTYPE", "PUTCALL"},
                chunksize=2_000_000):
            ch = ch[ch["ACCESSION_NUMBER"].isin(acc.keys()) & (ch["SSHPRNAMTTYPE"] == "SH") & (ch["PUTCALL"] == "")]
            parts.append(pd.DataFrame({"cik": ch["ACCESSION_NUMBER"].map(acc), "cusip": ch["CUSIP"].str.upper(),
                                       "name": ch["NAMEOFISSUER"].str.upper(),
                                       "shares": pd.to_numeric(ch["SSHPRNAMT"], errors="coerce")}))
    pos = pd.concat(parts, ignore_index=True)
    n_filers = int(pos["cik"].nunique())
    agg = pos.groupby("cusip").agg(holders=("cik", "nunique"), shares=("shares", "sum"),
                                   name=("name", lambda s: s.mode().iloc[0] if len(s) else "")).reset_index()
    agg["period"] = period
    agg["n_filers"] = n_filers
    agg["available_at"] = date_eod_et(pd.Series([period + pd.Timedelta(days=lag_days)] * len(agg)))
    return agg


def backfill_13f(store: PitStore, start: str, end: str, *, keep_raw: bool = False, force: bool = False,
                 fetcher=None) -> list[dict]:
    fetcher = fetcher or make_fetcher(store)
    lo, hi = quarters(start, start)[0], quarters(end, end)[0]
    out = []
    for ds in list_13f_datasets(fetcher):
        key = ds["key"]
        y = re.search(r"(\d{4})", key)
        if y:      # keys are '2014q1' or '01jun2024-31aug2024'
            yr = int(y.group(1))
            if yr < int(lo[:4]) or yr > int(hi[:4]) + 1:
                continue
        if not force and store.done("f13", key):
            continue
        t0 = time.time()
        try:
            path = fetcher.download(ds["url"], ttl_h=None)
        except Exception as e:
            store.mark("f13", key, status="error", error=str(e)[:300], url=ds["url"])
            continue
        zbytes = Path(path).stat().st_size
        df = parse_13f_zip(path)
        a = store.write_parquet(df, "f13", key)
        if not keep_raw:
            fetcher.release(path)
        info = dict(status="done", url=ds["url"], zip_bytes=zbytes, seconds=round(time.time() - t0, 1),
                    files=[a["file"]], rows=a["rows"], bytes=a["bytes"], sha256=a["sha256"],
                    period=str(df["period"].iloc[0].date()) if len(df) else None)
        store.mark("f13", key, **info)
        out.append({"key": key, **info})
        logger.info("f13 %s: %d cusips, %.0fs", key, a["rows"], info["seconds"])
    return out


# ── Prices (yfinance; delisted names are not available there) ──────────────

TICKERS_EXCHANGE_URL = "https://www.sec.gov/files/company_tickers_exchange.json"


def sec_listed_tickers(fetcher, exchanges=("NYSE", "Nasdaq", "NYSE American", "NYSE Arca", "Cboe BZX")) -> pd.DataFrame:
    raw = json.loads(fetcher.get(TICKERS_EXCHANGE_URL, ttl_h=24, accept="application/json"))
    df = pd.DataFrame(raw["data"], columns=raw["fields"])
    df["cik"] = df["cik"].astype(str).str.zfill(10)
    df["ticker"] = df["ticker"].astype(str).str.upper()
    df = df[df["exchange"].isin(exchanges)]
    # common shares only: drop warrants / units / rights / preferred-style suffixes
    df = df[~df["ticker"].str.contains(r"[-.](?:W|WS|U|UN|R|RT|P[A-Z]?)$|\^", regex=True)]
    return df.drop_duplicates("ticker").reset_index(drop=True)


def unadjust_splits(df: pd.DataFrame) -> pd.Series:
    """Split-adjusted close -> as-traded close (needed for market cap = price x
    shares reported in the filing of that time)."""
    split = df["split"].replace(0, 1.0).fillna(1.0)
    fut = split[::-1].cumprod()[::-1].shift(-1).fillna(1.0)    # product of splits strictly after t
    return df["close"] * fut


def backfill_prices(store: PitStore, tickers: Sequence[str], *, start: str = "2009-01-01",
                    batch: int = 80, force: bool = False, pause_s: float = 2.0) -> dict:
    import yfinance as yf
    todo = [t for t in tickers if force or not store.done("prices", t)]
    got = miss = 0
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        yt = [t.replace(".", "-") for t in chunk]
        try:
            raw = yf.download(yt, start=start, auto_adjust=False, actions=True, group_by="ticker",
                              threads=True, progress=False)
        except Exception as e:
            logger.warning("prices batch %d failed: %s", i, e)
            time.sleep(10)
            continue
        for t, y in zip(chunk, yt):
            try:
                d = raw[y] if isinstance(raw.columns, pd.MultiIndex) else raw
            except KeyError:
                d = None
            if d is None or d.dropna(how="all").empty:
                store.mark("prices", t, status="missing")
                miss += 1
                continue
            d = d.dropna(subset=["Close"]).reset_index()
            df = pd.DataFrame({"date": pd.to_datetime(d["Date"]).dt.tz_localize(None).dt.normalize(),
                               "open": d["Open"], "high": d["High"], "low": d["Low"], "close": d["Close"],
                               "adj_close": d["Adj Close"], "volume": d["Volume"],
                               "split": d.get("Stock Splits", pd.Series(0.0, index=d.index)).astype(float)})
            df["raw_close"] = unadjust_splits(df)
            a = store.write_parquet(df, "prices", t)
            store.mark("prices", t, status="done", files=[a["file"]], rows=a["rows"], bytes=a["bytes"],
                       first=str(df["date"].min().date()), last=str(df["date"].max().date()))
            got += 1
        logger.info("prices %d/%d (ok=%d missing=%d)", i + len(chunk), len(todo), got, miss)
        time.sleep(pause_s)
    return {"requested": len(todo), "ok": got, "missing": miss}


# ── Lazy Prices: 10-K / 10-Q text similarity ────────────────────────────────

def _html_to_text(b: bytes) -> str:
    s = b.decode("utf-8", errors="replace")
    s = re.sub(r"(?is)<(script|style|ix:header).*?</\1>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = re.sub(r"&#?\w+;", " ", s)
    return re.sub(r"\s+", " ", s)


def _get_uncached(fetcher, url: str) -> bytes:
    req = getattr(fetcher, "_request", None)
    if req is None:                                   # FixtureFetcher in tests
        return fetcher.get(url, ttl_h=0, accept="text/html")
    fetcher._guard()
    return req(url, "GET", None, "text/html", stream=False).content


def filing_index(fetcher, cik: str, forms=("10-K", "10-Q")) -> pd.DataFrame:
    """Every 10-K / 10-Q of a CIK from the EDGAR submissions JSON (recent + older pages)."""
    base = "https://data.sec.gov/submissions"
    first = json.loads(fetcher.get(f"{base}/CIK{cik}.json", ttl_h=24 * 7, accept="application/json"))
    blocks = [first.get("filings", {}).get("recent", {})]
    for f in first.get("filings", {}).get("files", []):
        blocks.append(json.loads(fetcher.get(f"{base}/{f['name']}", ttl_h=24 * 30, accept="application/json")))
    rows = []
    for b in blocks:
        n = len(b.get("accessionNumber", []))
        for i in range(n):
            if b["form"][i] in forms:
                rows.append({"accession": b["accessionNumber"][i], "form": b["form"][i],
                             "filed": b["filingDate"][i], "accepted": (b.get("acceptanceDateTime") or [""] * n)[i],
                             "doc": b["primaryDocument"][i]})
    return pd.DataFrame(rows)


def lazy_prices_ticker(fetcher, ticker: str, cik: str, since: str = "2009-01-01",
                       forms: Sequence[str] = ("10-K", "10-Q")) -> pd.DataFrame:
    """Cosine similarity (``filing_language.tf_vector``/``cosine``) of each 10-K/10-Q
    with the previous filing of the same form (``similarity_prev``) and, for 10-Qs,
    with the 10-Q of the same fiscal quarter a year earlier, i.e. three 10-Qs back
    (``similarity_yoy``; for 10-Ks it equals ``similarity_prev``). Documents are not kept."""
    from app.services.public_data.filing_language import cosine, tf_vector
    from app.services.public_data.sec_common import iso_utc
    idx = filing_index(fetcher, cik, tuple(forms))
    if idx.empty:
        return idx
    idx = idx[idx["filed"] >= since].sort_values(["form", "filed"])
    out = []
    for form, g in idx.groupby("form"):
        prev = None
        hist: list = []
        back = 3 if form == "10-Q" else 1
        for r in g.itertuples():
            url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{r.accession.replace('-', '')}/{r.doc}"
            try:
                # not cached: ~20k documents would be several GB; the similarity row is what is kept
                vec = tf_vector(_html_to_text(_get_uncached(fetcher, url)))
            except Exception as e:
                logger.info("lang %s %s: %s", ticker, r.accession, e)
                continue
            acc = iso_utc(r.accepted)
            out.append({"ticker": ticker, "cik": cik, "accession": r.accession, "form": form,
                        "filed": pd.Timestamp(r.filed),
                        "available_at": pd.Timestamp(acc) if acc else date_eod_et(pd.Series([r.filed])).iloc[0],
                        "words": int(sum(vec.values())),
                        "similarity_prev": cosine(vec, prev) if prev is not None else None,
                        "similarity_yoy": cosine(vec, hist[-back]) if len(hist) >= back else None})
            prev = vec
            hist = (hist + [vec])[-3:]
    return pd.DataFrame(out)


def backfill_lang(store: PitStore, pairs: Sequence[tuple[str, str]], *, force: bool = False, fetcher=None,
                  forms: Sequence[str] = ("10-K", "10-Q"), workers: int = 1) -> dict:
    """``workers`` tickers in parallel; every request still passes the one
    process-wide EDGAR throttle, so the request rate stays <= 1 / MIN_INTERVAL_S."""
    from concurrent.futures import ThreadPoolExecutor
    fetcher = fetcher or make_fetcher(store)
    todo = [(t, c) for t, c in pairs if force or not store.done("lang", t)]

    def one(tc) -> bool:
        t, cik = tc
        t0 = time.time()
        try:
            df = lazy_prices_ticker(fetcher, t, cik, forms=forms)
        except Exception as e:
            store.mark("lang", t, status="error", error=str(e)[:300])
            return False
        a = store.write_parquet(df, "lang", t)
        store.mark("lang", t, status="done", files=[a["file"]], rows=a["rows"], bytes=a["bytes"],
                   seconds=round(time.time() - t0, 1))
        return True

    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        ok = sum(ex.map(one, todo))
    return {"done": ok, "requested": len(todo)}


# ── status / CLI ─────────────────────────────────────────────────────────────

def status(store: PitStore) -> dict:
    m = store.manifest()
    agg: dict = {}
    for k, v in m.items():
        ds = k.rsplit("/", 1)[0]
        a = agg.setdefault(ds, {"units": 0, "done": 0, "errors": 0, "missing": 0, "rows": 0, "parquet_bytes": 0,
                                "zip_bytes": 0, "seconds": 0.0})
        a["units"] += 1
        a["done"] += v.get("status") == "done"
        a["errors"] += v.get("status") == "error"
        a["missing"] += v.get("status") == "missing"
        a["rows"] += int(v.get("rows") or 0)
        a["parquet_bytes"] += int(v.get("bytes") or 0)
        a["zip_bytes"] += int(v.get("zip_bytes") or 0)
        a["seconds"] += float(v.get("seconds") or 0)
    return agg


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Backfill the offline PIT research store (never the prod DB)")
    ap.add_argument("cmd", choices=["fsds", "form4", "f13", "prices", "lang", "status", "push"])
    ap.add_argument("--root")
    ap.add_argument("--start", default="2009q1")
    ap.add_argument("--end", default="2026q1")
    ap.add_argument("--keep-raw", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--max-tickers", type=int, default=0)
    ap.add_argument("--tickers-file")
    ap.add_argument("--sub", default="")
    ap.add_argument("--forms", default="10-K,10-Q", help="lang: forms to compare (comma list)")
    ap.add_argument("--workers", type=int, default=1, help="lang: tickers in parallel (shared SEC throttle)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    store = PitStore(a.root)
    if a.cmd == "fsds":
        backfill_fsds(store, quarters(a.start, a.end), keep_raw=a.keep_raw, force=a.force)
    elif a.cmd == "form4":
        backfill_form4(store, quarters(a.start, a.end), keep_raw=a.keep_raw, force=a.force)
    elif a.cmd == "f13":
        backfill_13f(store, a.start, a.end, keep_raw=a.keep_raw, force=a.force)
    elif a.cmd == "prices":
        f = make_fetcher(store)
        if a.tickers_file:
            tick = [x.strip().upper() for x in Path(a.tickers_file).read_text().split() if x.strip()]
        else:
            tick = sec_listed_tickers(f)["ticker"].tolist()
        tick = sorted(set(tick) | {"SPY"})
        if a.max_tickers:
            tick = tick[: a.max_tickers]
        print(json.dumps(backfill_prices(store, tick, force=a.force)))
    elif a.cmd == "lang":
        f = make_fetcher(store)
        lst = sec_listed_tickers(f).set_index("ticker")["cik"]
        tick = [x.strip().upper() for x in Path(a.tickers_file).read_text().split() if x.strip()]
        print(json.dumps(backfill_lang(store, [(t, lst[t]) for t in tick if t in lst.index], force=a.force,
                                       forms=tuple(a.forms.split(",")), workers=a.workers)))
    elif a.cmd == "status":
        print(json.dumps(status(store), indent=2))
    elif a.cmd == "push":
        print(f"uploaded {len(store.push(a.sub))} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
