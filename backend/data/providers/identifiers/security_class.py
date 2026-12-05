"""What class of security a free-text description names.

Used to decide whether a Form 25 notice ("Common stock and warrants", "Warrants,
each whole warrant exercisable for one share of Class A common stock ...") is
about a given security.  The texts are free: NYSE separates classes with ``;``,
Nasdaq with commas and "and", issuers wrap lines.  Shapes below were taken from
the 250 Form 25 family filings of 2024 Q1 and from the 13(f) list's description
column ("COM", "CL A", "SPONSORED ADR", "*W EXP 12/31/2099").

The kinds are those of ``cusip.classify_security``: equity, preferred, debt,
warrant, right, unit, adr, fund, other; plus ``unknown`` when the text names no
recognisable share type.  A description is read by its *head*, the words before
it starts describing something else: "Warrants, each exercisable for one share
of common stock" is a warrant, not common stock.

Nothing here guesses.  ``classes_named`` returns None when the text cannot be
split into classes with confidence, and callers treat that as "cannot tell".
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional, Tuple

EQUITY, PREFERRED, DEBT, WARRANT, RIGHT, UNIT, ADR, FUND, OTHER, UNKNOWN = (
    "equity", "preferred", "debt", "warrant", "right", "unit", "adr", "fund", "other", "unknown")

# Where a description stops naming the class and starts describing its terms.
_TAIL_RE = re.compile(
    r"\(|,?\s+each\b|\bexercisable\b|\bto purchase\b|\bto acquire\b|\brepresenting\b|\bconsisting of\b|"
    r"\bat an? exercise price\b|\bconvertible into\b|\bentitling\b|\bto receive\b|\bincluded as part\b|"
    r",?\s+(?:par|nominal|stated) value\b|,?\s+no par\b|,?\s+\$\s?[\d.]+\s+par\b|,?\s+without par\b", re.I)
_DEBT_RE = re.compile(r"\b(?:notes?|debentures?|bonds?|guarantor)\b|\bdue\s+(?:[A-Za-z]+\s+\d{1,2},\s*)?\d{4}\b", re.I)
_WARRANT_RE = re.compile(r"\bwarrants?\b|^\*?W\b|\bWTS?\b", re.I)
_RIGHT_RE = re.compile(r"\brights?\b|\bRTS?\b", re.I)
_UNIT_RE = re.compile(r"\bunits?\b", re.I)
_LP_UNIT_RE = re.compile(r"\bcommon units?\b|\blimited partner|\bLTD PARTN|\bCOM UNIT\b|\bLP units?\b|"
                         r"\bunits? representing\b", re.I)
_PREFERRED_RE = re.compile(r"\bprefer(?:red|ence)\b|\bPFD\b|\bPREF\b", re.I)
_ADR_RE = re.compile(r"\bamerican depositary\b|\bADSs?\b|\bADRs?\b", re.I)
_DEPOSITARY_RE = re.compile(r"\bdepositary (?:shares?|receipts?)\b", re.I)
_FUND_RE = re.compile(r"\bETFs?\b|\bETNs?\b|\bfund\b|\bclosed end\b", re.I)
_EQUITY_RE = re.compile(
    r"\bcommon\b|\bordinary\b|\bCOM\b|\bSHS\b|\bORD\b|\bsubordinate voting\b|\bcapital stock\b|"
    r"\bshares? of beneficial interest\b|\bSH BEN INT\b|\bclass [A-Z0-9]{1,2} (?:shares?|stock)\b|^CL [A-Z]$|"
    r"^stock$|^shares?$", re.I)
_CLASS_RE = re.compile(r"\b(?:class|CL)\s+([A-Z0-9]{1,2})\b", re.I)
_SERIES_RE = re.compile(r"\b(?:series|SER)\s+([A-Z0-9]{1,3}(?:-\d+)?)\b", re.I)


@dataclass(frozen=True)
class SecurityClass:
    kind: str
    designator: str = ""        # share class letter ("A") or preferred series ("H"); "" = none stated
    text: str = ""

    @property
    def known(self) -> bool:
        return self.kind != UNKNOWN


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def _head(part: str) -> str:
    m = _TAIL_RE.search(part)
    head = part[:m.start()] if m and m.start() > 0 else part
    return head.strip(" ,;:-")


def classify_class(text: str, context: str = "") -> SecurityClass:
    """One class description -> its kind and designator.  ``context`` is the full
    description the head was cut from (a depositary share is preferred or not
    depending on what it represents)."""
    t = _clean(text)
    full = _clean(context) or t
    if not t:
        return SecurityClass(UNKNOWN, "", t)
    series = _SERIES_RE.search(t) or _SERIES_RE.search(full)
    cls = _CLASS_RE.search(t)
    if _DEBT_RE.search(t):
        return SecurityClass(DEBT, "", t)
    if _WARRANT_RE.search(t):
        return SecurityClass(WARRANT, "", t)
    if _UNIT_RE.search(t) and not _LP_UNIT_RE.search(t) and not _PREFERRED_RE.search(t):
        return SecurityClass(UNIT, "", t)
    if _RIGHT_RE.search(t):
        return SecurityClass(RIGHT, "", t)
    if _PREFERRED_RE.search(t):
        return SecurityClass(PREFERRED, series.group(1).upper() if series else "", t)
    if _ADR_RE.search(t):
        return SecurityClass(ADR, "", t)
    if _DEPOSITARY_RE.search(t):
        if _PREFERRED_RE.search(full):
            return SecurityClass(PREFERRED, series.group(1).upper() if series else "", t)
        return SecurityClass(OTHER, "", t)
    if _FUND_RE.search(t):
        return SecurityClass(FUND, "", t)
    if _EQUITY_RE.search(t) or _LP_UNIT_RE.search(t):
        return SecurityClass(EQUITY, cls.group(1).upper() if cls else "", t)
    return SecurityClass(UNKNOWN, "", t)


def classes_named(class_text: str, *, delimited: bool = True) -> Optional[Tuple[SecurityClass, ...]]:
    """Every class a description names, or None when that cannot be told.

    ``;`` always separates classes.  Inside one part the head is split on commas,
    "and" and "&" ("Common stock and warrants", "Class A Ordinary Share, Unit").
    None is returned when ``delimited`` is False (the source did not delimit the
    classes), when the text is empty, or when any piece names no known kind."""
    text = _clean(class_text)
    if not text or not delimited:
        return None
    out = []
    for part in (p.strip() for p in text.split(";")):
        if not part:
            continue
        whole = classify_class(_head(part), part)
        pieces = [x.strip() for x in re.split(r",|\band\b|&", _head(part)) if x.strip()]
        if len(pieces) <= 1:
            out.append(whole)
            continue
        kinds = [classify_class(x, part) for x in pieces]
        if all(k.known for k in kinds):
            out.extend(kinds)
        elif whole.known and whole.kind in (DEBT, FUND, PREFERRED):
            out.append(whole)            # "2.400% Notes, Series A, due 2024": one class with commas in its name
        else:
            return None
    if not out or not all(c.known for c in out):
        return None
    return tuple(out)


def same_class(named: SecurityClass, candidate: SecurityClass, *, sole_of_kind: bool) -> bool:
    """Does ``named`` (from a notice) denote ``candidate`` (a known security)?

    The kinds must be equal.  Designators must be equal when both are stated.  When
    only one side states a designator ("Common Stock" against "CL A") the match
    holds only if the candidate is the issuer's sole known security of that kind."""
    if not named.known or not candidate.known or named.kind != candidate.kind:
        return False
    if named.kind in (FUND, OTHER, DEBT):
        return _norm_name(named.text) == _norm_name(candidate.text)     # many per issuer: exact name only
    if named.designator and candidate.designator:
        return named.designator == candidate.designator
    return sole_of_kind


def _norm_name(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", _clean(text).upper()).strip()
