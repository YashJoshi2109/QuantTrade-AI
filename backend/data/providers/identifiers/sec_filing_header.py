"""EDGAR filing headers: the SIC code an issuer carried when a filing was accepted.

Why the header and not the submissions API. ``data.sec.gov/submissions/CIK*.json``
has a top-level ``sic`` field, but it is the issuer's CURRENT code: a company
that moved from "computer peripheral equipment" to "prepackaged software" shows
the new code for every year. Using it for 2018 is look-ahead.

The header EDGAR writes for each accepted filing records the filer's assigned
SIC at that time, next to the acceptance time. That pair is point in time: the
code is what EDGAR said about the issuer on that day, public from the
acceptance time. A header is never rewritten after acceptance.

Two layouts carry the same facts and both are parsed:

* the tagged header (``<accession>.hdr.sgml`` in the filing directory)::

      <ACCEPTANCE-DATETIME>20240201163012
      <TYPE>10-K
      <FILING-DATE>20240201
      <FILER>
      <COMPANY-DATA>
      <CONFORMED-NAME>EXAMPLE CORP
      <CIK>0000000000
      <ASSIGNED-SIC>7372

* the readable header at the top of the full submission text (``<accession>.txt``)::

      <ACCEPTANCE-DATETIME>20240201163012
      CONFORMED SUBMISSION TYPE:	10-K
      FILED AS OF DATE:		20240201
      FILER:
      	COMPANY DATA:
      		COMPANY CONFORMED NAME:			EXAMPLE CORP
      		CENTRAL INDEX KEY:			0000000000
      		STANDARD INDUSTRIAL CLASSIFICATION:	SERVICES-PREPACKAGED SOFTWARE [7372]

Checked on 2026-12-11 against real downloads: 13 ``.hdr.sgml`` headers (10-K,
10-Q, 8-K from 2016 to 2026, one with eight co-registrant filers) and two full
submission ``.txt`` files parse with SIC, filing date and acceptance time; tests
stay offline with hand-written headers. ``ACCEPTANCE-DATETIME`` is US/Eastern
wall time. The submissions API's ``acceptanceDateTime`` is UTC ("Z") and is
converted to Eastern when it fills a missing header time.

A header can name several companies (co-registrants, a subject company and a
filer). Each company block is returned; the caller picks the block of the CIK
it asked about.

The submissions JSON is still used, as an INDEX only: which accessions an
issuer filed, of which form, on which date. Its ``sic`` field is never read.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

HEADER_SOURCE = "edgar_filing_header"

# Forms whose header is read for the SIC history: annual and quarterly reports
# (domestic, small-business and transition variants) and foreign annual reports.
DEFAULT_SECTOR_FORMS: Tuple[str, ...] = ("10-K", "10-K405", "10-KSB", "10-KT", "10-Q", "10-QSB", "10-QT",
                                         "20-F", "40-F")


@dataclass(frozen=True)
class HeaderCompany:
    role: str                   # filer | subject_company | filed_by | ...
    cik: str                    # 10 digits
    name: str
    sic: str                    # 4 digits, or "" when the block has none
    sic_label: str = ""


@dataclass(frozen=True)
class FilingHeader:
    accession: str
    form: str
    filed: Optional[date]
    accepted_et: Optional[datetime]     # naive US/Eastern wall time
    companies: Tuple[HeaderCompany, ...]
    problems: Tuple[str, ...] = ()

    def company(self, cik: str) -> Optional[HeaderCompany]:
        want = str(cik).strip().zfill(10)
        return next((c for c in self.companies if c.cik == want), None)


def _ymd(text: str) -> Optional[date]:
    m = re.match(r"^\s*(\d{4})(\d{2})(\d{2})", text or "")
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _acceptance(text: str) -> Optional[datetime]:
    m = re.match(r"^\s*(\d{14})", text or "")
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
    except ValueError:
        return None


_ROLE_TAGS = {"FILER": "filer", "SUBJECT-COMPANY": "subject_company", "FILED-BY": "filed_by",
              "REPORTING-OWNER": "reporting_owner", "ISSUER": "issuer"}
_ROLE_WORDS = {"FILER": "filer", "SUBJECT COMPANY": "subject_company", "FILED BY": "filed_by",
               "REPORTING-OWNER": "reporting_owner", "REPORTING OWNER": "reporting_owner", "ISSUER": "issuer"}
_SIC_WORDS = re.compile(r"^(.*?)\s*\[(\d{3,4})\]\s*$")


def _sic(value: str) -> Tuple[str, str]:
    """(4-digit code, label) from ``7372`` or ``SERVICES-PREPACKAGED SOFTWARE [7372]``; ("", "") if absent."""
    v = (value or "").strip()
    if not v:
        return "", ""
    m = _SIC_WORDS.match(v)
    if m:
        return m.group(2).zfill(4), m.group(1).strip()
    if v.isdigit() and len(v) <= 4:
        return v.zfill(4), ""
    return "", v


def parse_filing_header(raw: bytes | str, *, accession: str = "") -> FilingHeader:
    """Either header layout -> ``FilingHeader``. Never guesses: a field it cannot read is
    left empty and named in ``problems``."""
    text = raw.decode("latin-1", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
    end = text.find("</SEC-HEADER>")
    if end >= 0:
        text = text[:end]
    problems: List[str] = []
    accepted = form = acc = ""
    filed: Optional[date] = None
    companies: List[HeaderCompany] = []
    cur: Optional[Dict[str, str]] = None

    def close() -> None:
        nonlocal cur
        if cur is not None and cur.get("cik"):
            sic, label = _sic(cur.get("sic", ""))
            companies.append(HeaderCompany(cur["role"], cur["cik"].strip().zfill(10), cur.get("name", "").strip(),
                                           sic, label))
        cur = None

    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        tag = re.match(r"^<([A-Z0-9-]+)>(.*)$", s)
        if tag:
            name, value = tag.group(1), tag.group(2).strip()
            if name == "ACCEPTANCE-DATETIME":
                accepted = value
            elif name == "TYPE" and not form:
                form = value
            elif name == "FILING-DATE":
                filed = _ymd(value)
            elif name == "ACCESSION-NUMBER":
                acc = value
            elif name in _ROLE_TAGS:
                close()
                cur = {"role": _ROLE_TAGS[name]}
            elif cur is not None and name == "CONFORMED-NAME":
                cur["name"] = value
            elif cur is not None and name == "CIK":
                cur["cik"] = value
            elif cur is not None and name == "ASSIGNED-SIC":
                cur["sic"] = value
            continue
        kv = re.match(r"^([A-Z][A-Z0-9 .,()/-]*?):\s*(.*)$", s)
        if not kv:
            continue
        key, value = kv.group(1).strip(), kv.group(2).strip()
        if key in _ROLE_WORDS and not value:
            close()
            cur = {"role": _ROLE_WORDS[key]}
        elif key == "ACCESSION NUMBER":
            acc = value
        elif key == "CONFORMED SUBMISSION TYPE":
            form = value
        elif key == "FILED AS OF DATE":
            filed = _ymd(value)
        elif cur is not None and key == "COMPANY CONFORMED NAME":
            cur["name"] = value
        elif cur is not None and key == "CENTRAL INDEX KEY":
            cur["cik"] = value
        elif cur is not None and key == "STANDARD INDUSTRIAL CLASSIFICATION":
            cur["sic"] = value
    close()

    accepted_et = _acceptance(accepted)
    if accepted and accepted_et is None:
        problems.append(f"acceptance_datetime_unreadable:{accepted[:20]}")
    elif not accepted:
        problems.append("no_acceptance_datetime")
    if filed is None:
        problems.append("no_filing_date")
    if not companies:
        problems.append("no_company_block")
    acc = acc or accession
    if accession and acc != accession:
        problems.append(f"accession_mismatch:{acc}")
    return FilingHeader(accession=accession or acc, form=form, filed=filed, accepted_et=accepted_et,
                        companies=tuple(companies), problems=tuple(problems))


# ---------------------------------------------------------------------------
# The submissions JSON as an index of filings
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FilingIndexRow:
    cik: str
    accession: str
    form: str
    filed: date
    accepted_et: Optional[datetime]


@dataclass
class SubmissionsIndex:
    cik: str
    rows: List[FilingIndexRow] = field(default_factory=list)
    extra_files: List[Dict[str, Any]] = field(default_factory=list)   # {name, filingFrom, filingTo}


def _columns_to_rows(cik: str, block: Dict[str, Any]) -> List[FilingIndexRow]:
    acc = block.get("accessionNumber") or []
    forms = block.get("form") or []
    dates = block.get("filingDate") or []
    accepted = block.get("acceptanceDateTime") or [""] * len(acc)
    out: List[FilingIndexRow] = []
    for a, f, d, t in zip(acc, forms, dates, accepted):
        try:
            filed = date.fromisoformat(str(d)[:10])
        except ValueError:
            continue
        out.append(FilingIndexRow(cik, str(a), str(f), filed, _index_acceptance_et(t)))
    return out


_EASTERN = ZoneInfo("America/New_York")


def _index_acceptance_et(value: Any) -> Optional[datetime]:
    """The submissions JSON's ``acceptanceDateTime`` as naive US/Eastern wall time.

    The JSON writes it in UTC with a "Z" suffix, unlike the header's Eastern
    ``ACCEPTANCE-DATETIME``. Checked on real filings: the 10-K header of accession
    0000320193-19-000119 says ``20191030181236`` (18:12:36 EDT) and the JSON says
    ``2019-10-30T22:12:36.000Z``. A value without "Z" is taken as Eastern already."""
    raw = str(value or "").strip()
    if not raw:
        return None
    utc = raw.endswith("Z")
    raw = re.sub(r"(\.\d+)?Z$", "", raw)
    try:
        ts = datetime.fromisoformat(raw)
    except ValueError:
        return _acceptance(raw)
    if utc:
        ts = ts.replace(tzinfo=timezone.utc).astimezone(_EASTERN).replace(tzinfo=None)
    return ts


def parse_submissions_index(raw: bytes | str | Dict[str, Any], cik: str) -> SubmissionsIndex:
    """``CIK##########.json`` -> the filings it lists (``filings.recent``) and the names of
    the older pages (``filings.files``). Current-only fields (``sic``, ``tickers``) are ignored."""
    data = raw if isinstance(raw, dict) else json.loads(raw)
    cik = str(cik).zfill(10)
    filings = data.get("filings") or {}
    idx = SubmissionsIndex(cik, _columns_to_rows(cik, filings.get("recent") or {}))
    idx.extra_files = [dict(f) for f in (filings.get("files") or []) if isinstance(f, dict) and f.get("name")]
    return idx


def parse_submissions_page(raw: bytes | str | Dict[str, Any], cik: str) -> List[FilingIndexRow]:
    """An older page (``CIK##########-submissions-001.json``): the same columns at the top level."""
    data = raw if isinstance(raw, dict) else json.loads(raw)
    return _columns_to_rows(str(cik).zfill(10), data)


def page_overlaps(page: Dict[str, Any], start: date, end: date) -> bool:
    """Whether an older page may hold filings in [start, end]; unknown bounds count as overlapping."""
    try:
        lo = date.fromisoformat(str(page.get("filingFrom"))[:10])
        hi = date.fromisoformat(str(page.get("filingTo"))[:10])
    except ValueError:
        return True
    return lo <= end and hi >= start


def select_filings(rows: Iterable[FilingIndexRow], forms: Sequence[str], start: date, end: date) -> List[FilingIndexRow]:
    """Filings of the wanted forms (amendments included: their header carries the SIC as of
    their own acceptance) with a filing date in [start, end], oldest first, one per accession."""
    wanted = {f.upper() for f in forms}
    seen: Dict[str, FilingIndexRow] = {}
    for r in rows:
        base = r.form.upper().removesuffix("/A")
        if base in wanted and start <= r.filed <= end and r.accession not in seen:
            seen[r.accession] = r
    return sorted(seen.values(), key=lambda r: (r.filed, r.accession))


def submissions_url(cik: str) -> str:
    return f"https://data.sec.gov/submissions/CIK{str(cik).zfill(10)}.json"


def submissions_page_url(name: str) -> str:
    return f"https://data.sec.gov/submissions/{name}"


def header_url(cik: str, accession: str) -> str:
    return (f"https://www.sec.gov/Archives/edgar/data/{int(str(cik))}/{accession.replace('-', '')}/"
            f"{accession}.hdr.sgml")


__all__ = ["DEFAULT_SECTOR_FORMS", "FilingHeader", "FilingIndexRow", "HEADER_SOURCE", "HeaderCompany",
           "SubmissionsIndex", "header_url", "page_overlaps", "parse_filing_header", "parse_submissions_index",
           "parse_submissions_page", "select_filings", "submissions_page_url", "submissions_url"]
