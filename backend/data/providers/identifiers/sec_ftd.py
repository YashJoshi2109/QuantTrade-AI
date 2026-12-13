"""SEC fails-to-deliver files as dated CUSIP <-> ticker observations.

Source (read 2026-12-02):
https://www.sec.gov/data-research/sec-markets-data/fails-deliver-data

Each file lists, per settlement date, every equity security with a fails balance
at NSCC: ``SETTLEMENT DATE|CUSIP|SYMBOL|QUANTITY (FAILS)|DESCRIPTION|PRICE``
(pipe-delimited, Latin-1, two trailer lines).  A row shows that a CUSIP carried a
ticker on a date, which OpenFIGI cannot say about the past.  Coverage is partial
by design: a security appears only on days it had fails (before 2008-09-16 only
with at least 10,000 shares failing).

Files: ``cnsfails<YYYYMM><a|b>.zip`` (half months, from July 2009) and
``cnsp_sec_fails_<YYYY>q<N>.zip`` (one file per month inside, February 2004 to
June 2009).  Directories differ by year, so URLs are read from the page.

Point in time: the page says the first half of a month is available at the end of
that month and the second half at about the 15th of the next month.  The
quarterly archives are a later release: the files inside ``cnsp_sec_fails_2004q4``
are dated 2008-03-14.  So

    available_at = max(scheduled date, newest file date inside the zip) + lag_days

where the scheduled date is the month end (``a``), the 15th of the next month
(``b``) or the quarter end (archives).  The basis is recorded per row.

This module emits observations only.  It keeps no ticker history and assigns no
identity.
"""
from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import pandas as pd

from data.providers.identifiers.cusip import normalize_cusip, validate_cusip
from data.providers.identifiers.sec_download import SECDownloader

PAGE_URL = "https://www.sec.gov/data-research/sec-markets-data/fails-deliver-data"
SOURCE = "sec_ftd"
# The page links a few re-uploaded files with a "_0" suffix (cnsfails201910a_0.zip and
# cnsfails202308b_0.zip on 2026-12-11); without it those half months look unpublished.
_HALF_RE = re.compile(r"cnsfails(\d{4})(\d{2})([ab])(?:_\d+)?\.zip$", re.I)
_QTR_RE = re.compile(r"cnsp_sec_fails_(\d{4})q([1-4])(?:_\d+)?\.zip$", re.I)

SYMBOL_COLUMNS = ["cusip", "symbol", "description", "first_settlement_date", "last_settlement_date", "n_days",
                  "cusip_check", "file_key", "available_at", "available_at_basis", "source"]


@dataclass
class FtdRef:
    key: str            # 201001a | 2004q4
    url: str
    scheduled: pd.Timestamp


def parse_ftd_index(html: str, base: str = "https://www.sec.gov") -> Dict[str, FtdRef]:
    refs: Dict[str, FtdRef] = {}
    for href in re.findall(r'href="([^"]+\.zip)"', html, flags=re.I):
        url = href if href.startswith("http") else base + href
        m = _HALF_RE.search(href)
        if m:
            year, month, half = int(m.group(1)), int(m.group(2)), m.group(3).lower()
            month_end = pd.Timestamp(year=year, month=month, day=1) + pd.offsets.MonthEnd(0)
            scheduled = month_end if half == "a" else month_end + pd.Timedelta(days=15)
            refs.setdefault(f"{year}{month:02d}{half}", FtdRef(f"{year}{month:02d}{half}", url, scheduled))
            continue
        m = _QTR_RE.search(href)
        if m:
            year, qtr = int(m.group(1)), int(m.group(2))
            scheduled = pd.Timestamp(year=year, month=3 * qtr, day=1) + pd.offsets.MonthEnd(0)
            refs.setdefault(f"{year}q{qtr}", FtdRef(f"{year}q{qtr}", url, scheduled))
    return dict(sorted(refs.items(), key=lambda kv: kv[1].scheduled))


def parse_ftd_zip(data: bytes) -> Tuple[pd.DataFrame, Optional[pd.Timestamp]]:
    """All rows of the text files in one zip, and the newest file date inside it."""
    frames: List[pd.DataFrame] = []
    newest: Optional[pd.Timestamp] = None
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            stamp = pd.Timestamp(*info.date_time[:3])
            newest = stamp if newest is None or stamp > newest else newest
            rows = []
            # Some 2015 files carry NUL bytes inside fields; PostgreSQL text cannot hold them.
            for line in z.read(info).decode("latin-1").replace("\x00", "").splitlines():
                p = line.split("|")
                if len(p) < 6 or not p[0].isdigit():
                    continue                      # header, trailer or blank
                rows.append((p[0], p[1], p[2], p[3], "|".join(p[4:-1]), p[-1]))
            frames.append(pd.DataFrame(rows, columns=["settlement_date", "cusip", "symbol", "quantity",
                                                      "description", "price"]))
    df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(
        columns=["settlement_date", "cusip", "symbol", "quantity", "description", "price"])
    df["settlement_date"] = pd.to_datetime(df["settlement_date"], format="%Y%m%d", errors="coerce")
    df["cusip"] = df["cusip"].map(normalize_cusip)
    df["symbol"] = df["symbol"].str.strip().str.upper()
    df["description"] = df["description"].str.strip()
    df["quantity"] = pd.to_numeric(df["quantity"], errors="coerce")
    df["price"] = pd.to_numeric(df["price"], errors="coerce")      # "." when NSCC had no price
    return df.dropna(subset=["settlement_date"]).reset_index(drop=True), newest


def symbol_observations(rows: pd.DataFrame, ref: FtdRef, newest_file_date: Optional[pd.Timestamp],
                        lag_days: int = 5) -> pd.DataFrame:
    """One row per (CUSIP, symbol) in a file (``SYMBOL_COLUMNS``)."""
    base, basis = ref.scheduled, "page_schedule_plus_lag"
    if newest_file_date is not None and newest_file_date > base:
        base, basis = newest_file_date, "zip_file_date_plus_lag"
    if rows.empty:
        return pd.DataFrame(columns=SYMBOL_COLUMNS)
    out = (rows.sort_values("settlement_date")
               .groupby(["cusip", "symbol"], as_index=False)
               .agg(description=("description", "last"), first_settlement_date=("settlement_date", "min"),
                    last_settlement_date=("settlement_date", "max"), n_days=("settlement_date", "nunique")))
    out["cusip_check"] = out["cusip"].map(validate_cusip)
    out["file_key"] = ref.key
    out["available_at"] = base.normalize() + pd.Timedelta(days=lag_days)
    out["available_at_basis"] = basis
    out["source"] = SOURCE
    return out[SYMBOL_COLUMNS]


class SECFailsToDeliverProvider:
    name = SOURCE

    def __init__(self, user_agent: str = "", raw_dir: Optional[str] = None, lag_days: int = 5,
                 index_ttl_hours: float = 24.0, downloader: Optional[SECDownloader] = None) -> None:
        self.downloader = downloader or SECDownloader(user_agent, raw_dir)
        self.lag_days = lag_days
        self.index_ttl_hours = index_ttl_hours
        self._refs: Optional[Dict[str, FtdRef]] = None

    def refs(self) -> Dict[str, FtdRef]:
        if self._refs is None:
            page = self.downloader.get(PAGE_URL, cache_name="index.html", ttl_h=self.index_ttl_hours)
            self._refs = parse_ftd_index(page.decode("utf-8", errors="replace"))
        return self._refs

    def list_periods(self) -> List[str]:
        return list(self.refs())

    def fetch_symbols(self, key: str) -> pd.DataFrame:
        ref = self.refs()[key]
        rows, newest = parse_ftd_zip(self.downloader.get(ref.url, cache_name=f"{key}.zip"))
        return symbol_observations(rows, ref, newest, self.lag_days)
