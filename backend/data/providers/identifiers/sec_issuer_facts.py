"""SEC sources that tie an issuer (CIK) to a class of security, a ticker and an exchange.

Read 2026-12-04 (verified: two issuers' submissions JSON and the cover page of
their latest 10-K / 10-Q, and the whole-market ticker file):

1. **Cover-page facts of a filing** (the only dated one).  Since 2019 the cover
   page of 10-K, 10-Q and 8-K filings is tagged.  The filing's XBRL instance
   (``<primary document>_htm.xml`` in the filing directory) carries, per class
   registered under Section 12(b), ``dei:Security12bTitle`` ("Class A common
   stock, $0.0001 par value per share"), ``dei:TradingSymbol`` and
   ``dei:SecurityExchangeName``, with the registrant's CIK in the context.  An
   issuer with several classes has one context per class.  This says: on the
   filing date, this issuer's class with this title traded under this symbol on
   this exchange.  It is in the filing itself, so it is point in time: knowable
   from the filing date (+1 day, the repo's convention for date-only facts).
   It has no CUSIP, so joining it to a security goes through the ticker on that
   date.  Filings before mid-2019 have no such facts.  Verified on two real
   filings: a 10-K listing common stock (with ticker) and six note classes
   (ticker empty), and a 10-Q listing ordinary shares and two note classes whose
   symbols carry a suffix (``XXX/31``).

2. ``https://www.sec.gov/files/company_tickers_exchange.json`` : fields
   ``cik, name, ticker, exchange``.  10,341 rows for 7,952 CIKs on 2026-12-04;
   1,424 CIKs had more than one ticker (exchanges NASDAQ, NYSE, OTC, CBOE, TXSE
   and empty).  **Current only**: a row is knowable on the day it was fetched and
   says nothing about any earlier date.  (An earlier session reported that only
   70 of the 234 issuers with a 2024 Q1 Form 25 filing were still in the file;
   that count was not reproduced and is unverified.)

3. ``https://data.sec.gov/submissions/CIK<10 digits>.json`` : ``tickers`` and
   ``exchanges`` are current only,
   ``formerNames`` gives name changes with dates, and ``filings.recent`` lists
   each filing with ``acceptanceDateTime`` and, for an 8-K, ``items`` (for
   example ``"2.01,3.01,5.01"``).  The item numbers are dated, structured
   evidence of *what kind of event* an issuer reported; they carry no amounts.

Nothing here assigns a security.  The parsers return dated observations.
"""
from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from xml.etree import ElementTree

import pandas as pd

COVER_SOURCE = "edgar_cover_page"
CURRENT_SOURCE = "sec_company_tickers_exchange"
SUBMISSIONS_SOURCE = "edgar_submissions"

# 8-K items that bear on a security's lifecycle (Form 8-K general instructions).
ITEM_MEANING: Dict[str, str] = {
    "1.03": "bankruptcy or receivership",
    "2.01": "completion of acquisition or disposition of assets",
    "3.01": "notice of delisting or failure to satisfy a continued listing rule; transfer of listing",
    "3.03": "material modification to rights of security holders",
    "5.01": "changes in control of registrant",
}


@dataclass(frozen=True)
class CoverPageSecurity:
    """One class registered under Section 12(b), as stated on a filing's cover page."""
    cik: str
    registrant_name: str
    class_title: str
    ticker: str                         # "" when the cover page gives none for this class
    exchange: str
    form: str
    accession: str
    filed: pd.Timestamp                 # filing date: the date the statement was made
    knowable_at: pd.Timestamp           # filed + 1 day
    source: str = COVER_SOURCE


@dataclass(frozen=True)
class CurrentTickerRow:
    """One row of company_tickers_exchange.json.  True on ``fetched`` only."""
    cik: str
    name: str
    ticker: str
    exchange: str
    fetched: pd.Timestamp
    knowable_at: pd.Timestamp           # the fetch date
    pit_safe: bool = False
    source: str = CURRENT_SOURCE


@dataclass(frozen=True)
class IssuerEvent:
    """An 8-K item an issuer reported: dated evidence of a kind of event, issuer level."""
    cik: str
    item: str                           # "1.03"
    meaning: str
    form: str
    accession: str
    filed: pd.Timestamp
    accepted: Optional[pd.Timestamp]
    knowable_at: pd.Timestamp
    all_items: Tuple[str, ...] = ()
    source: str = SUBMISSIONS_SOURCE


def _naive(ts: pd.Timestamp) -> pd.Timestamp:
    """UTC wall time without a zone."""
    return ts.tz_convert(None) if ts.tzinfo is not None else ts


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(el) -> str:
    return re.sub(r"\s+", " ", html.unescape("".join(el.itertext())).replace("\xa0", " ")).strip()


def parse_cover_page_instance(raw: bytes | str, *, accession: str, filed: Any, form: str = "") -> List[CoverPageSecurity]:
    """``dei`` cover-page facts of one XBRL instance -> one row per registered class.

    Facts are grouped by ``contextRef``: a class is a context that has a
    ``Security12bTitle``.  A context without a title is skipped (a ticker with no
    class title cannot be tied to a class).  The CIK is read from the context's
    entity identifier and must be the same in every context, else ``ValueError``."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
    if "<!DOCTYPE" in text[:2000] or "<!ENTITY" in text:
        raise ValueError("XML with a DTD or entity declaration is refused")
    root = ElementTree.fromstring(text.encode("utf-8"))
    ctx_cik: Dict[str, str] = {}
    facts: Dict[str, Dict[str, str]] = {}
    doc_type = registrant = ""
    for el in root.iter():
        name = _local(el.tag)
        if name == "context":
            ident = next((c for c in el.iter() if _local(c.tag) == "identifier"), None)
            if ident is not None and "CIK" in (ident.get("scheme") or "").upper():
                ctx_cik[el.get("id", "")] = (ident.text or "").strip().zfill(10)
        elif "/dei/" in el.tag or el.tag.startswith("{http://xbrl.sec.gov/dei"):
            ref = el.get("contextRef", "")
            if name in ("Security12bTitle", "TradingSymbol", "SecurityExchangeName"):
                facts.setdefault(ref, {})[name] = _text(el)
            elif name == "DocumentType" and not doc_type:
                doc_type = _text(el)
            elif name == "EntityRegistrantName" and not registrant:
                registrant = _text(el)
    ciks = {c for c in ctx_cik.values() if c.strip("0")}
    if len(ciks) > 1:
        raise ValueError(f"instance names several registrants: {sorted(ciks)}")
    filed_ts = pd.Timestamp(filed).normalize()
    out = []
    for ref, f in facts.items():
        title = f.get("Security12bTitle", "")
        cik = ctx_cik.get(ref) or (next(iter(ciks)) if ciks else "")
        if not title or not cik:
            continue
        out.append(CoverPageSecurity(
            cik=cik, registrant_name=registrant, class_title=title, ticker=f.get("TradingSymbol", "").upper(),
            exchange=f.get("SecurityExchangeName", "").upper(), form=form or doc_type, accession=accession,
            filed=filed_ts, knowable_at=filed_ts + pd.Timedelta(days=1)))
    return sorted(out, key=lambda r: (r.class_title, r.ticker))


def parse_company_tickers_exchange(raw: bytes | str, *, fetched: Any) -> List[CurrentTickerRow]:
    """company_tickers_exchange.json -> rows stamped with the fetch date."""
    body = json.loads(raw)
    fields = [str(f).lower() for f in body.get("fields", [])]
    need = {"cik", "name", "ticker", "exchange"}
    if not need <= set(fields):
        raise ValueError(f"unexpected fields {fields}")
    ix = {f: fields.index(f) for f in need}
    day = _naive(pd.Timestamp(fetched)).normalize()
    out = []
    for row in body.get("data", []):
        ticker = str(row[ix["ticker"]] or "").strip().upper()
        if not ticker or row[ix["cik"]] in (None, ""):
            continue
        out.append(CurrentTickerRow(cik=str(row[ix["cik"]]).zfill(10), name=str(row[ix["name"]] or ""),
                                    ticker=ticker, exchange=str(row[ix["exchange"]] or "").upper().replace("NONE", ""),
                                    fetched=day, knowable_at=day))
    return out


def parse_submission_events(raw: bytes | str, items: Optional[Tuple[str, ...]] = None) -> List[IssuerEvent]:
    """8-K items of ``filings.recent`` in a submissions JSON -> one event per lifecycle item.

    Only the recent block is read (older filings live in separate files the JSON
    lists under ``filings.files``; fetch those the same way when needed)."""
    body = json.loads(raw)
    cik = str(body.get("cik") or "").zfill(10)
    rec = (body.get("filings") or {}).get("recent") or {}
    wanted = set(items or ITEM_MEANING)
    out: List[IssuerEvent] = []
    forms = rec.get("form") or []
    for i, form in enumerate(forms):
        if form not in ("8-K", "8-K/A"):
            continue
        listed = tuple(x.strip() for x in str((rec.get("items") or [""] * len(forms))[i] or "").split(",") if x.strip())
        filed = pd.Timestamp(rec["filingDate"][i]).normalize()
        acc_raw = (rec.get("acceptanceDateTime") or [None] * len(forms))[i]
        accepted = _naive(pd.Timestamp(acc_raw)) if acc_raw else None
        for item in listed:
            if item in wanted:
                out.append(IssuerEvent(cik=cik, item=item, meaning=ITEM_MEANING.get(item, ""), form=form,
                                       accession=rec["accessionNumber"][i], filed=filed, accepted=accepted,
                                       knowable_at=filed + pd.Timedelta(days=1), all_items=listed))
    return sorted(out, key=lambda e: (e.filed, e.accession, e.item))


def filing_index_url(cik: str, accession: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/index.json"


def instance_name(index_json: bytes | str) -> Optional[str]:
    """The XBRL instance of a filing directory listing (``*_htm.xml``), if there is one."""
    items = (json.loads(index_json).get("directory") or {}).get("item") or []
    names = [str(it.get("name", "")) for it in items]
    hits = [n for n in names if n.lower().endswith("_htm.xml")]
    return hits[0] if len(hits) == 1 else None


def instance_url(cik: str, accession: str, name: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{name}"
