"""Builders for the sources-and-evidence tests. Everything is invented.

Issuers, people and prices are made up; CIKs are in the 99900000xx range (far
above any CIK assigned so far) and CUSIPs use the private-use issuer numbers 990xxx. The file
SHAPES follow the real ones read on 2026-12-03: the EDGAR full-submission text
of a Form 25-NSE (SGML header, ``notificationOfRemoval`` XML, ``EX-99.25``
notice), an issuer-filed Form 25 (HTML with check boxes), an XBRL instance with
cover-page ``dei`` facts, the Nasdaq Trader halt feed and symbol directory and
the NYSE halt download.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from typing import Iterable, List, Optional, Sequence, Tuple

import pytest

import identifier_fakes as fk
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.raw_prices import PRICE_BASIS_RAW, RawBar, RawPriceStore
from data.security_master.registry import SecurityRegistry

V, U = ValidationStatus.VALIDATED, ValidationStatus.UNVALIDATED
PRICE_SOURCE = "fixture:raw"
CIK_ONE, CIK_TWO, CIK_BANK = "9990000011", "9990000012", "9990000013"
NYSE_CIK, NASDAQ_CIK = "9990000901", "9990000902"


@pytest.fixture
def ev_session():
    """In-memory SQLite with the security-master, point-in-time data and evidence tables."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base
    from app.models.pit_data import PIT_DATA_TABLES
    from app.models.pit_evidence import PIT_EVIDENCE_TABLES
    from app.models.security_lifecycle import SECURITY_LIFECYCLE_TABLES
    from app.models.security_master import SECURITY_MASTER_TABLES

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in SECURITY_MASTER_TABLES + SECURITY_LIFECYCLE_TABLES
                                             + PIT_DATA_TABLES + PIT_EVIDENCE_TABLES])
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    engine.dispose()


def make_security(session, base8: str, ticker: Optional[str] = None, start: Optional[date] = None,
                  end: Optional[date] = None, known: date = date(2023, 1, 3), source: str = "fixture") -> str:
    """One security created from a validated private-use CUSIP, with an optional observed ticker window."""
    cusip = fk.cusip(base8)
    rows = [IdentifierMapping(f"cusip:{cusip}", IdentifierType.CUSIP, cusip, known, source, V, start)]
    if ticker:
        rows.append(IdentifierMapping(f"cusip:{cusip}", IdentifierType.TICKER, ticker, known, source, V, start, end))
    report = SecurityRegistry(session).ingest(rows)
    return dict(report.created + report.attached)[f"cusip:{cusip}"]


def add_bars(session, security_id: str, closes: Sequence[Tuple[date, float]], source: str = PRICE_SOURCE) -> None:
    RawPriceStore(session).append_bars(
        security_id, source, [RawBar(d, c, c, c, c, 1000.0) for d, c in closes], price_basis=PRICE_BASIS_RAW,
        recorded_at=datetime(2024, 12, 1))


# ---------------------------------------------------------------------------
# Form 25 family submissions
# ---------------------------------------------------------------------------

def _header(form: str, accession: str, filed: str, issuer: Tuple[str, str], exchange: Optional[Tuple[str, str]],
            extra_subjects: Iterable[Tuple[str, str]] = ()) -> str:
    def company(label: str, cik: str, name: str) -> str:
        return (f"{label}:\t\n\n\tCOMPANY DATA:\t\n\t\tCOMPANY CONFORMED NAME:\t\t\t{name}\n"
                f"\t\tCENTRAL INDEX KEY:\t\t\t{cik}\n\t\tIRS NUMBER:\t\t\t\t000000000\n\n"
                f"\tFILING VALUES:\n\t\tFORM TYPE:\t\t{form}\n\t\tSEC ACT:\t\t1934 Act\n\n")
    body = "".join(company("SUBJECT COMPANY" if exchange else "FILER", c, n)
                   for c, n in [issuer, *extra_subjects])
    if exchange:
        body += company("FILED BY", *exchange)
    ymd = filed.replace("-", "")
    return (f"<SEC-DOCUMENT>{accession}.txt : {ymd}\n<SEC-HEADER>{accession}.hdr.sgml : {ymd}\n"
            f"<ACCEPTANCE-DATETIME>{ymd}091500\nACCESSION NUMBER:\t\t{accession}\n"
            f"CONFORMED SUBMISSION TYPE:\t{form}\nPUBLIC DOCUMENT COUNT:\t\t2\nFILED AS OF DATE:\t\t{ymd}\n"
            f"DATE AS OF CHANGE:\t\t{ymd}\nEFFECTIVENESS DATE:\t\t{ymd}\n\n{body}</SEC-HEADER>\n")


def form25_nse(*, accession: str, filed: str, cik: str, name: str, class_text: str, provision: str,
               exchange: Tuple[str, str] = (NYSE_CIK, "FIXTURE STOCK EXCHANGE LLC"), notice: str = "",
               form: str = "25-NSE", extra_subjects: Iterable[Tuple[str, str]] = ()) -> bytes:
    """An exchange-filed notice in the real layout. ``provision`` like ``(a)(3)`` or ``(b)``."""
    xml = (f'<?xml version="1.0"?>\n<notificationOfRemoval>\n    <schemaVersion>X0203</schemaVersion>\n'
           f"    <exchange>\n        <cik>{exchange[0]}</cik>\n        <entityName>{exchange[1]}</entityName>\n"
           f"    </exchange>\n    <issuer>\n        <cik>{cik}</cik>\n        <entityName>{name}</entityName>\n"
           f"        <fileNumber>001-99999</fileNumber>\n    </issuer>\n"
           f"    <descriptionClassSecurity>{class_text}</descriptionClassSecurity>\n"
           f"    <ruleProvision>17 CFR 240.12d2-2{provision}</ruleProvision>\n"
           f"    <signatureData>\n        <signatureName>Pat Example</signatureName>\n    </signatureData>\n"
           f"</notificationOfRemoval>")
    return (_header(form, accession, filed, (cik, name), exchange, extra_subjects)
            + f"<DOCUMENT>\n<TYPE>{form}\n<SEQUENCE>1\n<FILENAME>primary_doc.xml\n<TEXT>\n<XML>\n{xml}\n</XML>\n"
              f"</TEXT>\n</DOCUMENT>\n<DOCUMENT>\n<TYPE>EX-99.25\n<SEQUENCE>2\n<FILENAME>notice.htm\n<TEXT>\n"
              f"{notice}\n</TEXT>\n</DOCUMENT>\n</SEC-DOCUMENT>\n").encode("latin-1")


def nyse_style_notice(*, removal: str, provision: str, sentence: str, terms: str = "",
                      suspended: str = "") -> str:
    """The exchange's exhibit in the wording NYSE uses (dates like ``March 25, 2024``)."""
    out = ["NOTIFICATION OF THE REMOVAL FROM LISTING AND REGISTRATION OF THE STATED SECURITIES", "",
           f"The Fixture Stock Exchange hereby notifies the SEC of its intention to remove the entire class of the "
           f"stated securities from listing and registration on the Exchange at the opening of business on "
           f"{removal}, pursuant to the provisions of Rule 12d2-2 (a).", "",
           f"[ X ] 17 CFR 240.12d2-2{provision} {sentence}", ""]
    if terms:
        out += [terms, ""]
    if suspended:
        out.append("The Exchange also notifies the Securities and Exchange Commission that as a result of the above "
                   f"indicated conditions this security was suspended from trading on {suspended}.")
    return "\n".join(out)


def form25_issuer(*, accession: str, filed: str, cik: str, name: str, class_lines: Sequence[str],
                  checked: Optional[str] = "c") -> bytes:
    """An issuer-filed Form 25: free HTML, check boxes as glyphs. ``checked=None`` leaves every box empty
    (as when the filer used an image for the mark)."""
    def box(code: str) -> str:
        return "&#9746;" if checked == code else "&#9744;"

    classes = "".join(f"<P>{ln}</P>" for ln in class_lines)
    html = (f"<HTML><BODY><P><B>FORM 25</B></P><P>NOTIFICATION OF REMOVAL FROM LISTING AND/OR REGISTRATION</P>"
            f"<P>Commission File Number: 001-99999</P><P>{name}</P>"
            f"<P>(Exact name of Issuer as specified in its charter, and name of Exchange where security is listed "
            f"and/or registered)</P><P>1 Fixture Way, Nowhere, ZZ 00000, Phone 000-000-0000</P>"
            f"<P>(Address, including zip code, and telephone number, including area code, of Issuer's principal "
            f"executive offices)</P>{classes}<P>(Description of class of securities)</P>"
            f"<P>{box('a3')}</P><P>17 CFR 240.12d2-2(a)(3)</P>"
            f"<P>{box('b')}</P><P>Pursuant to 17 CFR 240.12d2-2(b), the Exchange has complied with its rules to "
            f"strike the class of securities from listing.</P>"
            f"<P>{box('c')}</P><P>Pursuant to 17 CFR 240.12d2-2(c), the Issuer has complied with the rules of the "
            f"Exchange governing the voluntary withdrawal of the class of securities.</P></BODY></HTML>")
    return (_header("25", accession, filed, (cik, name), None)
            + f"<DOCUMENT>\n<TYPE>25\n<SEQUENCE>1\n<FILENAME>f25.htm\n<TEXT>\n{html}\n</TEXT>\n</DOCUMENT>\n"
              f"</SEC-DOCUMENT>\n").encode("latin-1")


# ---------------------------------------------------------------------------
# Cover-page XBRL instance, SEC JSON files
# ---------------------------------------------------------------------------

def cover_instance(cik: str, name: str, classes: Sequence[Tuple[str, str, str]], doc_type: str = "10-K") -> bytes:
    """``classes``: (title, ticker, exchange) per registered class; one context per class as in real filings."""
    ctx, facts = [], []
    for i, (title, ticker, exch) in enumerate(classes, 1):
        ctx.append(f'<context id="c-{i}"><entity><identifier scheme="http://www.sec.gov/CIK">{cik}</identifier>'
                   f"</entity><period><startDate>2023-01-01</startDate><endDate>2023-12-31</endDate></period></context>")
        facts.append(f'<dei:Security12bTitle contextRef="c-{i}">{title}</dei:Security12bTitle>')
        if ticker:
            facts.append(f'<dei:TradingSymbol contextRef="c-{i}">{ticker}</dei:TradingSymbol>')
        if exch:
            facts.append(f'<dei:SecurityExchangeName contextRef="c-{i}">{exch}</dei:SecurityExchangeName>')
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<xbrl xmlns="http://www.xbrl.org/2003/instance" '
            f'xmlns:dei="http://xbrl.sec.gov/dei/2023">{"".join(ctx)}'
            f'<dei:DocumentType contextRef="c-1">{doc_type}</dei:DocumentType>'
            f'<dei:EntityRegistrantName contextRef="c-1">{name}</dei:EntityRegistrantName>'
            f'{"".join(facts)}</xbrl>').encode()


def company_tickers_exchange(rows: Iterable[Tuple[int, str, str, str]]) -> bytes:
    return json.dumps({"fields": ["cik", "name", "ticker", "exchange"], "data": [list(r) for r in rows]}).encode()


def submissions_json(cik: str, filings: Iterable[Tuple[str, str, str, str]]) -> bytes:
    """``filings``: (form, filing date, accession, items)."""
    f = list(filings)
    return json.dumps({"cik": cik, "name": "FIXTURE", "tickers": [], "exchanges": [], "formerNames": [],
                       "filings": {"recent": {
                           "form": [x[0] for x in f], "filingDate": [x[1] for x in f],
                           "accessionNumber": [x[2] for x in f], "items": [x[3] for x in f],
                           "acceptanceDateTime": [x[1] + "T21:05:00.000Z" for x in f]}, "files": []}}).encode()


# ---------------------------------------------------------------------------
# Exchange halt feeds
# ---------------------------------------------------------------------------

def nasdaq_halts_rss(items: Iterable[Tuple[str, str, str, str, str, str, str, str]]) -> bytes:
    """``items``: (symbol, name, mkt, reason, halt date MM/DD/YYYY, halt time, resume date, resume trade time)."""
    body = "".join(
        f"<item><title>{s}</title><ndaq:IssueSymbol>{s}</ndaq:IssueSymbol><ndaq:IssueName>{n}</ndaq:IssueName>"
        f"<ndaq:Mkt>{m}</ndaq:Mkt><ndaq:ReasonCode>{r}</ndaq:ReasonCode><ndaq:PauseThresholdPrice />"
        f"<ndaq:HaltDate>{hd}</ndaq:HaltDate><ndaq:HaltTime>{ht}</ndaq:HaltTime>"
        f"<ndaq:ResumptionDate>{rd}</ndaq:ResumptionDate><ndaq:ResumptionQuoteTime>{rt}</ndaq:ResumptionQuoteTime>"
        f"<ndaq:ResumptionTradeTime>{rt}</ndaq:ResumptionTradeTime></item>"
        for s, n, m, r, hd, ht, rd, rt in items)
    return ('﻿<?xml version="1.0" encoding="utf-8"?><rss version="2.0" '
            'xmlns:ndaq="http://www.nasdaqtrader.com/"><channel><title>FIXTURE</title>'
            f"{body}</channel></rss>").encode("utf-8")


def nyse_halts_csv(rows: Iterable[Sequence[str]]) -> bytes:
    lines: List[str] = ["Halt Date,Halt Time,Symbol,Name,Exchange,Reason,Resume Date,NYSE Resume Time"]
    lines += [",".join(r) for r in rows]
    return ("\n".join(lines) + "\n").encode()
