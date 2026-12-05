"""Identifier-mapping boundary between discovery and the security master.

Discovery (SEC 13F security lists, OpenFIGI lookups, mapping validation) is
built elsewhere. This module is the only thing the security master needs from
it: a stream of ``IdentifierMapping`` rows. Anything that can produce them
satisfies ``IdentifierMappingSource``; no HTTP client or parser lives here.

One row says: "identifier ``value`` of type ``id_type`` referred to the
security the producer calls ``subject_key`` from ``valid_from`` to ``valid_to``
(inclusive, ``None`` = open), we learned that on ``known_at`` from ``source``,
and its validation state is ``validation_status``".

``subject_key`` is the producer's own grouping key (for example
``"cusip:037833100"``). Rows that share it describe the same security. It is
never used as an identifier by the registry, only to group one delivery.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Iterable, Optional, Protocol, runtime_checkable


class IdentifierType(str, Enum):
    FIGI = "figi"
    CUSIP = "cusip"
    CIK = "cik"
    TICKER = "ticker"
    VENDOR_ASSET = "vendor_asset"   # "<vendor>:<the vendor's own asset id>", e.g. alpaca:<uuid>


# Security-level identifiers. Only these can cause an ID to be created.
# A CIK identifies an issuer (several share classes share one), and a ticker is
# reused and renamed, so neither can create an ID by itself. A vendor asset id is
# one vendor's private key: it corroborates a security that already exists, it
# cannot create one, and it says nothing about any date before it was observed.
STRONG_IDENTIFIER_TYPES = frozenset({IdentifierType.FIGI, IdentifierType.CUSIP})


class ValidationStatus(str, Enum):
    VALIDATED = "validated"
    UNVALIDATED = "unvalidated"
    REJECTED = "rejected"
    # Not observed on these dates: inferred between or beside dated observations
    # (data.security_master.ticker_intervals). Never treated as validated.
    INFERRED = "inferred"


_CUSIP_SPECIAL = {"*": 36, "@": 37, "#": 38}
_VENDOR_ASSET_RE = re.compile(r"^([a-z][a-z0-9_]{1,15}):([A-Za-z0-9][A-Za-z0-9._-]{0,47})$")


def cusip_check_digit(base8: str) -> int:
    """Check digit for the first 8 characters of a CUSIP (modulus 10 double-add-double)."""
    total = 0
    for i, ch in enumerate(base8):
        if ch.isdigit():
            v = int(ch)
        elif ch.isalpha():
            v = ord(ch) - ord("A") + 10
        elif ch in _CUSIP_SPECIAL:
            v = _CUSIP_SPECIAL[ch]
        else:
            raise ValueError(f"invalid CUSIP character {ch!r}")
        if i % 2 == 1:
            v *= 2
        total += v // 10 + v % 10
    return (10 - total % 10) % 10


def normalise_identifier(id_type: IdentifierType, value: str) -> str:
    """Canonical form of an identifier; raises ``ValueError`` when malformed."""
    if id_type is IdentifierType.VENDOR_ASSET:
        m = _VENDOR_ASSET_RE.match((value or "").strip().lower())
        if not m:
            raise ValueError(f"vendor asset id must be '<vendor>:<id>' (lower-case vendor, id without spaces): {value!r}")
        return f"{m.group(1)}:{m.group(2)}"
    v = (value or "").strip().upper()
    if not v:
        raise ValueError(f"empty {id_type.value} value")
    if id_type is IdentifierType.TICKER:
        if any(c.isspace() for c in v):
            raise ValueError(f"ticker contains whitespace: {value!r}")
        return v
    if id_type is IdentifierType.CIK:
        if not v.isdigit() or len(v) > 10:
            raise ValueError(f"CIK must be up to 10 digits: {value!r}")
        return v.zfill(10)  # same form as SECProvider.get_cik
    if id_type is IdentifierType.CUSIP:
        if len(v) != 9:
            raise ValueError(f"CUSIP must be 9 characters: {value!r}")
        if not v[8].isdigit() or cusip_check_digit(v[:8]) != int(v[8]):
            raise ValueError(f"CUSIP check digit does not match: {value!r}")
        return v
    if id_type is IdentifierType.FIGI:
        if len(v) != 12 or not v.isalnum() or v[2] != "G":
            raise ValueError(f"FIGI must be 12 alphanumeric characters with 'G' third: {value!r}")
        return v
    raise ValueError(f"unsupported identifier type {id_type!r}")


@dataclass(frozen=True)
class IdentifierMapping:
    subject_key: str
    id_type: IdentifierType
    value: str
    known_at: date
    source: str
    validation_status: ValidationStatus
    valid_from: Optional[date] = None
    valid_to: Optional[date] = None
    exchange: Optional[str] = None      # tickers only

    def __post_init__(self) -> None:
        object.__setattr__(self, "id_type", IdentifierType(self.id_type))
        object.__setattr__(self, "validation_status", ValidationStatus(self.validation_status))
        object.__setattr__(self, "value", normalise_identifier(self.id_type, self.value))
        if not (self.subject_key or "").strip():
            raise ValueError("subject_key is required")
        if not (self.source or "").strip():
            raise ValueError("source is required")
        if not isinstance(self.known_at, date):
            raise ValueError("known_at must be a date")
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise ValueError("valid_to is before valid_from")
        exch = (self.exchange or "").strip().upper()
        if exch and self.id_type is not IdentifierType.TICKER:
            raise ValueError("exchange applies to ticker mappings only")
        object.__setattr__(self, "exchange", exch or None)
        # An inferred interval is a ticker-only notion (ticker_intervals). A FIGI,
        # CUSIP, CIK or vendor id is either observed or it is not.
        if self.validation_status is ValidationStatus.INFERRED and self.id_type is not IdentifierType.TICKER:
            raise ValueError("only a ticker mapping can be inferred")
        # A vendor asset id says nothing about any date before it was observed.
        if self.id_type is IdentifierType.VENDOR_ASSET and (self.valid_from is None or self.valid_from < self.known_at):
            raise ValueError("a vendor asset id mapping must start on or after the date it was observed (known_at)")

    @property
    def mapping_key(self) -> str:
        """Identity of the mapping across versions (a later version may change
        ``valid_to`` or ``validation_status``, never these parts)."""
        return "|".join([
            self.id_type.value, self.value, self.exchange or "",
            self.valid_from.isoformat() if self.valid_from else "",
        ])

    def covers(self, on: date) -> bool:
        return (self.valid_from is None or self.valid_from <= on) and (self.valid_to is None or on <= self.valid_to)

    def overlaps(self, valid_from: Optional[date], valid_to: Optional[date]) -> bool:
        starts_before_other_ends = valid_to is None or self.valid_from is None or self.valid_from <= valid_to
        other_starts_before_end = self.valid_to is None or valid_from is None or valid_from <= self.valid_to
        return starts_before_other_ends and other_starts_before_end


@runtime_checkable
class IdentifierMappingSource(Protocol):
    """Anything that yields identifier mappings (the discovery side's output)."""

    def iter_mappings(self) -> Iterable[IdentifierMapping]:
        ...
