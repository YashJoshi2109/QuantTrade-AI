"""The body of a Form 25 / 25-NSE filing: exchange, issuer, class of security, rule provision.

Sources. Read 2026-12-04 (verified on real filings): the EDGAR daily form index of
2024-03-14 and 2024-03-15 lists 40 Form 25 family rows (36 25-NSE, 2 25, 2
25-NSE/A; a submission is listed once per subject company: 21 distinct filings).
All were fetched and parsed: every 25-NSE had the XML primary document and a
rule provision ((a)(1) 5, (a)(2) 4, (a)(3) 5, (b) 4); a removal date was read
from 15 of the 20 non-amendment filings; one issuer-filed 25 had a readable check box, one had none
(its mark is not text). The wording of the removal date varies by exchange (NYSE
"at the opening of business on", "from listing and registration on the Exchange
on"; the Nasdaq exhibits read had no removal date at all). An earlier session
reported having parsed all of 2024 Q1 (250 filings); that run is not reproduced
here and its counts are unverified.

* ``https://www.sec.gov/Archives/edgar/data/<cik>/<accession>.txt`` : the full
  submission.  An SGML header (accession, form type, acceptance time, subject
  company and filer with their CIKs) followed by the documents.
* **25-NSE** (filed by the exchange).  The primary document is XML,
  ``<notificationOfRemoval>``: ``exchange`` (cik, entityName), ``issuer`` (cik,
  entityName, fileNumber), ``descriptionClassSecurity`` (free text; one notice can
  name several classes separated by ``;``) and ``ruleProvision``.  It has no CUSIP
  and no ticker.  A second document, ``EX-99.25``, is the exchange's notice in
  plain text: the removal date ("at the opening of business on ..."), the date
  trading was suspended and, for a substitution, often a sentence with the terms.
  That exhibit is free text and is empty in some filings.
* **25** (filed by the issuer).  One free-form HTML document with the form's
  check boxes.  Nothing in it is structured; the class of security is the line
  above "(Description of class of securities)".
* **25-NSE/A**.  An amendment.  Some of them withdraw the original ("filed in
  error", the securities remain listed), so an amendment is never a delisting.

Rule provisions (17 CFR 240.12d2-2, as printed on the form itself):

    (a)(1)  the entire class was called for redemption, maturity or retirement
    (a)(2)  the entire class was redeemed or paid at maturity or retirement
    (a)(3)  the instruments came to evidence other securities in substitution
            and represent no other right, except the right to an immediate cash
            payment (mergers, exchanges, reorganisations)
    (a)(4)  all rights pertaining to the entire class were extinguished
    (b)     the exchange struck the class under its own rules (exchange-initiated)
    (c)     the issuer withdrew the class voluntarily

What a provision is evidence of is in ``PROVISIONS``.  None of them states what a
holder received, and none establishes a business failure by itself: (b) says the
exchange removed the class, not why.

This module parses.  It assigns no security and no status.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from xml.etree import ElementTree

import pandas as pd

SOURCE = "edgar_form25_body"

_PROVISION_RE = re.compile(r"12d2-2\s*\(\s*([abc])\s*\)(?:\s*\(\s*([1-4])\s*\))?", re.I)
_DATE = r"([A-Z][a-z]+\.? \d{1,2}, ?\d{4})"
_REMOVAL_RE = re.compile(r"(?:at the opening of (?:business|the trading session)|from listing and registration "
                         r"on the Exchange) on\s+" + _DATE)
_SUSPENDED_RE = re.compile(r"suspended from trading on\s+" + _DATE)
_EVENT_RE = re.compile(r"(?:That on|retirement on|redemption on|extinguished on)\s+" + _DATE)
_CHECKED_RE = re.compile(r"(?:\[\s*[xX]\s*\]|[☒☑✓✔]|&#9746;|&#x2612;)\s*"
                         r"(?:Pursuant to\s+)?17\s*CFR\s*240\.(12d2-2\s*\([abc]\)(?:\s*\(\d\))?)")
# ``\s*`` around "CFR": real issuer forms wrap "240.12d2-2(c)" in its own tag (a line break once
# tags are stripped) and some write "17CFR".
_ERROR_RE = re.compile(r"filed in error|filing in error|withdraw(?:s|al of|ing)? (?:the|its) (?:original )?form 25", re.I)


@dataclass(frozen=True)
class Provision:
    code: str               # a1 | a2 | a3 | a4 | b | c
    cfr: str                # 17 CFR 240.12d2-2(a)(3)
    initiated_by: str       # operation_of_terms | exchange | issuer
    voluntary: Optional[bool]   # True (c), False (b), None: not a choice of either (a)
    meaning: str
    evidence_of: str        # what a status classifier may read from it


PROVISIONS: Dict[str, Provision] = {
    "a1": Provision("a1", "17 CFR 240.12d2-2(a)(1)", "operation_of_terms", None,
                    "entire class called for redemption, maturity or retirement",
                    "the class ends by its own terms; holders are paid the redemption amount (not stated here)"),
    "a2": Provision("a2", "17 CFR 240.12d2-2(a)(2)", "operation_of_terms", None,
                    "entire class redeemed or paid at maturity or retirement",
                    "the class ended by its own terms; holders were paid (amount not stated here)"),
    "a3": Provision("a3", "17 CFR 240.12d2-2(a)(3)", "operation_of_terms", None,
                    "instruments came to evidence other securities in substitution, or a right to immediate cash",
                    "merger, exchange or reorganisation; supports acquired_merged, the terms are free text if present"),
    "a4": Provision("a4", "17 CFR 240.12d2-2(a)(4)", "operation_of_terms", None,
                    "all rights pertaining to the entire class were extinguished",
                    "the class ceased to exist (expired warrants and rights, cancelled shares); no value is stated"),
    "b": Provision("b", "17 CFR 240.12d2-2(b)", "exchange", False,
                   "the exchange struck the class from listing under its own rules",
                   "exchange-initiated removal; the reason is not in the form and a failure is not established"),
    "c": Provision("c", "17 CFR 240.12d2-2(c)", "issuer", True,
                   "the issuer voluntarily withdrew the class from listing",
                   "voluntary delisting (venue move, going private, deregistration); not a failure"),
}


def classify_provision(text: Optional[str]) -> Optional[Provision]:
    """``"17 CFR 240.12d2-2(a)(3)"`` -> its ``Provision``; None when the text names none."""
    m = _PROVISION_RE.search(text or "")
    if not m:
        return None
    letter, digit = m.group(1).lower(), m.group(2)
    return PROVISIONS.get(letter + (digit or "") if letter == "a" else letter)


@dataclass(frozen=True)
class Form25Notice:
    accession: str
    form: str                               # 25 | 25-NSE | 25-NSE/A | 25/A
    filed: Optional[pd.Timestamp]
    accepted: Optional[pd.Timestamp]        # EDGAR acceptance time (US Eastern, naive)
    knowable_at: Optional[pd.Timestamp]     # ``form25_known_at``: from the acceptance time (else filing date + 1)
    issuer_cik: str
    issuer_name: str
    exchange_cik: str                       # "" for an issuer-filed Form 25
    exchange_name: str
    class_text: str                         # descriptionClassSecurity, as written
    classes: Tuple[str, ...]                # class_text split on ";"; empty when the page does not delimit them
    provision: Optional[Provision]
    provision_source: str                   # xml | exhibit_checkbox | html_checkbox | none
    removal_date: Optional[pd.Timestamp]    # "at the opening of business on"
    suspended_date: Optional[pd.Timestamp]
    event_date: Optional[pd.Timestamp]      # date inside the provision sentence (redeemed on, That on)
    terms_text: str                         # free text after the provision sentence (short)
    is_amendment: bool
    withdraws_original: bool                # amendment says the original was filed in error
    structured: bool                        # the XML primary document was present
    subject_ciks: Tuple[str, ...] = ()      # every subject company of the submission (co-registrants)
    problems: Tuple[str, ...] = field(default_factory=tuple)

    @property
    def filed_by_exchange(self) -> bool:
        return self.form.upper().startswith("25-NSE")

    @property
    def initiated_by(self) -> str:
        """``issuer`` | ``exchange`` | ``operation_of_terms``.  From the rule provision when
        it was read; otherwise from who filed (an issuer files its own Form 25; in 2024 Q1
        every issuer-filed form whose box could be read had (c) checked)."""
        if self.provision is not None:
            return self.provision.initiated_by
        return "exchange" if self.filed_by_exchange else "issuer"


def _date(s: Optional[str]) -> Optional[pd.Timestamp]:
    if not s:
        return None
    try:
        return pd.Timestamp(pd.to_datetime(s.replace(".", ""), errors="raise")).normalize()
    except (ValueError, TypeError):
        return None


def _strip_tags(s: str) -> str:
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", "\n", s)
    s = html.unescape(s).replace("\xa0", " ")
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


def _header_block(header: str, label: str) -> str:
    m = re.search(rf"^{label}:\s*$(.*?)(?=^\S[^\n]*:\s*$|\Z)", header, flags=re.M | re.S)
    return m.group(1) if m else ""


def _field(block: str, name: str) -> str:
    m = re.search(rf"{name}:\s*(.+)", block)
    return m.group(1).strip() if m else ""


def _documents(text: str) -> List[Tuple[str, str, str]]:
    """(type, filename, body) of each ``<DOCUMENT>``."""
    out = []
    for doc in re.findall(r"(?s)<DOCUMENT>(.*?)</DOCUMENT>", text):
        typ = re.search(r"<TYPE>([^\n<]+)", doc)
        name = re.search(r"<FILENAME>([^\n<]+)", doc)
        body = re.search(r"(?s)<TEXT>(.*?)(?:</TEXT>|\Z)", doc)
        out.append(((typ.group(1).strip() if typ else ""), (name.group(1).strip() if name else ""),
                    body.group(1) if body else ""))
    return out


def _xml_fields(body: str) -> Dict[str, str]:
    m = re.search(r"(?s)<XML>(.*?)</XML>", body)
    xml = (m.group(1) if m else body).strip()
    if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise ValueError("XML with a DTD or entity declaration is refused")
    root = ElementTree.fromstring(xml)

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    out: Dict[str, str] = {}
    for el in root.iter():
        name = local(el.tag)
        text = (el.text or "").strip()
        if name in ("exchange", "issuer"):
            for child in el:
                out[f"{name}.{local(child.tag)}"] = (child.text or "").strip()
        elif name in ("descriptionClassSecurity", "ruleProvision", "schemaVersion") and text:
            out[name] = text
    if local(root.tag) != "notificationOfRemoval":
        raise ValueError(f"unexpected root element {local(root.tag)!r}")
    return out


def split_classes(class_text: str) -> Tuple[str, ...]:
    """The classes one notice names.  Only ``;`` separates classes: a comma is part of
    a description ("Units, each consisting of ...")."""
    return tuple(p.strip() for p in (class_text or "").split(";") if p.strip())


def parse_form25_submission(raw: bytes | str) -> Form25Notice:
    """Parse one full-submission text file.  Raises ``ValueError`` when it is not a
    Form 25 family submission.  A field the filing does not give is empty or None and
    listed in ``problems``; nothing is guessed."""
    text = raw.decode("latin-1") if isinstance(raw, (bytes, bytearray)) else raw
    head_end = text.find("</SEC-HEADER>")
    header = text[:head_end if head_end >= 0 else 4000]
    form = _field(header, "CONFORMED SUBMISSION TYPE")
    if not form.upper().startswith("25"):
        raise ValueError(f"not a Form 25 submission: {form or 'no form type'}")
    problems: List[str] = []
    accession = _field(header, "ACCESSION NUMBER")
    filed = _date(_field(header, "FILED AS OF DATE"))
    acc = re.search(r"<ACCEPTANCE-DATETIME>(\d{14})", header)
    accepted = pd.to_datetime(acc.group(1), format="%Y%m%d%H%M%S") if acc else None

    subject = _header_block(header, "SUBJECT COMPANY") or _header_block(header, "FILER")
    subject_ciks = tuple(dict.fromkeys(
        c.zfill(10) for blk in re.split(r"^(?:SUBJECT COMPANY|FILER):\s*$", header.split("FILED BY:")[0], flags=re.M)[1:]
        for c in re.findall(r"CENTRAL INDEX KEY:\s*(\d+)", blk)[:1]))
    filed_by = _header_block(header, "FILED BY")
    issuer_cik = _field(subject, "CENTRAL INDEX KEY").zfill(10) if _field(subject, "CENTRAL INDEX KEY") else ""
    issuer_name = _field(subject, "COMPANY CONFORMED NAME")
    exchange_cik = _field(filed_by, "CENTRAL INDEX KEY").zfill(10) if _field(filed_by, "CENTRAL INDEX KEY") else ""
    exchange_name = _field(filed_by, "COMPANY CONFORMED NAME")

    docs = _documents(text)
    class_text, provision, provision_source, structured = "", None, "none", False
    exhibit = ""
    for typ, name, body in docs:
        if "<XML>" in body or name.lower().endswith(".xml"):
            try:
                f = _xml_fields(body)
            except (ValueError, ElementTree.ParseError) as e:
                problems.append(f"xml_unreadable: {e}"[:120])
                continue
            structured = True
            class_text = f.get("descriptionClassSecurity", "")
            provision = classify_provision(f.get("ruleProvision"))
            provision_source = "xml" if provision else "none"
            if f.get("issuer.cik"):
                xml_cik = f["issuer.cik"].zfill(10)
                if subject_ciks and xml_cik not in subject_ciks:
                    problems.append(f"issuer_cik_mismatch: header {','.join(subject_ciks)}, xml {xml_cik}")
                issuer_cik = xml_cik                 # the notice's own issuer, not a co-registrant
            issuer_name = issuer_name or f.get("issuer.entityName", "")
            exchange_cik = exchange_cik or (f.get("exchange.cik", "").zfill(10) if f.get("exchange.cik") else "")
            exchange_name = exchange_name or f.get("exchange.entityName", "")
        elif typ.upper().startswith("EX-99"):
            exhibit = _strip_tags(body)

    if not structured and docs:                      # issuer-filed HTML form
        page = _strip_tags(docs[0][2])
        m = re.search(r"\(Address,[^)]*\)\s*(.*?)\s*\(Description of class(?:es)? of securities\)", page,
                      flags=re.I | re.S)
        lines = [ln.strip() for ln in (m.group(1) if m else "").split("\n") if ln.strip()]
        class_text = " ".join(lines)
        if len(lines) > 1:
            # Lines wrap inside one description and also separate classes; the page does not say which.
            problems.append("class_list_not_delimited")
        checked = _CHECKED_RE.findall(html.unescape(docs[0][2]).replace("\xa0", " ")) or _CHECKED_RE.findall(page)
        distinct = {classify_provision(c).code for c in checked if classify_provision(c)}
        if len(distinct) == 1:
            provision, provision_source = PROVISIONS[next(iter(distinct))], "html_checkbox"
        elif len(distinct) > 1:
            problems.append("several provisions appear checked")

    removal = suspended = event = None
    terms = ""
    if exhibit:
        removal = _date((_REMOVAL_RE.search(exhibit) or [None, None])[1])
        suspended = _date((_SUSPENDED_RE.search(exhibit) or [None, None])[1])
        event = _date((_EVENT_RE.search(exhibit) or [None, None])[1])
        checked = _CHECKED_RE.findall(exhibit)
        if provision is None and len(checked) == 1:
            provision, provision_source = classify_provision(checked[0]), "exhibit_checkbox"
        elif provision is not None and checked and classify_provision(checked[0]) is not provision:
            problems.append("exhibit checkbox differs from the XML rule provision")
        paras = [p.strip() for p in exhibit.split("\n") if p.strip()]
        keep = [p for p in paras[1:] if not _CHECKED_RE.search(p) and "also notifies the Securities" not in p
                and "hereby notifies the SEC" not in p]
        terms = " ".join(keep)[:1500]

    is_amendment = form.upper().endswith("/A")
    withdraws = is_amendment and bool(_ERROR_RE.search(exhibit))
    for name, value in (("issuer_cik", issuer_cik), ("class_text", class_text), ("provision", provision),
                        ("filed", filed)):
        if not value:
            problems.append(f"missing_{name}")
    return Form25Notice(
        accession=accession, form=form, filed=filed, accepted=accepted,
        knowable_at=form25_known_at(accepted, filed),
        issuer_cik=issuer_cik, issuer_name=issuer_name, exchange_cik=exchange_cik, exchange_name=exchange_name,
        class_text=class_text,
        classes=() if "class_list_not_delimited" in problems else split_classes(class_text), provision=provision,
        provision_source=provision_source, removal_date=removal, suspended_date=suspended, event_date=event,
        subject_ciks=subject_ciks,
        terms_text=terms, is_amendment=is_amendment, withdraws_original=withdraws, structured=structured,
        problems=tuple(problems))


# ---------------------------------------------------------------------------
# When a notice is known, and when the removal takes effect
# ---------------------------------------------------------------------------

MARKET_OPEN_ET = (9, 30)            # EDGAR acceptance times are US Eastern wall-clock time
EFFECTIVE_AFTER_FILING_DAYS = 10    # 17 CFR 240.12d2-2(d)(1): effective 10 days after the Form 25 is filed


def form25_known_at(accepted: Optional[pd.Timestamp], filed: Optional[pd.Timestamp]) -> Optional[pd.Timestamp]:
    """First day the notice may be used, at day granularity.

    From the EDGAR acceptance time when the header gives one: the acceptance day
    when the filing was accepted by the 09:30 ET open (it was public before that
    day's session), otherwise the next calendar day (the zone 06 rule for filings:
    available by 09:30 ET on the signal date). Without an acceptance time: the
    filing date + 1 day, the convention of ``sec_delisting`` for date-only facts."""
    if accepted is not None and not pd.isna(accepted):
        ts = pd.Timestamp(accepted)
        day = ts.normalize()
        return day if (ts.hour, ts.minute, ts.second) <= (*MARKET_OPEN_ET, 0) else day + pd.Timedelta(days=1)
    if filed is None or pd.isna(filed):
        return None
    return pd.Timestamp(filed).normalize() + pd.Timedelta(days=1)


def form25_effective_date(notice: "Form25Notice") -> Tuple[Optional[pd.Timestamp], str]:
    """(date the removal takes effect, basis). The removal date the exchange states in its
    notice when one was read; otherwise the filing date + 10 days, the rule for a Form 25
    (17 CFR 240.12d2-2(d)(1): the removal is effective 10 days after the form is filed).
    (None, reason) without a filing date."""
    removal = notice.removal_date
    if removal is not None and not pd.isna(removal):
        return pd.Timestamp(removal).normalize(), "stated_removal_date"
    if notice.filed is None or pd.isna(notice.filed):
        return None, "no filing date"
    return (pd.Timestamp(notice.filed).normalize() + pd.Timedelta(days=EFFECTIVE_AFTER_FILING_DAYS),
            f"filing_date_plus_{EFFECTIVE_AFTER_FILING_DAYS}_days")


def submission_url(file_name: str) -> str:
    """``file_name`` as in the form index (``edgar/data/<cik>/<accession>.txt``)."""
    return "https://www.sec.gov/Archives/" + file_name.lstrip("/")


# ---------------------------------------------------------------------------
# Cash terms in the exchange's notice (free text)
# ---------------------------------------------------------------------------

_NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
_EACH_RE = re.compile(
    r"\bEach\s+(?P<subject>.+?)\s+(?:was|were|will be|has been|have been)\s+(?:ultimately\s+)?"
    r"(?:converted into|exchanged for|cancelled in exchange for)\s+(?:the right to receive\s+)?(?P<what>[^.]*(?:\.\d[^.]*)*)\.",
    re.S)
_CASH_ONLY_RE = re.compile(
    r"^(?:(?:USD|US\$|\$)\s?" + _NUM + r"|" + _NUM + r"\s?USD)"
    r"(?:\s+per share)?(?:\s+in cash)?(?:\s+per share)?"
    r"(?:,?\s+without interest(?:[\w ,]*)?)?$", re.I)


@dataclass(frozen=True)
class CashTerms:
    cash_per_share: float
    subject: str            # what the sentence says was exchanged ("share of Example Inc. Common Stock")
    sentence: str


def parse_cash_terms(terms_text: str) -> Optional[CashTerms]:
    """A per-share cash amount stated in the exchange's notice, only when unambiguous.

    The real notices say "Each share of X Common Stock was exchanged for USD 7.60
    in cash." or "... was converted into USD 48.25 in cash, without interest, ...".
    A value is returned only when:

    * the text has exactly one "Each ... was exchanged for / converted into ..." sentence
    * what was received is one money amount and nothing else (no shares, units,
      warrants or contingent rights; "0.674 of a share" is not money)

    Anything else returns None: stock or mixed consideration, several classes with
    different terms, and elections are not machine-readable here."""
    text = " ".join((terms_text or "").split())
    hits = list(_EACH_RE.finditer(text))
    if len(hits) != 1:
        return None
    m = _CASH_ONLY_RE.match(hits[0].group("what").strip())
    if not m:
        return None
    value = float((m.group(1) or m.group(2)).replace(",", ""))
    if value <= 0:
        return None
    return CashTerms(value, hits[0].group("subject").strip()[:200], hits[0].group(0)[:400])
