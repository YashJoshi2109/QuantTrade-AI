"""Delisting and deregistration notices from the EDGAR quarterly form index.

Sources (read 2026-12-02):

* https://www.sec.gov/rules-regulations/exchange-delistings : since 2006-04-24
  exchanges file delistings on EDGAR as Form 25-NSE; issuers file Form 25.  Each
  25-NSE is indexed twice, once under the exchange and once under the issuer.
* ``https://www.sec.gov/Archives/edgar/full-index/<year>/QTR<n>/form.gz`` : every
  filing of the quarter by form type (form, company, CIK, date filed, file name).

A 25-NSE document names the exchange, the issuer (CIK, name, file number), the
class of security in free text and the rule provision.  It has no CUSIP and no
ticker, so these records are keyed by issuer CIK.

Point in time: ``available_at`` = filing date + 1 day (the index has no acceptance
time; the repo's EDGAR provider treats a date-only filing the same way).

Rows are evidence of a filing.  What it means for a security's status is for the
consumer to decide.
"""
from __future__ import annotations

import gzip
import re
from typing import Iterable, List, Optional, Union

import pandas as pd

from data.providers.identifiers.sec_download import SECDownloader

SOURCE = "edgar_form_index"
DELISTING_FORMS = ("25", "25/A", "25-NSE", "25-NSE/A")
DEREGISTRATION_FORMS = ("15-12B", "15-12G", "15-15D", "15F-12B", "15F-12G", "15F-15D")
FORM_COLUMNS = ["form", "company_name", "cik", "date_filed", "accession", "file_name", "role", "filer_cik",
                "available_at", "source"]
_ROW_RE = re.compile(r"^(?P<form>\S.*?)\s{2,}(?P<name>\S.*?)\s{2,}(?P<cik>\d+)\s+(?P<date>\d{4}-\d{2}-\d{2})\s+"
                     r"(?P<file>edgar/\S+)\s*$")


def form_index_url(year: int, qtr: int) -> str:
    return f"https://www.sec.gov/Archives/edgar/full-index/{int(year)}/QTR{int(qtr)}/form.gz"


def parse_form_index(data: Union[bytes, str], forms: Iterable[str] = DELISTING_FORMS) -> pd.DataFrame:
    """Rows of ``form.idx`` (plain or gzip) for the given form types (``FORM_COLUMNS``).

    ``role`` is ``filer`` for the row indexed under the entity that submitted the
    filing (its CIK is the accession number's prefix) when the same accession is
    also indexed under another entity, else ``issuer``."""
    if isinstance(data, bytes):
        if data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
        data = data.decode("latin-1")
    wanted = set(forms)
    rows: List[dict] = []
    for line in data.splitlines():
        head = line.split("  ", 1)[0].strip()
        if head not in wanted:
            continue
        m = _ROW_RE.match(line)
        if not m:
            continue
        file_name = m.group("file")
        rows.append({"form": m.group("form").strip(), "company_name": m.group("name").strip(),
                     "cik": m.group("cik").zfill(10), "date_filed": m.group("date"),
                     "accession": file_name.rsplit("/", 1)[-1].replace(".txt", ""), "file_name": file_name})
    df = pd.DataFrame(rows, columns=["form", "company_name", "cik", "date_filed", "accession", "file_name"])
    df["date_filed"] = pd.to_datetime(df["date_filed"], errors="coerce")
    prefix = df["accession"].str[:10]
    multi = df.groupby("accession")["cik"].transform("nunique") > 1
    df["role"] = "issuer"
    df.loc[multi & (df["cik"] == prefix), "role"] = "filer"
    filer = df[df["role"] == "filer"].drop_duplicates("accession").set_index("accession")["cik"]
    df["filer_cik"] = df["accession"].map(filer).fillna("")
    df["available_at"] = df["date_filed"] + pd.Timedelta(days=1)
    df["source"] = SOURCE
    return df[FORM_COLUMNS]


class SECDelistingNoticeProvider:
    name = SOURCE

    def __init__(self, user_agent: str = "", raw_dir: Optional[str] = None,
                 forms: Iterable[str] = DELISTING_FORMS + DEREGISTRATION_FORMS,
                 downloader: Optional[SECDownloader] = None) -> None:
        self.downloader = downloader or SECDownloader(user_agent, raw_dir)
        self.forms = tuple(forms)

    def fetch_quarter(self, year: int, qtr: int, complete: bool = True) -> pd.DataFrame:
        """Notices filed in one calendar quarter.  ``complete=False`` (the quarter is
        still open) re-reads the index after 24 hours instead of caching it for good."""
        raw = self.downloader.get(form_index_url(year, qtr), cache_name=f"form_{year}q{qtr}.gz",
                                  ttl_h=None if complete else 24.0)
        return parse_form_index(raw, self.forms)
