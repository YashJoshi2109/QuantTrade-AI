"""SEC "Official List of Section 13(f) Securities": securities that existed each quarter.

Source (read 2026-12-02):
https://www.sec.gov/rules-regulations/staff-guidance/official-list-section-13f-securities

What SEC publishes, by era:

* 2020q1 onward: a PDF and a fixed-width TXT per quarter.  File names are not
  regular (``13flist2026q2-txt.txt`` next to ``13flist2026q3.txt``), so URLs are read
  from the index page, never built.  TXT layout as documented on the page, 80
  characters per line: CUSIP 1-9, listed-option flag ``*`` 10, issuer name 11-40,
  description 41-67, status 68-70 (``*A*`` added, ``*D*`` deleted), column 80 a
  one-letter code the page calls unused (kept raw as ``misc_code``).
* 2004q1-2019q4: PDF only, generated from a database (text can be extracted).
  Every page has ``Run Date``, ``Year``/``Qtr`` and a column header; rows are
  ``CUSIP NO | ISSUER NAME | ISSUER DESCRIPTION | STATUS`` (ADDED / DELETED).
* 1996q1-2003q4: scanned paper with an OCR text layer (PDF producer "Paper
  Capture").  The OCR drops and corrupts CUSIPs, so these raise
  ``UnsupportedListFormat`` instead of producing rows.  1997q4 is not on the page.

Each listed option has its own row (description CALL / PUT) under a pseudo-CUSIP
that fails the check digit by construction; see ``cusip.cusip_quality``.

Point in time
-------------
A list describes a quarter but is published on another day.  The files carry no
publication date, the page shows none, and HTTP ``Last-Modified`` reflects site
migrations.  The only dated evidence inside a list is the PDF's ``Run Date`` (the day
SEC generated it; 13 days before to 14 days after quarter end in the lists sampled).  So:

    available_at = run_date + publication_lag_days            (basis run_date_plus_lag)
    available_at = quarter_end + fallback_lag_days            (basis quarter_end_plus_fallback)

The second form is used when no run date could be read or it is implausible
(outside 60 days before to 120 days after quarter end).  ``quarter_end`` and
``content_as_of`` (the 15th of the quarter's last month, per the list's own cover
sheet) are stored as descriptive columns only; no read API filters on them.

Licence: the list is a US government publication, but its cover sheet carries a
CUSIP Global Services notice ("No redistribution without permission").  Keep the
raw and parsed lists internal; the test fixtures use invented rows.
"""
from __future__ import annotations

import hashlib
import html as html_lib
import io
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import pandas as pd

from data.providers.base import SecurityListProvider
from data.providers.identifiers.cusip import classify_security, cusip_quality, normalize_cusip
from data.providers.identifiers.sec_download import SECDownloader

log = logging.getLogger(__name__)

INDEX_URL = "https://www.sec.gov/rules-regulations/staff-guidance/official-list-section-13f-securities"
SOURCE = "sec_13f_list"
FIRST_TEXT_PDF_QUARTER = "2004q1"       # older lists are scans
BASIS_RUN_DATE = "run_date_plus_lag"
BASIS_FALLBACK = "quarter_end_plus_fallback"

LIST_COLUMNS = [
    "cusip", "issuer_name", "description", "status", "has_listed_option", "misc_code",
    "security_class", "cusip_check", "is_mappable", "quarter", "quarter_end", "content_as_of",
    "run_date", "available_at", "available_at_basis", "source", "source_format", "source_url",
]

_STATUS_TXT = {"*A*": "ADDED", "*D*": "DELETED"}
_CUSIP_RE = re.compile(r"^[0-9A-Z*@#]{9}$")
_ORDINAL_RE = re.compile(r"(\d)(?:st|nd|rd|th)\s+quarter\s+(\d{4})", re.I)
_FILE_RE = re.compile(r"13flist(\d{4})q([1-4])(?:-txt)?\.(pdf|txt)$", re.I)
_RUN_DATE_RE = re.compile(r"Run\s+Date:\s*(\d{1,2}/\d{1,2}/\d{2,4})", re.I)
_YEAR_QTR_RE = re.compile(r"Year:\s*(\d{4})\s+Qtr:\s*([1-4])", re.I)


class UnsupportedListFormat(ValueError):
    """The quarter's list exists only in a form this parser does not read (scanned PDF)."""


class ListMismatch(ValueError):
    """A downloaded list says it is for a different quarter than the one requested."""


def raw_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def content_sha256(frame: pd.DataFrame) -> str:
    """Fingerprint of a parsed list's content (CUSIP, issuer name, description, status), independent
    of the file's bytes, line endings and row order. Two quarters with the same fingerprint carry
    the same list."""
    if frame is None or frame.empty:
        return raw_sha256(b"")
    cols = [frame[c].fillna("").astype(str) for c in ("cusip", "issuer_name", "description", "status")]
    lines = sorted("|".join(t) for t in zip(*cols))
    return raw_sha256("\n".join(lines).encode("utf-8"))


# ---------------------------------------------------------------------------
# quarters
# ---------------------------------------------------------------------------

def quarter_key(year: int, qtr: int) -> str:
    return f"{int(year)}q{int(qtr)}"


def parse_quarter(key: str) -> Tuple[int, int]:
    m = re.fullmatch(r"(\d{4})[qQ]([1-4])", str(key).strip())
    if not m:
        raise ValueError(f"not a quarter key (expected e.g. 2019q4): {key!r}")
    return int(m.group(1)), int(m.group(2))


def quarter_end(year: int, qtr: int) -> pd.Timestamp:
    return pd.Timestamp(year=year, month=3 * qtr, day=1) + pd.offsets.MonthEnd(0)


def content_as_of(year: int, qtr: int) -> pd.Timestamp:
    """The cover sheet says "current as of <last month of the quarter> 15"."""
    return pd.Timestamp(year=year, month=3 * qtr, day=15)


def list_available_at(q_end: pd.Timestamp, run_date: Optional[pd.Timestamp],
                      publication_lag_days: int, fallback_lag_days: int) -> Tuple[pd.Timestamp, str]:
    """First date a list may be used, and which rule produced it (module docstring)."""
    if run_date is not None and not pd.isna(run_date):
        run_date = pd.Timestamp(run_date).normalize()
        if q_end - pd.Timedelta(days=60) <= run_date <= q_end + pd.Timedelta(days=120):
            return run_date + pd.Timedelta(days=publication_lag_days), BASIS_RUN_DATE
    return q_end + pd.Timedelta(days=fallback_lag_days), BASIS_FALLBACK


# ---------------------------------------------------------------------------
# index page
# ---------------------------------------------------------------------------

@dataclass
class ListRef:
    quarter: str
    year: int
    qtr: int
    txt_url: Optional[str] = None
    pdf_url: Optional[str] = None


def parse_index(html: str, base: str = "https://www.sec.gov") -> Dict[str, ListRef]:
    """Quarter -> file URLs, from the links on the index page.

    The quarter comes from the file name; a link whose file name has none (the
    2004q1 list is ``13f-list.pdf``) takes it from the link text.  When two links
    claim the same quarter and type the first wins (the page has linked one
    quarter's PDF from two rows)."""
    refs: Dict[str, ListRef] = {}
    for href, text in re.findall(r'<a\b[^>]*?href="([^"]+)"[^>]*>(.*?)</a>', html, flags=re.S | re.I):
        path = href.split("?", 1)[0].split("#", 1)[0]
        m = _FILE_RE.search(path)
        if m:
            year, qtr, ext = int(m.group(1)), int(m.group(2)), m.group(3).lower()
        elif re.search(r"13f-?list[^/]*\.pdf$", path, re.I):
            label = html_lib.unescape(re.sub(r"<[^>]+>", " ", text))
            t = _ORDINAL_RE.search(label)
            if not t:
                continue
            year, qtr, ext = int(t.group(2)), int(t.group(1)), "pdf"
        else:
            continue
        url = href if href.startswith("http") else base + (href if href.startswith("/") else "/" + href)
        ref = refs.setdefault(quarter_key(year, qtr), ListRef(quarter_key(year, qtr), year, qtr))
        if ext == "txt" and ref.txt_url is None:
            ref.txt_url = url
        elif ext == "pdf" and ref.pdf_url is None:
            ref.pdf_url = url
    return dict(sorted(refs.items(), key=lambda kv: (kv[1].year, kv[1].qtr)))


# ---------------------------------------------------------------------------
# TXT (2020q1 onward)
# ---------------------------------------------------------------------------

def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def parse_txt(data: Union[bytes, str]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Rows of the fixed-width list plus counts of what was not a row."""
    text = data.decode("latin-1") if isinstance(data, bytes) else data
    rows: List[Dict[str, Any]] = []
    rejected = 0
    for raw in text.splitlines():
        if not raw.strip():
            continue
        line = raw.rstrip("\r\n").ljust(80)
        cusip = line[0:9].upper()
        if not _CUSIP_RE.match(cusip):
            rejected += 1
            continue
        rows.append({
            "cusip": cusip,
            "has_listed_option": line[9] == "*",
            "issuer_name": _clean(line[10:40]),
            "description": _clean(line[40:67]),
            "status": _STATUS_TXT.get(line[67:70], ""),
            "misc_code": line[79].strip(),
        })
    return rows, {"n_rows": len(rows), "n_rejected_lines": rejected}


# ---------------------------------------------------------------------------
# PDF (2004q1-2019q4)
# ---------------------------------------------------------------------------

def _lines(words: List[Dict[str, Any]], tol: float = 3.0) -> List[List[Dict[str, Any]]]:
    """Group extracted words into visual lines (same baseline within ``tol`` points)."""
    out: List[List[Dict[str, Any]]] = []
    top = None
    for w in sorted(words, key=lambda w: (w["top"], w["x0"])):
        if top is None or w["top"] - top > tol:
            out.append([])
            top = w["top"]
        out[-1].append(w)
    return [sorted(line, key=lambda w: w["x0"]) for line in out]


def _columns(line: List[Dict[str, Any]]) -> Optional[Tuple[float, float, float]]:
    """x of the name, description and status columns from a header line."""
    texts = [w["text"].upper() for w in line]
    if "CUSIP" not in texts or "STATUS" not in texts or texts.count("ISSUER") < 2:
        return None
    issuer = [w["x0"] for w in line if w["text"].upper() == "ISSUER"]
    status = [w["x0"] for w in line if w["text"].upper() == "STATUS"]
    return issuer[0], issuer[1], status[0]


def rows_from_words(words: List[Dict[str, Any]], columns: Optional[Tuple[float, float, float]] = None,
                    slack: float = 3.0) -> Tuple[List[Dict[str, Any]], Optional[Tuple[float, float, float]]]:
    """Rows of one PDF page from its words (dicts with ``text``, ``x0``, ``top``).

    Words are assigned to a column by x position against the page's own header, so
    a description that starts with a digit or a name with many words cannot shift
    columns.  Returns the rows and the columns in force (carried to a page whose
    header was not found)."""
    rows: List[Dict[str, Any]] = []
    for line in _lines(words):
        header = _columns(line)
        if header is not None:
            columns = header
            continue
        if columns is None:
            continue
        name_x, desc_x, status_x = columns
        left = [w["text"] for w in line if w["x0"] < name_x - slack]
        if not left:
            continue
        has_option = "*" in left
        cusip = "".join(t for t in left if t != "*").upper()
        if not _CUSIP_RE.match(cusip):
            continue
        name = " ".join(w["text"] for w in line if name_x - slack <= w["x0"] < desc_x - slack)
        desc = " ".join(w["text"] for w in line if desc_x - slack <= w["x0"] < status_x - slack)
        tail = " ".join(w["text"] for w in line if w["x0"] >= status_x - slack).upper()
        status = tail if tail in ("ADDED", "DELETED") else ""
        if tail and not status:               # a long description running into the status column
            desc = f"{desc} {tail}"
        rows.append({"cusip": cusip, "has_listed_option": has_option, "issuer_name": _clean(name),
                     "description": _clean(desc), "status": status, "misc_code": ""})
    return rows, columns


def _run_info(page_text: str) -> Dict[str, Any]:
    info: Dict[str, Any] = {}
    m = _RUN_DATE_RE.search(page_text)
    if m:
        info["run_date"] = pd.to_datetime(m.group(1), format="%m/%d/%Y", errors="coerce")
    m = _YEAR_QTR_RE.search(page_text)
    if m:
        info["year"], info["qtr"] = int(m.group(1)), int(m.group(2))
    return info


def parse_pdf(source: Union[bytes, str, Path], max_pages: Optional[int] = None,
              rows: bool = True) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Rows and run information (``run_date``, ``year``, ``qtr``) of a text PDF list.

    ``rows=False`` with a small ``max_pages`` reads only the run information.
    Raises ``UnsupportedListFormat`` for a scanned list."""
    import pdfplumber

    handle = io.BytesIO(source) if isinstance(source, bytes) else str(source)
    out: List[Dict[str, Any]] = []
    meta: Dict[str, Any] = {"n_pages": 0}
    with pdfplumber.open(handle) as pdf:
        producer = str((pdf.metadata or {}).get("Producer") or "")
        if "paper capture" in producer.lower():
            raise UnsupportedListFormat(f"scanned list (PDF producer {producer!r}): OCR text is not parsed")
        columns = None
        for i, page in enumerate(pdf.pages):
            if max_pages is not None and i >= max_pages:
                break
            words = page.extract_words(x_tolerance=1.5, y_tolerance=2)
            meta["n_pages"] += 1
            if "run_date" not in meta or "year" not in meta:
                found = _run_info(" ".join(w["text"] for line in _lines(words) for w in line))
                for k, v in found.items():
                    meta.setdefault(k, v)
            if rows:
                page_rows, columns = rows_from_words(words, columns)
                out.extend(page_rows)
            page.close()
    meta["n_rows"] = len(out)
    return out, meta


# ---------------------------------------------------------------------------
# provider
# ---------------------------------------------------------------------------

def build_frame(rows: List[Dict[str, Any]], *, year: int, qtr: int, run_date: Optional[pd.Timestamp],
                source_format: str, source_url: str, publication_lag_days: int,
                fallback_lag_days: int) -> pd.DataFrame:
    """Parsed rows -> the provider's frame, with class, CUSIP check and PIT columns."""
    q_end = quarter_end(year, qtr)
    available_at, basis = list_available_at(q_end, run_date, publication_lag_days, fallback_lag_days)
    df = pd.DataFrame(rows, columns=["cusip", "issuer_name", "description", "status",
                                     "has_listed_option", "misc_code"])
    df["cusip"] = df["cusip"].map(normalize_cusip)
    df["has_listed_option"] = df["has_listed_option"].astype(bool)
    df["security_class"] = [classify_security(d, c, n) for d, c, n in
                            zip(df["description"], df["cusip"], df["issuer_name"])]
    quality = [cusip_quality(c, k) for c, k in zip(df["cusip"], df["security_class"])]
    df["cusip_check"] = [q[0] for q in quality]
    df["is_mappable"] = [q[1] for q in quality]
    df["quarter"] = quarter_key(year, qtr)
    df["quarter_end"] = q_end
    df["content_as_of"] = content_as_of(year, qtr)
    df["run_date"] = pd.Timestamp(run_date).normalize() if run_date is not None and not pd.isna(run_date) else pd.NaT
    df["run_date"] = pd.to_datetime(df["run_date"])
    df["available_at"] = available_at
    df["available_at_basis"] = basis
    df["source"] = SOURCE
    df["source_format"] = source_format
    df["source_url"] = source_url
    return df[LIST_COLUMNS]


class SEC13FListProvider(SecurityListProvider):
    """Download (once), cache and parse the quarterly official 13(f) lists."""

    name = SOURCE

    def __init__(
        self,
        user_agent: str = "",
        raw_dir: Optional[str] = None,
        max_retries: int = 5,
        timeout: float = 60.0,
        publication_lag_days: int = 7,
        fallback_lag_days: int = 30,
        index_ttl_hours: float = 24.0,
        run_date_from_pdf: bool = True,
        downloader: Optional[SECDownloader] = None,
    ) -> None:
        self.downloader = downloader or SECDownloader(user_agent, raw_dir, max_retries=max_retries, timeout=timeout)
        self.publication_lag_days = publication_lag_days
        self.fallback_lag_days = fallback_lag_days
        self.index_ttl_hours = index_ttl_hours
        self.run_date_from_pdf = run_date_from_pdf
        self._refs: Optional[Dict[str, ListRef]] = None

    # -- index ----------------------------------------------------------------
    def refs(self) -> Dict[str, ListRef]:
        if self._refs is None:
            page = self.downloader.get(INDEX_URL, cache_name="index.html", ttl_h=self.index_ttl_hours)
            self._refs = parse_index(page.decode("utf-8", errors="replace"))
            if not self._refs:
                raise ValueError("no 13(f) list links found on the SEC index page (layout changed?)")
        return self._refs

    def list_periods(self) -> List[str]:
        return list(self.refs())

    def supported_periods(self) -> List[str]:
        """Quarters with a machine-readable list (2004q1 onward)."""
        first = parse_quarter(FIRST_TEXT_PDF_QUARTER)
        return [k for k, r in self.refs().items() if (r.year, r.qtr) >= first]

    # -- one quarter ----------------------------------------------------------
    def _raw(self, ref: ListRef, ext: str) -> bytes:
        """The quarter's raw file, cached as ``13flist<quarter>.<ext>`` whatever SEC named it."""
        url = ref.txt_url if ext == "txt" else ref.pdf_url
        return self.downloader.get(url, cache_name=f"13flist{ref.quarter}.{ext}")

    def _pdf_run_date(self, ref: ListRef) -> Optional[pd.Timestamp]:
        """Run date printed in the quarter's PDF, when that PDF is for this quarter."""
        if not ref.pdf_url:
            return None
        try:
            _, meta = parse_pdf(self._raw(ref, "pdf"), max_pages=6, rows=False)
        except Exception as e:  # noqa: BLE001 - a missing run date only moves available_at later
            log.warning("sec_13f_list %s: no run date from PDF (%s)", ref.quarter, e)
            return None
        if (meta.get("year"), meta.get("qtr")) != (ref.year, ref.qtr):
            log.warning("sec_13f_list %s: linked PDF is for %s q%s; its run date is ignored",
                        ref.quarter, meta.get("year"), meta.get("qtr"))
            return None
        return meta.get("run_date")

    def ref(self, period: str) -> ListRef:
        year, qtr = parse_quarter(period)
        ref = self.refs().get(quarter_key(year, qtr))
        if ref is None:
            raise KeyError(f"SEC publishes no 13(f) list for {period}")
        return ref

    def txt_raw(self, period: str) -> Optional[bytes]:
        """The quarter's raw TXT (cached), or None when SEC links no TXT for it."""
        ref = self.ref(period)
        return self._raw(ref, "txt") if ref.txt_url else None

    def fetch_list(self, period: str, source_format: Optional[str] = None) -> pd.DataFrame:
        """One quarter's list (``LIST_COLUMNS``).  Raises KeyError for a quarter SEC does
        not list, ``UnsupportedListFormat`` for a scanned one.

        ``source_format="pdf"`` reads the quarter's PDF even when a TXT exists (the fallback
        when the TXT is another quarter's file, see ``SecurityListIngestion``). That path is
        strict: the PDF must name its own Year/Qtr in the run header and yield rows, else
        ``ListMismatch`` / ``UnsupportedListFormat``; nothing is assumed about a layout the
        parser does not recognise."""
        year, qtr = parse_quarter(period)
        ref = self.ref(period)
        common = dict(year=year, qtr=qtr, publication_lag_days=self.publication_lag_days,
                      fallback_lag_days=self.fallback_lag_days)
        if source_format == "pdf":
            if not ref.pdf_url:
                raise UnsupportedListFormat(f"{period}: SEC links no PDF for this quarter")
            rows, meta = parse_pdf(self._raw(ref, "pdf"))
            if "year" not in meta:
                raise UnsupportedListFormat(f"{ref.pdf_url}: no 'Year: Qtr:' run header was read; the quarter "
                                            "the PDF is for cannot be confirmed")
            if (meta["year"], meta["qtr"]) != (year, qtr):
                raise ListMismatch(f"{ref.pdf_url} is the list for {meta['year']}q{meta['qtr']}, not {period}")
            if not rows:
                raise UnsupportedListFormat(f"{ref.pdf_url}: no row was read (column header not recognised)")
            return build_frame(rows, run_date=meta.get("run_date"), source_format="pdf",
                               source_url=ref.pdf_url, **common)
        if ref.txt_url:
            rows, _ = parse_txt(self._raw(ref, "txt"))
            run_date = self._pdf_run_date(ref) if self.run_date_from_pdf else None
            return build_frame(rows, run_date=run_date, source_format="txt", source_url=ref.txt_url, **common)
        if not ref.pdf_url:
            raise KeyError(f"SEC lists {period} without a file")
        if (year, qtr) < parse_quarter(FIRST_TEXT_PDF_QUARTER):
            raise UnsupportedListFormat(f"{period}: lists before {FIRST_TEXT_PDF_QUARTER} are scanned paper")
        rows, meta = parse_pdf(self._raw(ref, "pdf"))
        if "year" in meta and (meta["year"], meta["qtr"]) != (year, qtr):
            raise ListMismatch(f"{ref.pdf_url} is the list for {meta['year']}q{meta['qtr']}, not {period}")
        return build_frame(rows, run_date=meta.get("run_date"), source_format="pdf",
                           source_url=ref.pdf_url, **common)
