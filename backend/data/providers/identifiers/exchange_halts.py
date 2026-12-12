"""Trading halts and listing snapshots published by the exchanges, as plain dated evidence.

What was read (re-read 2026-12-04 with 9 requests; the rows below are verified unless
marked) and what it showed:

    source                                          format      history                       notes
    nasdaqtrader.com/rss.aspx?feed=tradehalts       RSS 2.0     ``&haltdate=MMDDYYYY`` gave   symbols of several venues (``Mkt``
                                                                2008-09-15 (5 items),         Q, N, A, P, Z, C); LULD pauses
                                                                2015-08-24 (1,279 items),     included (``LUDP``, ``M``). The
                                                                2024-03-14 (37 items)         undated feed repeats a halt as it
                                                                                              is updated (165 items, 55 halts)
                                                                                              and keeps old unresumed halts
    nyse.com/api/trade-halts/current/download       CSV         today only                    halts across US venues
    nyse.com/api/trade-halts/historical/download    CSV         2024-03-14 gave rows,         a halt appears twice (without and
      ?haltDateFrom=YYYY-MM-DD&haltDateTo=...                   2015-08-24 gave none          with its resume time)
    nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt  pipe      none: today's snapshot        5,605 rows; Financial Status
    nasdaqtrader.com/dynamic/SymDir/otherlisted.txt   pipe      ("File Creation Time" row)    letters N, D, E, H seen (their
                                                                                              meanings were not read here);
                                                                                              7,714 rows with an exchange letter

Checks on 2026-12-04: Nasdaq feed for 2026-12-03 gave 50 halts; for 2024-03-14
37 (the NYSE download for the same day 38, the same halts plus one); NYSE
download for 2020-03-09 gave 522. The financial-status letters are defined on
nasdaqtrader.com/trader.aspx?id=symboldirdefs (D deficient, E delinquent, Q
bankrupt, N normal, G/H/J/K combinations); halt codes on ?id=tradehaltcodes.

Not read, so not claimed: the sites' terms of use (both feeds are published
without a login; the Nasdaq feed carries "Copyright ... All rights reserved";
the halt-code page links no terms), the first date each history holds (the
Nasdaq feed answered for 2008-09-15; the NYSE download had nothing for
2015-08-24), whether a published item is ever revised, and the time zone of the
times (US Eastern on the exchanges' pages; the files do not say). Raw downloads
go to the git-ignored raw directory only.

Point in time. A halt is public when it happens, so ``knowable_at`` is the halt
date. A resumption is knowable on the resumption date. A listing snapshot says
what was listed on its file-creation date and nothing about any other day:
history has to be collected by saving the file every day from now on.

Output: ``HaltRecord`` and ``ListingSnapshotRow``, plain frozen dataclasses with
no security ID. ``halt_evidence`` turns halts into ``HaltEvidence`` rows (symbol,
market dates covered, kind, reason, knowable date, source, evidence dict) shaped
so a coverage/quality layer can adapt them into its own data-quality events
after resolving the symbol on the halt date.
"""
from __future__ import annotations

import csv
import io
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from xml.etree import ElementTree

from data.providers.http_retry import RetryExhausted, RetryPolicy, request_with_retry

NASDAQ_HALTS_URL = "https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts"
NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
NYSE_HALTS_HISTORY_URL = "https://www.nyse.com/api/trade-halts/historical/download"
SOURCE_NASDAQ, SOURCE_NYSE = "nasdaqtrader:tradehalts", "nyse:trade-halts"
SOURCE_NASDAQ_LISTED, SOURCE_OTHER_LISTED = "nasdaqtrader:nasdaqlisted", "nasdaqtrader:otherlisted"
_NDAQ = "{http://www.nasdaqtrader.com/}"

# Nasdaq Trader's halt reason codes, as published on
# https://www.nasdaqtrader.com/trader.aspx?id=tradehaltcodes (read 2026-12-04).
HALT_CODES: Dict[str, str] = {
    "T1": "halt - news pending", "T2": "halt - news released", "T3": "news and resumption times",
    "T5": "single stock trading pause in effect", "T6": "halt - extraordinary market activity",
    "T7": "single stock trading pause / quotation-only period", "T8": "halt - exchange-traded fund",
    "T12": "halt - additional information requested by Nasdaq", "H4": "halt - non-compliance",
    "H9": "halt - not current in required filings", "H10": "halt - SEC trading suspension",
    "H11": "halt - regulatory concern", "O1": "operations halt", "IPO1": "IPO issue not yet trading",
    "IPOQ": "IPO security released for quotation", "IPOE": "IPO security - positioning window extension",
    "M1": "corporate action", "M2": "quotation not available", "LUDP": "volatility trading pause",
    "LUDS": "volatility trading pause - straddle condition", "M": "volatility trading pause",
    "MWC0": "market-wide circuit breaker - carry over", "MWC1": "market-wide circuit breaker level 1",
    "MWC2": "market-wide circuit breaker level 2", "MWC3": "market-wide circuit breaker level 3",
    "MWCQ": "market-wide circuit breaker resumption", "D": "security deletion from Nasdaq / CQS",
    "R4": "qualification issues resolved; to resume", "R9": "filing requirements satisfied; to resume",
    "C3": "issuer news not forthcoming; to resume", "C4": "qualifications halt ended; to resume",
    "C9": "qualifications halt concluded; to resume", "C11": "halt concluded by other regulatory authority",
    "R1": "new issue available", "R2": "issue available",
}
# Volatility pauses and circuit breakers: market mechanics rather than news about the issuer.
VOLATILITY_CODES = frozenset({"LUDP", "LUDS", "M", "T5", "T7", "MWC0", "MWC1", "MWC2", "MWC3", "MWCQ"})
# News, information requests, compliance, SEC suspension, deletion: about the issuer or its listing.
REGULATORY_CODES = frozenset({"T1", "T2", "T3", "T6", "T8", "T12", "H4", "H9", "H10", "H11", "D"})
KIND_VOLATILITY, KIND_REGULATORY, KIND_OTHER = "volatility_pause", "regulatory_halt", "halt"


class ExchangeFetchError(LookupError):
    """An exchange page could not be fetched."""


@dataclass(frozen=True)
class HaltRecord:
    symbol: str
    name: str
    market: str                         # the source's market / exchange code
    reason: str                         # reason code (Nasdaq) or text (NYSE)
    halt_date: date
    halt_time: Optional[dtime]
    resume_date: Optional[date]         # None: not resumed as far as this record says
    resume_time: Optional[dtime]
    source: str
    knowable_at: date                   # the halt date
    pause_threshold_price: Optional[float] = None

    @property
    def kind(self) -> str:
        code = self.reason.strip().upper()
        if code in VOLATILITY_CODES or "LULD" in code or "VOLATILITY" in code or "CIRCUIT" in code:
            return KIND_VOLATILITY
        if code in REGULATORY_CODES or any(
                w in code for w in ("NEWS", "REGULATORY", "INFORMATION REQUESTED", "SEC ", "NON-COMPLIANCE")):
            return KIND_REGULATORY
        return KIND_OTHER

    @property
    def resumed(self) -> bool:
        return self.resume_date is not None


@dataclass(frozen=True)
class HaltEvidence:
    """One halt as a dated, symbol-keyed evidence row for a data-quality layer."""
    symbol: str
    start_date: date                    # first market date the halt touches
    end_date: Optional[date]            # last market date it touches; None while not resumed
    kind: str                           # volatility_pause | regulatory_halt | halt
    full_session: Optional[bool]        # halted before the open and not resumed that day; None: time unknown
    reason: str
    known_at: date
    source: str
    evidence: Dict[str, Any] = field(default_factory=dict)

    @property
    def event_key(self) -> str:
        return "|".join([self.source, self.symbol, self.start_date.isoformat(), str(self.evidence.get("halt_time", "")),
                         self.reason])


@dataclass(frozen=True)
class ListingSnapshotRow:
    symbol: str
    name: str
    exchange: str                       # Q (Nasdaq) or otherlisted's exchange letter (N, A, P, Z, V)
    is_etf: Optional[bool]
    test_issue: bool
    financial_status: str               # nasdaqlisted only
    snapshot_date: date                 # the file's creation date: the only date it is evidence for
    knowable_at: date
    source: str


def _d(s: Optional[str], fmt: str) -> Optional[date]:
    s = (s or "").strip()
    try:
        return datetime.strptime(s, fmt).date() if s else None
    except ValueError:
        return None


def _t(s: Optional[str]) -> Optional[dtime]:
    s = (s or "").strip()
    try:
        return datetime.strptime(s, "%H:%M:%S").time() if s else None
    except ValueError:
        return None


def parse_nasdaq_halts_rss(raw: bytes | str) -> List[HaltRecord]:
    """The Nasdaq Trader trade-halt feed -> one record per halt. An item without a
    symbol or a readable halt date is dropped. The undated feed repeats a halt as
    it is updated; of the items of one (symbol, halt date, halt time, reason) the
    one that states a resumption is kept."""
    text = raw.decode("utf-8-sig", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw.lstrip("﻿")
    if "<!DOCTYPE" in text[:500] or "<!ENTITY" in text:
        raise ValueError("XML with a DTD or entity declaration is refused")
    root = ElementTree.fromstring(text.encode("utf-8"))
    best: Dict[Tuple[str, date, Optional[dtime], str], HaltRecord] = {}
    for item in root.iter("item"):
        def g(name: str) -> str:
            el = item.find(_NDAQ + name)
            return (el.text or "").strip() if el is not None and el.text else ""

        symbol, halt_date = g("IssueSymbol").upper(), _d(g("HaltDate"), "%m/%d/%Y")
        if not symbol or halt_date is None:
            continue
        price = g("PauseThresholdPrice")
        try:
            threshold = float(price) if price else None
        except ValueError:
            threshold = None
        rec = HaltRecord(
            symbol=symbol, name=g("IssueName"), market=g("Mkt") or g("Market"), reason=g("ReasonCode"),
            halt_date=halt_date, halt_time=_t(g("HaltTime")), resume_date=_d(g("ResumptionDate"), "%m/%d/%Y"),
            resume_time=_t(g("ResumptionTradeTime")) or _t(g("ResumptionQuoteTime")), source=SOURCE_NASDAQ,
            knowable_at=halt_date, pause_threshold_price=threshold)
        key = (rec.symbol, rec.halt_date, rec.halt_time, rec.reason)
        if key not in best or (rec.resumed and not best[key].resumed):
            best[key] = rec
    return sorted(best.values(), key=lambda h: (h.halt_date, h.halt_time or dtime.min, h.symbol))


def parse_nyse_halts_csv(raw: bytes | str) -> List[HaltRecord]:
    """The NYSE trade-halt download -> records. The file lists a halt once without
    and once with its resumption; the row with the resumption is kept."""
    text = raw.decode("utf-8-sig", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
    rows = list(csv.DictReader(io.StringIO(text)))
    best: Dict[Tuple[str, date, Optional[dtime], str], HaltRecord] = {}
    for r in rows:
        symbol, halt_date = (r.get("Symbol") or "").strip().upper(), _d(r.get("Halt Date"), "%Y-%m-%d")
        if not symbol or halt_date is None:
            continue
        rec = HaltRecord(
            symbol=symbol, name=(r.get("Name") or "").strip().strip('"'), market=(r.get("Exchange") or "").strip(),
            reason=(r.get("Reason") or "").strip(), halt_date=halt_date, halt_time=_t(r.get("Halt Time")),
            resume_date=_d(r.get("Resume Date"), "%Y-%m-%d"), resume_time=_t(r.get("NYSE Resume Time")),
            source=SOURCE_NYSE, knowable_at=halt_date)
        key = (rec.symbol, rec.halt_date, rec.halt_time, rec.reason)
        if key not in best or (rec.resumed and not best[key].resumed):
            best[key] = rec
    return sorted(best.values(), key=lambda h: (h.halt_date, h.halt_time or dtime.min, h.symbol))


def parse_symbol_directory(raw: bytes | str, source: str) -> List[ListingSnapshotRow]:
    """``nasdaqlisted.txt`` or ``otherlisted.txt`` -> rows dated by the file's own
    "File Creation Time" trailer. Raises ``ValueError`` when the trailer is missing:
    an undated listing snapshot is not evidence."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
    lines = [ln for ln in text.splitlines() if ln.strip()]
    m = re.search(r"File Creation Time:\s*(\d{8})", lines[-1] if lines else "")
    if not m:
        raise ValueError("no 'File Creation Time' trailer: the snapshot has no date")
    snap = datetime.strptime(m.group(1), "%m%d%Y").date()
    header = [h.strip() for h in lines[0].split("|")]
    out: List[ListingSnapshotRow] = []
    for ln in lines[1:-1]:
        r = dict(zip(header, [c.strip() for c in ln.split("|")]))
        symbol = (r.get("Symbol") or r.get("ACT Symbol") or "").upper()
        if not symbol:
            continue
        etf = r.get("ETF", "")
        out.append(ListingSnapshotRow(
            symbol=symbol, name=r.get("Security Name", ""), exchange=r.get("Exchange", "") or "Q",
            is_etf={"Y": True, "N": False}.get(etf), test_issue=r.get("Test Issue", "") == "Y",
            financial_status=r.get("Financial Status", ""), snapshot_date=snap, knowable_at=snap, source=source))
    return out


def halt_evidence(halts: Iterable[HaltRecord], *, session_open: dtime = dtime(9, 30),
                  session_close: dtime = dtime(16, 0)) -> List[HaltEvidence]:
    """Halts -> evidence rows, deduplicated by ``event_key``.

    ``full_session`` is True when the halt began at or before the open and the
    security did not resume before the close of the halt date (no trading that
    day), False when it traded for part of the day, None when a time is missing.
    A halt that has not resumed has ``end_date=None``: the caller decides how far
    it reaches, with later records."""
    out: Dict[str, HaltEvidence] = {}
    for h in halts:
        if h.halt_time is None:
            full: Optional[bool] = None
        elif not h.resumed:
            full = h.halt_time <= session_open
        elif h.resume_date > h.halt_date:
            full = h.halt_time <= session_open
        else:
            full = None if h.resume_time is None else (h.halt_time <= session_open and h.resume_time >= session_close)
        ev = HaltEvidence(
            symbol=h.symbol, start_date=h.halt_date, end_date=h.resume_date, kind=h.kind, full_session=full,
            reason=h.reason, known_at=h.knowable_at, source=h.source,
            evidence={"name": h.name, "market": h.market, "halt_time": h.halt_time.isoformat() if h.halt_time else "",
                      "resume_time": h.resume_time.isoformat() if h.resume_time else "",
                      "resume_known_at": h.resume_date.isoformat() if h.resume_date else "",
                      "pause_threshold_price": h.pause_threshold_price})
        out.setdefault(ev.event_key, ev)
    return sorted(out.values(), key=lambda e: (e.start_date, e.symbol, e.event_key))


def nasdaq_halts_url(day: Optional[date] = None) -> str:
    return NASDAQ_HALTS_URL + (f"&haltdate={day.strftime('%m%d%Y')}" if day else "")


def nyse_halts_history_url(start: date, end: date) -> str:
    return (f"{NYSE_HALTS_HISTORY_URL}?symbol=&reason=&sourceExchange="
            f"&haltDateFrom={start.isoformat()}&haltDateTo={end.isoformat()}")


class ExchangeDownloader:
    """Cached GET for the exchange pages: bounded retries, a minimum interval between
    requests, raw bytes kept under ``raw_dir``. With ``APP_ENV=test`` the live path
    refuses to run; tests inject ``fetch``."""

    def __init__(self, raw_dir: Optional[str] = None, *, user_agent: str = "QuantTradeAI offline research",
                 min_interval_s: float = 1.0, timeout: float = 30.0, max_bytes: int = 32 * 1024 * 1024,
                 fetch: Optional[Callable[[str], bytes]] = None, sleep: Callable[[float], None] = time.sleep,
                 policy: RetryPolicy = RetryPolicy(max_attempts=3)) -> None:
        self.raw_dir = Path(raw_dir) if raw_dir else None
        self.user_agent = user_agent
        self.min_interval_s = min_interval_s
        self.timeout = timeout
        self.max_bytes = max_bytes
        self._fetch = fetch
        self._sleep = sleep
        self.policy = policy
        self._last = 0.0
        self.network_calls = 0

    def get(self, url: str, cache_name: str, ttl_h: Optional[float] = None) -> bytes:
        path = (self.raw_dir / cache_name) if self.raw_dir else None
        if path is not None and path.exists() and (ttl_h is None or time.time() - path.stat().st_mtime <= ttl_h * 3600):
            return path.read_bytes()
        data = self._download(url)
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".part{os.getpid()}")
            tmp.write_bytes(data)
            os.replace(tmp, path)
        return data

    def _download(self, url: str) -> bytes:
        self.network_calls += 1
        if self._fetch is not None:
            return self._fetch(url)
        if os.getenv("APP_ENV", "").lower() == "test":
            raise ExchangeFetchError("network access is disabled in tests (inject fetch=)")
        import requests

        wait = self.min_interval_s - (time.monotonic() - self._last)
        if wait > 0:
            self._sleep(wait)

        def send():
            return requests.get(url, headers={"User-Agent": self.user_agent}, timeout=self.timeout)

        try:
            resp = request_with_retry(send, policy=self.policy, sleep=self._sleep, label="exchange page")
        except RetryExhausted as e:
            raise ExchangeFetchError(str(e)) from e
        finally:
            self._last = time.monotonic()
        if resp.status_code != 200:
            raise ExchangeFetchError(f"HTTP {resp.status_code} for {url}")
        if len(resp.content) > self.max_bytes:
            raise ExchangeFetchError(f"response larger than {self.max_bytes} bytes: {url}")
        return resp.content


class ExchangeHaltProvider:
    """Halts of one day (Nasdaq Trader feed) or a date range (NYSE download), and
    today's listing snapshots."""

    def __init__(self, downloader: Optional[ExchangeDownloader] = None, raw_dir: Optional[str] = None) -> None:
        self.downloader = downloader or ExchangeDownloader(raw_dir)

    def nasdaq_halts(self, day: date, *, complete: bool = True) -> List[HaltRecord]:
        """Halts dated ``day``. ``complete=False`` (the day is not over) re-reads after an hour."""
        raw = self.downloader.get(nasdaq_halts_url(day), f"nasdaq_halts_{day.isoformat()}.xml",
                                  ttl_h=None if complete else 1.0)
        return [h for h in parse_nasdaq_halts_rss(raw) if h.halt_date == day]

    def nyse_halts(self, start: date, end: date, *, complete: bool = True) -> List[HaltRecord]:
        raw = self.downloader.get(nyse_halts_history_url(start, end),
                                  f"nyse_halts_{start.isoformat()}_{end.isoformat()}.csv",
                                  ttl_h=None if complete else 1.0)
        return [h for h in parse_nyse_halts_csv(raw) if start <= h.halt_date <= end]

    def listing_snapshot(self) -> List[ListingSnapshotRow]:
        """Today's two symbol directories. Evidence for their file-creation date only."""
        rows: List[ListingSnapshotRow] = []
        for url, name, source in ((NASDAQ_LISTED_URL, "nasdaqlisted", SOURCE_NASDAQ_LISTED),
                                  (OTHER_LISTED_URL, "otherlisted", SOURCE_OTHER_LISTED)):
            raw = self.downloader.get(url, f"{name}_latest.txt", ttl_h=12.0)
            parsed = parse_symbol_directory(raw, source)
            if self.downloader.raw_dir is not None and parsed:
                dated = self.downloader.raw_dir / f"{name}_{parsed[0].snapshot_date.isoformat()}.txt"
                if not dated.exists():
                    dated.write_bytes(raw)
            rows.extend(parsed)
        return rows
