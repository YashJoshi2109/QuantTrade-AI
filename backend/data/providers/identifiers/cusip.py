"""CUSIP checks and a coarse security class from the SEC 13(f) list description.

The class is a heuristic over the list's 16-character description column; the raw
description is always kept next to it.  It exists so that options and debt can be
left out of identifier mapping, not as an authoritative security type.
"""
from __future__ import annotations

import re
from typing import Optional, Tuple

CUSIP_OK = "ok"
CUSIP_BAD_LENGTH = "bad_length"
CUSIP_BAD_CHARSET = "bad_charset"
CUSIP_BAD_CHECK_DIGIT = "bad_check_digit"

_CHARSET = re.compile(r"^[0-9A-Z*@#]{8}[0-9]$")
_SPECIAL = {"*": 36, "@": 37, "#": 38}

MAPPABLE_CLASSES = ("equity", "adr", "fund", "other")


def normalize_cusip(raw: object) -> str:
    """Upper-case and strip spaces and dashes ('B38564 10 8' -> 'B38564108')."""
    return re.sub(r"[\s-]", "", str(raw or "")).upper()


def cusip_check_digit(base8: str) -> Optional[int]:
    """Check digit of the first eight CUSIP characters (None for an invalid character)."""
    if len(base8) != 8:
        return None
    total = 0
    for i, ch in enumerate(base8.upper()):
        if ch.isdigit():
            v = int(ch)
        elif "A" <= ch <= "Z":
            v = ord(ch) - ord("A") + 10
        elif ch in _SPECIAL:
            v = _SPECIAL[ch]
        else:
            return None
        if i % 2 == 1:
            v *= 2
        total += v // 10 + v % 10
    return (10 - total % 10) % 10


def validate_cusip(cusip: str) -> str:
    """``ok`` or the reason a 9-character CUSIP is not well formed."""
    c = normalize_cusip(cusip)
    if len(c) != 9:
        return CUSIP_BAD_LENGTH
    if not _CHARSET.match(c):
        return CUSIP_BAD_CHARSET
    if cusip_check_digit(c[:8]) != int(c[8]):
        return CUSIP_BAD_CHECK_DIGIT
    return CUSIP_OK


def is_cins(cusip: str) -> bool:
    """CINS (CUSIP International Numbering System): the first character is a letter.
    OpenFIGI maps these under ``ID_CINS``, not ``ID_CUSIP``."""
    c = normalize_cusip(cusip)
    return bool(c) and c[0].isalpha()


_DEBT = re.compile(r"\b(DEBT|NOTE|NOTES|NT|SDCV|DBCV|SRNT|FRNT|BOND|BONDS|DEB|MTNF|ZERO)\b")
_WARRANT = re.compile(r"(\*W\b|\bWT\b|\bWTS\b|\bWARRANT)")
_PREFERRED = re.compile(r"\b(PFD|PREF|PREFERRED|PRF)\b")
_ADR = re.compile(r"\b(ADR|ADS|ADRS|GDR|SPONSORED|SPON|DEPOSITARY|DEPOSITRY|DEPOSTRY|DEP RCPT)\b")
_EQUITY = re.compile(r"\b(COM|COMMON|SHS|SH|SHARES|ORD|ORDINARY|STK|STOCK|CL|CLASS|AKT|CAP|REIT|SBI|BEN|PARTNER)\b")
_FUND_NAME = re.compile(r"\b(ETF|ETFS|TR|TRUST|FD|FDS|FUND|FUNDS|ISHARES|PROSHARES|INDEX|PORTFOLIO)\b")


def classify_security(description: object, cusip: str = "", issuer_name: object = "") -> str:
    """One of option_call, option_put, debt, warrant, unit, right, preferred, adr,
    equity, fund, other.  ``fund`` is a row whose description names no share type and
    whose issuer name reads like a trust or fund (most ETFs: the description column
    holds a fragment of the fund's name)."""
    d = re.sub(r"\s+", " ", str(description or "").upper()).strip()
    c = normalize_cusip(cusip)
    if d == "CALL" or d.startswith("CALL "):
        return "option_call"
    if d == "PUT" or d.startswith("PUT "):
        return "option_put"
    # CUSIP convention: equity issue numbers (characters 7-8) are numeric, fixed income has a letter.
    if _DEBT.search(d) or (len(c) == 9 and not c[6:8].isdigit()):
        return "debt"
    if _WARRANT.search(d):
        return "warrant"
    if re.search(r"\bUNIT\b", d):
        return "unit"
    if re.search(r"\b(RIGHT|RIGHTS|RT)\b", d):
        return "right"
    if _PREFERRED.search(d):
        return "preferred"
    if _ADR.search(d):
        return "adr"
    if _EQUITY.search(d):
        return "equity"
    if _FUND_NAME.search(str(issuer_name or "").upper()) or re.search(r"\b(ETF|ETFS)\b", d):
        return "fund"
    return "other"


def cusip_quality(cusip: str, security_class: str) -> Tuple[str, bool]:
    """(check result, is a real CUSIP).  The SEC list gives each listed option a
    pseudo-CUSIP (issue number 90 for calls and 95 for puts, check digit copied from
    the underlying), which fails the check digit by construction; those rows are not
    mappable identifiers."""
    check = validate_cusip(cusip)
    if security_class in ("option_call", "option_put"):
        return check, False
    return check, check == CUSIP_OK
