"""Price-bar fingerprint: secondary validation only.

What it is for
--------------
Confirming that two price series are the same security, and noticing that a
ticker at a vendor now returns a different security than it used to.

What it is not
--------------
An identifier. It never resolves an identifier to an ID, never creates an ID
and never merges two IDs. A match corroborates a mapping that already exists;
a mismatch raises a review flag for a person. ``IdentifierType`` has no
fingerprint member and the registry has no lookup by fingerprint.

Exact definition (``qt-fp-v1``)
-------------------------------
Input: the raw, unadjusted daily bars of ONE vendor series, exactly as the
vendor published them. Take the 20 bars with the earliest dates
(``FINGERPRINT_BARS``). For each, in ascending date order, one line:

    YYYY-MM-DD|open|high|low|close|volume

* date    the vendor's trading date, ISO format
* prices  the vendor's value rounded half-even to 4 decimals, always printed
          with 4 decimals (``12.5`` -> ``12.5000``)
* volume  the vendor's value rounded half-even to a whole number

The digest is the SHA-256 hex of ``"qt-fp-v1\\n"`` followed by the 20 lines
joined with ``"\\n"`` (UTF-8). The vendor name is stored next to the digest but
is not hashed, so the same bars from two vendors give the same digest.

Fewer than 20 bars: no digest is produced (``complete=False``). Every
comparison involving an incomplete fingerprint is ``inconclusive``; a short
series can neither corroborate nor contradict. A bar with a null or
non-finite field among the first 20, or a duplicated date, is an error: bars
are never skipped, because skipping would shift the window.

Why adjusted prices cannot be used
----------------------------------
An adjusted series is recomputed backwards after every split and every
dividend: the vendor multiplies all earlier bars by a new factor. The first 20
bars of an adjusted series therefore change each time the company pays a
dividend, so the digest of the same security would change several times a year
and every comparison would report a mismatch. Raw bars are what actually
traded on those days and do not change afterwards (a genuine vendor
restatement is the exception, and is itself worth a review).

Limits
------
* Vendors disagree on volume and occasionally on prices, so a mismatch between
  different vendors is ``inconclusive``; only a same-vendor mismatch is flagged.
* Checking a new download against a stored fingerprint is done by containment
  (every stored line must appear in the new series), so a vendor extending
  history further back does not cause a false mismatch.
* If a vendor splices a new company's bars onto the end of an old ticker's
  history, the first 20 bars are unchanged and this check does not see it.
* Two securities with identical first 20 raw bars (dual share classes can come
  close) would match; that is why a match only corroborates.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from enum import Enum
from typing import List, Optional, Sequence, Tuple

from sqlalchemy.orm import Session

from app.models.security_master import Security, SecurityPriceFingerprint, SecurityReviewFlag
from data.security_master.raw_prices import RawBar
from data.research_db.guard import require_research_bind

FINGERPRINT_ALGO = "qt-fp-v1"
FINGERPRINT_BARS = 20
FLAG_FINGERPRINT_MISMATCH = "fingerprint_mismatch"

_PRICE_Q = Decimal("0.0001")
_VOLUME_Q = Decimal("1")


class FingerprintError(ValueError):
    """The bars cannot be fingerprinted (null field or duplicate date in the window)."""


class FingerprintOutcome(str, Enum):
    MATCH = "match"
    MISMATCH = "mismatch"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True)
class PriceFingerprint:
    source: str
    n_bars: int                         # bars available, capped at FINGERPRINT_BARS
    complete: bool
    digest: Optional[str]               # None unless complete
    first_bar_date: Optional[date]
    last_bar_date: Optional[date]
    lines: Tuple[str, ...]              # canonical lines (all of them when complete)
    algo: str = FINGERPRINT_ALGO


@dataclass(frozen=True)
class FingerprintComparison:
    outcome: FingerprintOutcome
    reason: str


@dataclass(frozen=True)
class FingerprintCheck:
    outcome: FingerprintOutcome
    reason: str
    registered: bool = False            # a new fingerprint was stored
    flagged: bool = False               # a review flag was raised


def _num(value: float, quantum: Decimal, what: str, bar_date: date) -> Decimal:
    if value is None or not math.isfinite(float(value)):
        raise FingerprintError(f"bar {bar_date}: {what} is null or not finite")
    return Decimal(repr(float(value))).quantize(quantum, rounding=ROUND_HALF_EVEN)


def canonical_line(bar: RawBar) -> str:
    prices = [f"{_num(v, _PRICE_Q, n, bar.bar_date):.4f}"
              for n, v in (("open", bar.open), ("high", bar.high), ("low", bar.low), ("close", bar.close))]
    volume = str(int(_num(bar.volume, _VOLUME_Q, "volume", bar.bar_date)))
    return "|".join([bar.bar_date.isoformat(), *prices, volume])


def _digest(lines: Sequence[str]) -> str:
    return hashlib.sha256((FINGERPRINT_ALGO + "\n" + "\n".join(lines)).encode("utf-8")).hexdigest()


def compute_fingerprint(bars: Sequence[RawBar], source: str) -> PriceFingerprint:
    """Fingerprint of the first 20 raw bars of a series (see module docstring)."""
    ordered = sorted(bars, key=lambda b: b.bar_date)
    window = ordered[:FINGERPRINT_BARS]
    dates = [b.bar_date for b in window]
    if len(set(dates)) != len(dates):
        raise FingerprintError("duplicate bar date in the fingerprint window")
    lines = tuple(canonical_line(b) for b in window)
    complete = len(window) == FINGERPRINT_BARS
    return PriceFingerprint(
        source=source, n_bars=len(window), complete=complete,
        digest=_digest(lines) if complete else None,
        first_bar_date=dates[0] if dates else None,
        last_bar_date=dates[-1] if dates else None,
        lines=lines,
    )


def compare_fingerprints(a: PriceFingerprint, b: PriceFingerprint) -> FingerprintComparison:
    """Compare two fingerprints. A result is advice for a reviewer, nothing more."""
    if not (a.complete and b.complete):
        return FingerprintComparison(FingerprintOutcome.INCONCLUSIVE,
                                     f"fewer than {FINGERPRINT_BARS} bars ({a.n_bars} and {b.n_bars})")
    if a.algo != b.algo:
        return FingerprintComparison(FingerprintOutcome.INCONCLUSIVE, "different fingerprint algorithms")
    if a.digest == b.digest:
        return FingerprintComparison(FingerprintOutcome.MATCH, "identical first 20 raw bars")
    if a.source != b.source:
        return FingerprintComparison(FingerprintOutcome.INCONCLUSIVE,
                                     f"digests differ across vendors ({a.source} vs {b.source})")
    if a.first_bar_date != b.first_bar_date:
        return FingerprintComparison(FingerprintOutcome.INCONCLUSIVE,
                                     "series start on different dates; check containment against the bars")
    return FingerprintComparison(FingerprintOutcome.MISMATCH,
                                 f"same vendor and start date, different first {FINGERPRINT_BARS} raw bars")


def check_series(stored: PriceFingerprint, bars: Sequence[RawBar], source: str) -> FingerprintComparison:
    """Does a freshly downloaded series still contain the stored fingerprint bars?"""
    if not stored.complete:
        return FingerprintComparison(FingerprintOutcome.INCONCLUSIVE, "stored fingerprint is incomplete")
    if len(bars) < FINGERPRINT_BARS:
        return FingerprintComparison(FingerprintOutcome.INCONCLUSIVE,
                                     f"series has {len(bars)} bars, fewer than {FINGERPRINT_BARS}")
    by_date = {}
    for b in bars:
        if b.bar_date in by_date:
            raise FingerprintError(f"duplicate bar date {b.bar_date}")
        by_date[b.bar_date] = b
    missing: List[str] = []
    changed: List[str] = []
    for line in stored.lines:
        d = date.fromisoformat(line.split("|", 1)[0])
        if d not in by_date:
            missing.append(d.isoformat())
        elif canonical_line(by_date[d]) != line:
            changed.append(d.isoformat())
    if not missing and not changed:
        return FingerprintComparison(FingerprintOutcome.MATCH, "series contains the stored first 20 raw bars")
    if source != stored.source:
        return FingerprintComparison(FingerprintOutcome.INCONCLUSIVE,
                                     f"differs from a fingerprint taken at another vendor ({stored.source})")
    parts = []
    if missing:
        parts.append(f"{len(missing)} stored bars absent (first {missing[0]})")
    if changed:
        parts.append(f"{len(changed)} stored bars have different values (first {changed[0]})")
    return FingerprintComparison(FingerprintOutcome.MISMATCH, "; ".join(parts))


class FingerprintStore:
    def __init__(self, session: Session) -> None:
        require_research_bind(session)       # never the production database
        self.session = session

    def get(self, security_id: str, source: str) -> Optional[PriceFingerprint]:
        r = (self.session.query(SecurityPriceFingerprint)
             .filter_by(security_id=security_id, source=source, algo=FINGERPRINT_ALGO).first())
        if r is None:
            return None
        return PriceFingerprint(source=r.source, n_bars=r.n_bars, complete=True, digest=r.digest,
                                first_bar_date=r.first_bar_date, last_bar_date=r.last_bar_date,
                                lines=tuple(r.payload.split("\n")), algo=r.algo)

    def verify_or_register(self, security_id: str, source: str, bars: Sequence[RawBar]) -> FingerprintCheck:
        """Check a raw series for an EXISTING security against its fingerprint.

        The security must already exist: it was created from a validated
        identifier, not from this call. With no stored fingerprint and at
        least 20 bars the fingerprint is registered. With one stored, the
        series is checked; a mismatch raises a review flag and changes nothing
        else (no ID is created, merged or re-pointed, no mapping is touched)."""
        if self.session.get(Security, security_id) is None:
            raise KeyError(f"unknown security_id {security_id!r}: a fingerprint cannot create a security")
        stored = self.get(security_id, source)
        if stored is None:
            fp = compute_fingerprint(bars, source)
            if not fp.complete:
                return FingerprintCheck(FingerprintOutcome.INCONCLUSIVE,
                                        f"only {fp.n_bars} bars: fingerprint needs {FINGERPRINT_BARS}")
            self.session.add(SecurityPriceFingerprint(
                security_id=security_id, source=source, algo=fp.algo, digest=fp.digest, n_bars=fp.n_bars,
                first_bar_date=fp.first_bar_date, last_bar_date=fp.last_bar_date, payload="\n".join(fp.lines),
            ))
            self.session.flush()
            return FingerprintCheck(FingerprintOutcome.INCONCLUSIVE,
                                    "no earlier fingerprint to compare with; registered", registered=True)
        cmp = check_series(stored, bars, source)
        if cmp.outcome is FingerprintOutcome.MISMATCH:
            self.session.add(SecurityReviewFlag(
                security_id=security_id, kind=FLAG_FINGERPRINT_MISMATCH, source=source,
                detail=f"{source} series no longer matches the stored fingerprint: {cmp.reason}",
            ))
            self.session.flush()
            return FingerprintCheck(cmp.outcome, cmp.reason, flagged=True)
        return FingerprintCheck(cmp.outcome, cmp.reason)
