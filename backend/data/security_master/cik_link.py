"""Issuer (SEC CIK) -> security links, and the rule for applying a CIK-keyed event to one security.

Why this exists. A Form 25 names an issuer by CIK and a class of security in
words. It has no CUSIP and no ticker. One CIK covers every security the issuer
has outstanding. Of the 18 distinct 25-NSE filings read for 2024-03-14/15,
only 5 named common stock or shares; the others named notes that matured, depositary
shares of preferred stock, SPAC units and an ETF. Resolving the CIK to "the issuer's stock" would mark
a company's common stock delisted because one of its notes matured.

So a link is not enough. An event is applied to a security only when the class
the notice names is that security's class.

Link evidence
-------------
A link row says: on ``observed_on`` the issuer ``cik`` had ``security_id``
outstanding, according to ``source``, first knowable on ``known_at``. Links are
dated observations, never timeless facts.

    source                        confidence   how it is made
    edgar_cover_page              strong       a filing's cover page states (class title, ticker,
                                               exchange) for the CIK, and that ticker resolves to
                                               exactly one security on the filing date from an
                                               OBSERVED (validated) ticker mapping
    edgar_cover_page              weak         same, but the ticker is only inferred on that date
    sec_company_tickers_exchange  strong       the SEC's current file; observed and knowable on the
                                               fetch date only, so it can never support an event
                                               dated before it was fetched
    issuer_name                   weak         the 13(f) list's issuer name equals the EDGAR name
    manual                        strong       a named reviewer attests it
    (any)                         rejected     a reviewer withdrew the pair

Weak links are listed as candidates and never applied.

The validation rule (``decide_link``)
-------------------------------------
For an event of issuer C dated E whose text names classes N, decided with what
was knowable on K:

1. Candidates: per security, the latest link of C with ``known_at <= K``,
   ``observed_on <= E`` and ``E - observed_on <= max_link_age_days`` (default 400:
   one annual-report cycle), the pair not rejected by K.
2. No candidate -> unresolved ``no_link``.
3. N cannot be read into classes (issuer-filed HTML with wrapped lines, empty
   text, an unrecognised word) -> unresolved ``class_text_not_machine_readable``.
4. For each named class, the strong candidates whose own class is the same
   (``security_class.same_class``): equal kind (equity, preferred, adr, ...);
   equal designator when both state one ("Class A"); when only one side states
   a designator, only if the issuer has exactly one known security of that
   kind, weak candidates and candidates of unknown class included in the count.
   Two candidates for one named class -> unresolved ``ambiguous_class``.
5. No named class matched a strong candidate -> unresolved
   ``no_linked_security_of_named_class`` (the usual outcome for notes, warrants
   and units of an issuer whose stock is the only security in the registry).
6. A match whose link names a different exchange than the event's exchange is
   dropped (``exchange_mismatch``): removal from one venue is not an event of a
   security the link shows on another.

Everything unresolved is returned with its candidate list and reason. The date
the applied evidence carries is ``max(event knowable date, link knowable date)``:
a link learned late makes the event knowable late, never early.

Applying a Form 25 (``apply_form25_notices``) keeps the existing meaning of a
Form 25 in the status store: ``delisted``, failure not confirmed. The rule
provision goes into the note. The evidence is dated by when the notice was
known (``sec_form25.form25_known_at``: the EDGAR acceptance time) and carries
the date the removal took effect (``sec_form25.form25_effective_date``: the
removal date the exchange states, else the filing date + 10 days). An amendment is never a delisting; one that says
the original was filed in error records ``active`` evidence for the same
securities.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from sqlalchemy.orm import Session

from data.research_db.guard import require_research_bind

from app.models.pit_evidence import CikSecurityLink
from app.models.security_master import Security
from data.providers.identifiers.sec_form25 import EFFECTIVE_AFTER_FILING_DAYS, form25_effective_date
from data.providers.identifiers.security_class import (UNKNOWN, SecurityClass, classes_named, classify_class,
                                                       same_class)
from data.security_master.adapters import _to_date
from data.security_master.identifiers import IdentifierType, ValidationStatus
from data.security_master.registry import ResolutionOutcome, SecurityRegistry
from data.security_master.status import HistoryStatus, StatusEvidence, StatusStore

DEFAULT_MAX_LINK_AGE_DAYS = 400
SOURCE_COVER, SOURCE_CURRENT, SOURCE_NAME, SOURCE_MANUAL = (
    "edgar_cover_page", "sec_company_tickers_exchange", "issuer_name", "manual")


class LinkConfidence(str, Enum):
    STRONG = "strong"
    WEAK = "weak"
    REJECTED = "rejected"


@dataclass(frozen=True)
class CikLink:
    cik: str
    security_id: str
    source: str
    confidence: LinkConfidence
    basis: str
    observed_on: date
    known_at: date
    class_text: str = ""
    ticker: str = ""
    exchange: str = ""
    reference: str = ""
    detail: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "confidence", LinkConfidence(self.confidence))
        cik = (self.cik or "").strip()
        if not cik.isdigit() or len(cik) > 10:
            raise ValueError(f"CIK must be up to 10 digits: {self.cik!r}")
        object.__setattr__(self, "cik", cik.zfill(10))
        if not (self.source or "").strip() or not (self.basis or "").strip():
            raise ValueError("source and basis are required")
        if self.known_at < self.observed_on and self.confidence is not LinkConfidence.REJECTED:
            raise ValueError("a link cannot be known before the date it was observed on")

    @property
    def security_class(self) -> SecurityClass:
        named = classes_named(self.class_text)
        return named[0] if named and len(named) == 1 else SecurityClass(UNKNOWN, "", self.class_text)

    @property
    def link_key(self) -> str:
        return "|".join([self.cik, self.security_id, self.source, self.confidence.value,
                         self.observed_on.isoformat(), self.reference])[:220]


def _to_link(r: CikSecurityLink) -> CikLink:
    return CikLink(cik=r.cik, security_id=r.security_id, source=r.source, confidence=LinkConfidence(r.confidence),
                   basis=r.basis, observed_on=r.observed_on, known_at=r.known_at, class_text=r.class_text or "",
                   ticker=r.ticker or "", exchange=r.exchange or "", reference=r.reference or "",
                   detail=r.detail or "")


class CikLinkStore:
    def __init__(self, session: Session) -> None:
        require_research_bind(session)       # never the production database
        self.session = session

    def record(self, link: CikLink) -> bool:
        """Append a link observation. False when the same observation is already stored."""
        if self.session.get(Security, link.security_id) is None:
            raise KeyError(f"unknown security_id {link.security_id!r}")
        if self.session.query(CikSecurityLink).filter_by(link_key=link.link_key).first() is not None:
            return False
        cls = link.security_class
        self.session.add(CikSecurityLink(
            cik=link.cik, security_id=link.security_id, source=link.source, confidence=link.confidence.value,
            basis=link.basis, observed_on=link.observed_on, known_at=link.known_at, class_text=link.class_text,
            class_kind=cls.kind, class_designator=cls.designator, ticker=link.ticker, exchange=link.exchange,
            reference=link.reference, detail=link.detail or None, link_key=link.link_key))
        self.session.flush()
        return True

    def reject(self, cik: str, security_id: str, known_at: date, actor: str, reason: str) -> bool:
        """A reviewer withdraws the pair from ``known_at`` on. Earlier rows stay."""
        if not (actor or "").strip() or not (reason or "").strip():
            raise ValueError("a rejection needs an actor and a reason")
        return self.record(CikLink(cik=cik, security_id=security_id, source=SOURCE_MANUAL,
                                   confidence=LinkConfidence.REJECTED, basis="reviewer_rejection",
                                   observed_on=known_at, known_at=known_at, reference=actor, detail=reason))

    def links(self, cik: str, knowledge_date: Optional[date] = None) -> List[CikLink]:
        """Every link row of an issuer knowable on ``knowledge_date``, oldest first."""
        q = self.session.query(CikSecurityLink).filter_by(cik=str(cik).zfill(10))
        if knowledge_date is not None:
            q = q.filter(CikSecurityLink.known_at <= knowledge_date)
        return [_to_link(r) for r in q.order_by(CikSecurityLink.observed_on, CikSecurityLink.id).all()]


# ---------------------------------------------------------------------------
# Proposing links
# ---------------------------------------------------------------------------

@dataclass
class LinkProposalReport:
    recorded: List[CikLink] = field(default_factory=list)
    unchanged: int = 0
    not_linked: List[Tuple[Any, str]] = field(default_factory=list)     # (source row, reason)


def _ticker_known_at(registry: SecurityRegistry, security_id: str, ticker: str, on: date,
                     status: ValidationStatus) -> Optional[date]:
    """Earliest date a ticker row of that status covering ``on`` was known."""
    dates = [m.known_at for m in registry.mappings_for(security_id, as_of=on)
             if m.id_type is IdentifierType.TICKER and m.value == ticker.upper() and m.validation_status is status]
    return min(dates) if dates else None


def _propose(session: Session, rows: Iterable[Any], *, source: str, on_of: Callable[[Any], date],
             knowable_of: Callable[[Any], date], class_of: Callable[[Any], str]) -> LinkProposalReport:
    registry, store, report = SecurityRegistry(session), CikLinkStore(session), LinkProposalReport()
    for row in rows:
        ticker = str(getattr(row, "ticker", "") or "").strip().upper()
        if not ticker:
            report.not_linked.append((row, "the source gives no ticker for this class"))
            continue
        on, knowable = on_of(row), knowable_of(row)
        res = registry.resolve(IdentifierType.TICKER, ticker, on, include_inferred=True)
        if res.outcome is ResolutionOutcome.RESOLVED:
            confidence, basis, status = LinkConfidence.STRONG, "ticker_observed_on_date", ValidationStatus.VALIDATED
        elif res.outcome is ResolutionOutcome.INFERRED:
            confidence, basis, status = LinkConfidence.WEAK, "ticker_inferred_on_date", ValidationStatus.INFERRED
        else:
            report.not_linked.append((row, f"ticker {ticker} on {on}: {res.outcome.value} ({res.reason_code})"))
            continue
        mapping_known = _ticker_known_at(registry, res.security_id, ticker, on, status) or knowable
        link = CikLink(cik=row.cik, security_id=res.security_id, source=source, confidence=confidence, basis=basis,
                       observed_on=on, known_at=max(knowable, mapping_known, on), class_text=class_of(row),
                       ticker=ticker, exchange=str(getattr(row, "exchange", "") or ""),
                       reference=str(getattr(row, "accession", "") or ""), detail=res.reason)
        if store.record(link):
            report.recorded.append(link)
        else:
            report.unchanged += 1
    return report


def propose_from_cover_pages(session: Session, rows: Iterable[Any]) -> LinkProposalReport:
    """``sec_issuer_facts.CoverPageSecurity`` rows -> links, joined by the ticker on the filing date.

    The link is knowable on the later of the filing's and the ticker mapping's
    knowable dates."""
    return _propose(session, rows, source=SOURCE_COVER, on_of=lambda r: _to_date(r.filed),
                    knowable_of=lambda r: _to_date(r.knowable_at), class_of=lambda r: r.class_title)


def propose_from_current_tickers(session: Session, rows: Iterable[Any],
                                 class_text_of: Optional[Callable[[str], str]] = None) -> LinkProposalReport:
    """``sec_issuer_facts.CurrentTickerRow`` rows -> links observed and knowable on the fetch date only.

    The file states no class. ``class_text_of(security_id)`` may supply one (for
    example the 13(f) list description of the security's CUSIP); without it the
    link's class is unknown and it can make an issuer's kind count ambiguous but
    can never match a named class."""
    report = _propose(session, rows, source=SOURCE_CURRENT, on_of=lambda r: _to_date(r.fetched),
                      knowable_of=lambda r: _to_date(r.knowable_at), class_of=lambda r: "")
    if class_text_of is None:
        return report
    store = CikLinkStore(session)
    for link in list(report.recorded):
        text = class_text_of(link.security_id) or ""
        if text:
            store.record(CikLink(**{**link.__dict__, "class_text": text, "basis": link.basis + "+class_from_13f",
                                    "reference": "class"}))
    return report


def _name_key(name: str) -> str:
    n = re.sub(r"[^A-Z0-9 ]+", " ", (name or "").upper())
    n = re.sub(r"\b(INCORPORATED|INC|CORPORATION|CORP|COMPANY|CO|LIMITED|LTD|PLC|LLC|LP|HOLDINGS|HLDGS|GROUP|GRP|"
               r"THE|NEW|DEL|DE|MD|NV|CL [A-Z])\b", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def propose_from_issuer_names(session: Session, mapping_records: Iterable[Any],
                              cik_names: Dict[str, str]) -> LinkProposalReport:
    """13(f) list records whose issuer name equals an EDGAR entity name -> WEAK links.

    A name match is a hint for a reviewer: names are abbreviated and truncated in
    the list and shared between unrelated issuers. These links are never applied."""
    registry, store, report = SecurityRegistry(session), CikLinkStore(session), LinkProposalReport()
    by_name: Dict[str, List[str]] = {}
    for cik, name in cik_names.items():
        if _name_key(name):
            by_name.setdefault(_name_key(name), []).append(str(cik).zfill(10))
    for rec in mapping_records:
        attrs = dict(getattr(rec, "attributes", None) or {})
        key = _name_key(str(attrs.get("issuer_name") or ""))
        ciks = by_name.get(key, [])
        if not key or len(ciks) != 1:
            if key and len(ciks) > 1:
                report.not_linked.append((rec, f"issuer name matches {len(ciks)} CIKs"))
            continue
        on = _to_date(rec.valid_to) or _to_date(rec.valid_from)
        known = _to_date(attrs.get("last_available_at")) or _to_date(rec.knowable_at)
        if on is None or known is None:
            continue
        res = registry.resolve(IdentifierType.CUSIP, str(rec.id_value), on)
        if res.outcome is not ResolutionOutcome.RESOLVED:
            report.not_linked.append((rec, f"CUSIP {rec.id_value}: {res.outcome.value}"))
            continue
        link = CikLink(cik=ciks[0], security_id=res.security_id, source=SOURCE_NAME, confidence=LinkConfidence.WEAK,
                       basis="issuer_name_equal", observed_on=on, known_at=max(known, on),
                       class_text=str(attrs.get("description") or ""), reference=str(attrs.get("last_quarter") or ""),
                       detail=f"13(f) list name {attrs.get('issuer_name')!r} = EDGAR name {cik_names[ciks[0]]!r}"
                       if ciks[0] in cik_names else "")
        if store.record(link):
            report.recorded.append(link)
        else:
            report.unchanged += 1
    return report


def record_manual_link(session: Session, *, cik: str, security_id: str, observed_on: date, known_at: date,
                       actor: str, class_text: str, reason: str, exchange: str = "") -> bool:
    if not (actor or "").strip() or not (reason or "").strip():
        raise ValueError("a manual link needs an actor and a reason")
    return CikLinkStore(session).record(CikLink(
        cik=cik, security_id=security_id, source=SOURCE_MANUAL, confidence=LinkConfidence.STRONG,
        basis="reviewer_attested", observed_on=observed_on, known_at=known_at, class_text=class_text,
        exchange=exchange, reference=actor, detail=reason))


# ---------------------------------------------------------------------------
# The validation rule
# ---------------------------------------------------------------------------

def exchange_code(name: str) -> str:
    """A venue code for an exchange name as the cover page or a Form 25 writes it; "" when unknown."""
    n = re.sub(r"[^A-Z]", "", (name or "").upper())
    if not n:
        return ""
    if "ARCA" in n:
        return "ARCA"
    if "NYSEAMER" in n or "NYSEMKT" in n or "AMERICANSTOCK" in n:
        return "AMER"
    if "NASDAQ" in n:
        return "NASDAQ"
    if n == "NYSE" or "NEWYORKSTOCKEXCHANGE" in n:
        return "NYSE"
    if "CBOE" in n or "BZX" in n or "BATS" in n:
        return "CBOE"
    return ""


@dataclass(frozen=True)
class LinkMatch:
    security_id: str
    rule: str                   # class_and_designator | sole_security_of_kind
    named_class: SecurityClass
    link: CikLink


@dataclass(frozen=True)
class LinkDecision:
    cik: str
    event_date: date
    knowledge_date: date
    matches: Tuple[LinkMatch, ...]
    reason_code: str            # linked | no_link | class_text_not_machine_readable | ambiguous_class | ...
    reason: str
    candidates: Tuple[CikLink, ...]

    @property
    def linked(self) -> bool:
        return bool(self.matches)

    def __bool__(self) -> bool:
        raise TypeError("a LinkDecision is not a boolean: read .linked and .reason")


def decide_link(session: Session, *, cik: str, class_text: str, event_date: date, knowledge_date: date,
                exchange_name: str = "", classes_delimited: bool = True,
                max_link_age_days: int = DEFAULT_MAX_LINK_AGE_DAYS) -> LinkDecision:
    """Which securities, if any, an event of issuer ``cik`` about ``class_text`` may be applied to.
    See the module docstring for the rule."""
    cik = str(cik).zfill(10)
    rows = CikLinkStore(session).links(cik, knowledge_date)
    rejected = {r.security_id for r in rows if r.confidence is LinkConfidence.REJECTED}
    latest: Dict[str, CikLink] = {}
    for r in rows:
        if r.confidence is LinkConfidence.REJECTED or r.security_id in rejected:
            continue
        if r.observed_on > event_date or (event_date - r.observed_on).days > max_link_age_days:
            continue
        cur = latest.get(r.security_id)
        # the latest observation wins; among rows of one date a strong one, then one that states a class
        rank = (r.observed_on, r.confidence is LinkConfidence.STRONG, r.security_class.known)
        if cur is None or rank > (cur.observed_on, cur.confidence is LinkConfidence.STRONG, cur.security_class.known):
            latest[r.security_id] = r
    cands = tuple(sorted(latest.values(), key=lambda r: r.security_id))

    def unresolved(code: str, why: str) -> LinkDecision:
        return LinkDecision(cik, event_date, knowledge_date, (), code, why, cands)

    if not cands:
        why = (f"no link of CIK {cik} is knowable on {knowledge_date}, observed on or before {event_date} "
               f"and within {max_link_age_days} days of it")
        return unresolved("no_link", why)
    named = classes_named(class_text, delimited=classes_delimited)
    if named is None:
        return unresolved("class_text_not_machine_readable",
                          f"the class text {class_text[:120]!r} cannot be read into classes; nothing is guessed")
    strong = [c for c in cands if c.confidence is LinkConfidence.STRONG]
    event_exchange = exchange_code(exchange_name)
    matches: List[LinkMatch] = []
    dropped: List[str] = []
    for nc in named:
        # how many securities of this kind could the issuer have, as far as we know
        n_kind = sum(1 for c in cands if c.security_class.kind in (nc.kind, UNKNOWN))
        hits = [c for c in strong if same_class(nc, c.security_class, sole_of_kind=(n_kind == 1))]
        if len(hits) > 1:
            return unresolved("ambiguous_class",
                              f"{len(hits)} linked securities match the named class {nc.text!r}: "
                              f"{', '.join(h.security_id for h in hits)}")
        for h in hits:
            link_exchange = exchange_code(h.exchange)
            if event_exchange and link_exchange and event_exchange != link_exchange:
                dropped.append(f"{h.security_id} is linked on {link_exchange}, the event is on {event_exchange}")
                continue
            both = bool(nc.designator and h.security_class.designator)
            matches.append(LinkMatch(h.security_id, "class_and_designator" if both else "sole_security_of_kind", nc, h))
    if len({m.security_id for m in matches}) != len(matches):
        return unresolved("ambiguous_class", "one linked security matches two of the named classes")
    if not matches:
        if dropped:
            return unresolved("exchange_mismatch", "; ".join(dropped))
        kinds = ", ".join(sorted({f"{n.kind}{' ' + n.designator if n.designator else ''}" for n in named}))
        return unresolved("no_linked_security_of_named_class",
                          f"the event names {kinds}; no strongly linked security of CIK {cik} is of that class")
    return LinkDecision(cik, event_date, knowledge_date, tuple(matches), "linked",
                        "; ".join(f"{m.security_id} by {m.rule} ({m.link.source} {m.link.observed_on})" for m in matches),
                        cands)


# ---------------------------------------------------------------------------
# Applying Form 25 notices
# ---------------------------------------------------------------------------

@dataclass
class Form25ApplyReport:
    applied: List[Tuple[str, str, str]] = field(default_factory=list)       # (accession, security_id, status)
    unresolved: List[Tuple[Any, LinkDecision]] = field(default_factory=list)
    skipped: List[Tuple[Any, str]] = field(default_factory=list)            # (notice, reason)
    unchanged: int = 0


def status_evidence_from_form25(notice: Any, match: LinkMatch, *,
                                treat_exchange_initiated_as_failure: bool = False) -> StatusEvidence:
    """Status evidence for one matched security. ``delisted``, never a terminal value.

    ``failure_confirmed`` stays False unless the caller decides that an
    exchange-initiated removal ((b)) is a confirmed failure."""
    knowable = _to_date(notice.knowable_at)
    evidence_date = max(knowable, match.link.known_at)
    prov = notice.provision
    source = f"edgar_form25_body:{notice.form}:{notice.accession}"[:200]
    if notice.is_amendment:
        return StatusEvidence(
            HistoryStatus.ACTIVE, source, evidence_date,
            note=f"{notice.form}: the exchange states the original notice was filed in error; "
                 f"the class remains listed. Link: {match.rule} via {match.link.source}")
    effective_ts, basis = form25_effective_date(notice)
    effective = _to_date(effective_ts)
    failure = bool(treat_exchange_initiated_as_failure and prov is not None and prov.code == "b")
    when = ("the stated removal date" if basis == "stated_removal_date" else
            f"the filing date + {EFFECTIVE_AFTER_FILING_DAYS} days (no removal date read; 17 CFR 240.12d2-2(d)(1))")
    note = (f"{notice.form} {prov.cfr if prov else 'provision not read'}: "
            f"{prov.meaning if prov else 'filed by the ' + notice.initiated_by}; initiated by {notice.initiated_by}; "
            f"known from the EDGAR acceptance time ({notice.accepted}); effective date is {when}; "
            f"class {match.named_class.text!r} matched by {match.rule} via {match.link.source} "
            f"observed {match.link.observed_on}; failure {'set by caller policy' if failure else 'not confirmed'}")
    return StatusEvidence(HistoryStatus.DELISTED, source, evidence_date, effective_date=effective, note=note,
                          failure_confirmed=failure)


def apply_form25_notices(session: Session, notices: Iterable[Any], *, knowledge_date: Optional[date] = None,
                         max_link_age_days: int = DEFAULT_MAX_LINK_AGE_DAYS,
                         treat_exchange_initiated_as_failure: bool = False) -> Form25ApplyReport:
    """Record ``sec_form25.Form25Notice`` objects against the securities ``decide_link`` allows.

    ``knowledge_date`` (default: no limit) restricts links to those knowable then.
    Idempotent: a notice already recorded for a security is counted as unchanged."""
    from app.models.security_master import SecurityStatusEvidence

    store, report = StatusStore(session), Form25ApplyReport()
    for n in notices:
        if not n.issuer_cik or n.knowable_at is None:
            report.skipped.append((n, "no issuer CIK or filing date"))
            continue
        if n.is_amendment and not n.withdraws_original:
            report.skipped.append((n, "amendment: not a delisting; review against the original"))
            continue
        knowable = _to_date(n.knowable_at)
        event = _to_date(n.removal_date) or _to_date(n.filed)
        decision = decide_link(
            session, cik=n.issuer_cik, class_text=n.class_text, event_date=min(event, _to_date(n.filed)),
            knowledge_date=knowledge_date or date.max, exchange_name=n.exchange_name,
            classes_delimited="class_list_not_delimited" not in n.problems, max_link_age_days=max_link_age_days)
        if not decision.linked:
            report.unresolved.append((n, decision))
            continue
        for m in decision.matches:
            ev = status_evidence_from_form25(
                n, m, treat_exchange_initiated_as_failure=treat_exchange_initiated_as_failure)
            assert ev.evidence_date >= knowable
            exists = (session.query(SecurityStatusEvidence)
                      .filter_by(security_id=m.security_id, evidence_source=ev.evidence_source,
                                 status=ev.status.value).first())
            if exists is not None:
                report.unchanged += 1
                continue
            store.record(m.security_id, ev)
            report.applied.append((n.accession, m.security_id, ev.status.value))
    return report
