"""Terminal value evidence: what a holder received when a security ended.

The status store reports a terminal return on one of three bases, in a fixed
priority order (``status.TERMINAL_BASIS_PRIORITY``: verified delisting return,
final trading price, shareholder recovery value) or says ``unavailable``. Until
now every such value was recorded by hand. This module produces them from
sources, as dated records, and feeds the ones that pass an explicit policy to
the status store. It changes neither the priority order nor the rule that an
unknown outcome is ``unavailable`` and never assumed.

Sources (what was read is in the PR description)
------------------------------------------------
1. **Final trading price, derived from the raw price store's own last bar.**
   ``derive_final_trading_price``. A derivation, labelled as one
   (``verification = derived``, source ``derived:raw_store_last_bar:<series>``).
   Produced only when the security is already terminal by *independent*
   evidence, bars have stopped for ``quiet_days``, and (by default) the status
   is not a confirmed failure. Knowable on the later of the terminal evidence
   date and last bar + ``quiet_days``.

   Consequence for the priority order, which is not changed: ``final_trading_price``
   outranks ``shareholder_recovery_value``, and the return of a final trading
   price is ``price / last raw close - 1``. For a price that IS the last raw close
   that is 0.0 by construction. So with this producer on, a security that has a
   derived final price reports a terminal return of exactly 0 ("the holder got
   out at the last close") and any recovery value recorded for it is not the
   one reported. So the producer stands down when a recovery-value record of
   the security is known on the date it would apply, whether already in the
   status store or among the records being applied
   (``FinalPricePolicy.yield_to_recovery_value`` and
   ``TerminalApplyPolicy.derived_yields_to_recovery_value``, both on by
   default). A recovery value learned only after a derived price was applied
   does not remove it (rows are append-only); switch the derivation off to
   re-run without it.

2. **Cash consideration stated in an exchange's Form 25-NSE notice.**
   ``terminal_evidence_from_form25``. For a 12d2-2(a)(3) removal the exchange's
   exhibit sometimes says "Each share of X Common Stock was exchanged for USD
   7.60 in cash." It is free text; the parser accepts one sentence, one money
   amount and nothing else (``sec_form25.parse_cash_terms``). Of the 5 distinct
   (a)(3) notices read for 2024-03-14/15, one stated cash terms in that form and
   was parsed (50.00 per share); the Nasdaq exhibits read were empty.
   ``verification = official_text_parsed``.
   Stock and mixed terms are not parsed. 8-K and DEFM14A bodies state terms in
   prose only and are not parsed at all.

3. **Vendor merger corporate actions** (Alpaca ``cash_mergers``,
   ``stock_mergers``, ``stock_and_cash_mergers``, already mapped to
   ``CorporateActionRecord`` by ``alpaca_actions``).
   ``terminal_evidence_from_merger_actions``. Cash is used as stated. A stock
   component is valued at ``ratio x acquirer raw close on the effective date``
   and only when that bar exists in the same raw series; otherwise no value is
   produced. ``verification = vendor_stated``. The vendor gives no announcement
   date, so ``known_at`` is the action's own ``known_at`` (first observed, or
   the effective-date upper bound) and never earlier than the effective date
   for a stock component.

4. **Bankruptcy outcomes: no source.** No free, official, machine-readable
   source states what equity holders recovered. An 8-K item 1.03 dates a
   bankruptcy filing (``sec_issuer_facts.parse_submission_events``) and says
   nothing about recovery; plans of reorganisation are court documents. A
   bankrupt security's terminal return therefore stays ``unavailable`` unless a
   reviewer records one (``Verification.MANUAL``).

Applying (``apply_terminal_evidence``)
--------------------------------------
Every record is stored in ``pit_terminal_evidence`` whether or not it is
applied. A record becomes status evidence only if:

* its verification is accepted by the policy (default: corroborated, manual,
  official_text_parsed, vendor_stated, and derived when the switch is on)
* a price-like value is within ``plausible_ratio`` of the last raw close when
  there is one (default 0.2x to 5x; outside it the value is probably on another
  share basis and is held for review)
* it does not contradict the current status (merger evidence is not applied to
  a bankrupt security; a derived price needs a terminal status)

Nothing is written for a security with no accepted record: its terminal return
stays ``unavailable``.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from enum import Enum
from typing import Any, Callable, Iterable, List, Optional, Tuple

from sqlalchemy.orm import Session

from data.research_db.guard import require_research_bind

from app.models.pit_evidence import TerminalEvidenceRow
from app.models.security_master import Security, SecurityStatusEvidence
from data.providers.identifiers.sec_form25 import parse_cash_terms
from data.security_master.adapters import _to_date
from data.security_master.corporate_actions import ActionType
from data.security_master.identifiers import IdentifierType
from data.security_master.raw_prices import RawPriceStore
from data.security_master.registry import ResolutionOutcome, SecurityRegistry
from data.security_master.status import (TERMINAL_STATUSES, HistoryStatus, StatusEvidence, StatusStore,
                                         TerminalReturnBasis)

DERIVED_SOURCE_PREFIX = "derived:raw_store_last_bar"
FORM25_SOURCE = "edgar_form25_body:EX-99.25"
STATUS_SOURCE_PREFIX = "terminal"

# What was looked for and not found, kept next to the code that would have used it.
BANKRUPTCY_OUTCOME_SOURCES = (
    ("SEC 8-K item 1.03", "dates a bankruptcy or receivership filing; no recovery amount"),
    ("SEC Form 25 / 25-NSE", "removal from listing; (b) gives no reason and no value"),
    ("court dockets (PACER)", "the plan states recoveries; paid access, PDF, not machine-readable"),
    ("vendor corporate actions", "no bankruptcy type in the Alpaca corporate-actions response"),
)


class Verification(str, Enum):
    DERIVED = "derived"
    OFFICIAL_TEXT = "official_text_parsed"
    VENDOR_STATED = "vendor_stated"
    CORROBORATED = "corroborated"
    MANUAL = "manual"


@dataclass(frozen=True)
class TerminalEvidence:
    security_id: str
    source: str
    basis: TerminalReturnBasis
    status: HistoryStatus                    # the terminal status this evidence belongs to
    verification: Verification
    known_at: date
    effective_date: Optional[date] = None
    value_per_share: Optional[float] = None
    stated_return: Optional[float] = None
    reference_price: Optional[float] = None  # last raw close when the record was made (information only)
    reference_date: Optional[date] = None
    cash_per_share: Optional[float] = None
    stock_ratio: Optional[float] = None
    stock_reference_price: Optional[float] = None
    counterparty: Optional[str] = None
    reference: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "basis", TerminalReturnBasis(self.basis))
        object.__setattr__(self, "status", HistoryStatus(self.status))
        object.__setattr__(self, "verification", Verification(self.verification))
        if self.status not in TERMINAL_STATUSES:
            raise ValueError(f"terminal evidence needs a terminal status, not {self.status.value}")
        if not (self.source or "").strip():
            raise ValueError("source is required")
        if self.basis in (TerminalReturnBasis.UNAVAILABLE, TerminalReturnBasis.NOT_APPLICABLE):
            raise ValueError("an unavailable outcome is not evidence: record nothing")
        if self.basis is TerminalReturnBasis.VERIFIED_DELISTING_RETURN:
            if self.stated_return is None or self.stated_return < -1.0 or self.value_per_share is not None:
                raise ValueError("verified_delisting_return needs stated_return >= -1 and no per-share value")
            if self.verification not in (Verification.MANUAL, Verification.CORROBORATED):
                raise ValueError("a verified delisting return must be manual or corroborated")
        else:
            v = self.value_per_share
            if v is None or v < 0 or self.stated_return is not None:
                raise ValueError(f"{self.basis.value} needs value_per_share >= 0 and no stated return")
            if self.basis is TerminalReturnBasis.FINAL_TRADING_PRICE and v <= 0:
                raise ValueError("final_trading_price must be > 0")

    @property
    def evidence_key(self) -> str:
        value = self.stated_return if self.value_per_share is None else self.value_per_share
        return "|".join([self.security_id, self.source, self.basis.value, self.reference,
                         self.effective_date.isoformat() if self.effective_date else "", repr(value)])[:260]


def _to_evidence(r: TerminalEvidenceRow) -> TerminalEvidence:
    return TerminalEvidence(
        security_id=r.security_id, source=r.source, basis=TerminalReturnBasis(r.basis), status=HistoryStatus(r.status),
        verification=Verification(r.verification), known_at=r.known_at, effective_date=r.effective_date,
        value_per_share=r.value_per_share, stated_return=r.stated_return, reference_price=r.reference_price,
        reference_date=r.reference_date, cash_per_share=r.cash_per_share, stock_ratio=r.stock_ratio,
        stock_reference_price=r.stock_reference_price, counterparty=r.counterparty, reference=r.reference or "",
        note=r.note or "")


class TerminalEvidenceStore:
    def __init__(self, session: Session) -> None:
        require_research_bind(session)       # never the production database
        self.session = session

    def record(self, ev: TerminalEvidence) -> bool:
        """Append a record. False when the same record is already stored."""
        if self.session.get(Security, ev.security_id) is None:
            raise KeyError(f"unknown security_id {ev.security_id!r}")
        if self.session.query(TerminalEvidenceRow).filter_by(evidence_key=ev.evidence_key).first() is not None:
            return False
        self.session.add(TerminalEvidenceRow(
            security_id=ev.security_id, source=ev.source, basis=ev.basis.value, status=ev.status.value,
            verification=ev.verification.value, known_at=ev.known_at, effective_date=ev.effective_date,
            value_per_share=ev.value_per_share, stated_return=ev.stated_return,
            reference_price=ev.reference_price, reference_date=ev.reference_date,
            cash_per_share=ev.cash_per_share, stock_ratio=ev.stock_ratio,
            stock_reference_price=ev.stock_reference_price, counterparty=ev.counterparty,
            reference=ev.reference, note=ev.note or None, evidence_key=ev.evidence_key))
        self.session.flush()
        return True

    def known_as_of(self, security_id: str, as_of: date) -> List[TerminalEvidence]:
        rows = (self.session.query(TerminalEvidenceRow)
                .filter(TerminalEvidenceRow.security_id == security_id, TerminalEvidenceRow.known_at <= as_of)
                .order_by(TerminalEvidenceRow.known_at, TerminalEvidenceRow.id).all())
        return [_to_evidence(r) for r in rows]


# ---------------------------------------------------------------------------
# 1. Final trading price derived from the raw store
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FinalPricePolicy:
    enabled: bool = True
    quiet_days: int = 5                         # calendar days after the last bar with no newer bar
    include_confirmed_failures: bool = False    # bankrupt, or delisted with failure_confirmed
    yield_to_recovery_value: bool = True        # stand down when a recovery value is already recorded


def _independent_terminal_rows(session: Session, security_id: str, status: HistoryStatus,
                               as_of: date) -> List[SecurityStatusEvidence]:
    rows = (session.query(SecurityStatusEvidence)
            .filter(SecurityStatusEvidence.security_id == security_id, SecurityStatusEvidence.status == status.value,
                    SecurityStatusEvidence.evidence_date <= as_of)
            .order_by(SecurityStatusEvidence.evidence_date, SecurityStatusEvidence.id).all())
    return [r for r in rows if f":{DERIVED_SOURCE_PREFIX}" not in r.evidence_source
            and not r.evidence_source.startswith(DERIVED_SOURCE_PREFIX)]


def derive_final_trading_price(session: Session, security_id: str, price_source: str, as_of: date,
                               policy: FinalPricePolicy = FinalPricePolicy()
                               ) -> Tuple[Optional[TerminalEvidence], str]:
    """(evidence or None, reason). The last raw close as the final trading price.

    Uses only bars and status evidence dated on or before ``as_of``. The same
    inputs give the same record, with the same ``known_at``, whenever it runs."""
    if not policy.enabled:
        return None, "the derived final-price producer is switched off"
    st = StatusStore(session).status_as_of(security_id, as_of)
    if not st.is_terminal:
        return None, f"status is {st.status.value}: a final price is derived only for a terminal status"
    independent = _independent_terminal_rows(session, security_id, st.status, as_of)
    if not independent:
        return None, "no independent evidence establishes the terminal status"
    if st.confirmed_failure and not policy.include_confirmed_failures:
        return None, ("confirmed failure: the last exchange close is not what holders received; "
                      "left unavailable unless include_confirmed_failures is set")
    if policy.yield_to_recovery_value and any(
            r.terminal_basis == TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE.value for r in independent):
        return None, "a shareholder recovery value is recorded and the policy yields to it"
    bars = RawPriceStore(session).get_bars(security_id, price_source, end=as_of)
    if not bars:
        return None, f"no raw bar of {price_source} on or before {as_of}"
    last = bars[-1]
    if last.close <= 0:
        return None, "the last raw close is not positive"
    quiet_until = last.bar_date + timedelta(days=policy.quiet_days)
    if as_of < quiet_until:
        return None, f"the last bar ({last.bar_date}) is not yet {policy.quiet_days} days old: it may not be the last"
    known = max(independent[0].evidence_date, quiet_until)
    return TerminalEvidence(
        security_id=security_id, source=f"{DERIVED_SOURCE_PREFIX}:{price_source}",
        basis=TerminalReturnBasis.FINAL_TRADING_PRICE, status=st.status, verification=Verification.DERIVED,
        known_at=known, effective_date=last.bar_date, value_per_share=last.close, reference_price=last.close,
        reference_date=last.bar_date, reference=f"{price_source}:{last.bar_date.isoformat()}",
        note=(f"derived: last raw close of {price_source} on {last.bar_date}; terminal status "
              f"{st.status.value} by {independent[0].evidence_source}; the reported return is 0 by construction")), "derived"


# ---------------------------------------------------------------------------
# 2. Cash terms in a Form 25-NSE notice
# ---------------------------------------------------------------------------

def terminal_evidence_from_form25(notice: Any, security_id: str, link_known_at: date
                                  ) -> Tuple[Optional[TerminalEvidence], str]:
    """Cash consideration stated in an (a)(3) notice about exactly one class."""
    prov = getattr(notice, "provision", None)
    if notice.is_amendment or prov is None or prov.code != "a3":
        return None, "not an original 12d2-2(a)(3) notice"
    if len(notice.classes) != 1:
        return None, "the notice names several classes: terms cannot be tied to one of them"
    terms = parse_cash_terms(notice.terms_text)
    if terms is None:
        return None, "no unambiguous cash-only term in the notice text"
    knowable = max(_to_date(notice.knowable_at), link_known_at)
    return TerminalEvidence(
        security_id=security_id, source=FORM25_SOURCE, basis=TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE,
        status=HistoryStatus.ACQUIRED_MERGED, verification=Verification.OFFICIAL_TEXT, known_at=knowable,
        effective_date=_to_date(notice.event_date) or _to_date(notice.removal_date) or _to_date(notice.filed),
        value_per_share=terms.cash_per_share, cash_per_share=terms.cash_per_share, reference=notice.accession,
        note=f"parsed from the exchange's notice: {terms.sentence}"[:600]), "parsed"


# ---------------------------------------------------------------------------
# 3. Vendor merger corporate actions
# ---------------------------------------------------------------------------

def terminal_evidence_from_merger_actions(
    session: Session, security_id: str, actions: Iterable[Any], *, price_source: Optional[str] = None,
    acquirer_of: Optional[Callable[[Any], Optional[str]]] = None,
) -> Tuple[List[TerminalEvidence], List[Tuple[Any, str]]]:
    """Merger ``CorporateActionRecord`` rows of one security -> recovery-value evidence.

    ``acquirer_of(action)`` returns the acquirer's security ID; by default the
    action's ``counterparty_security_id``, else its ``new_symbol`` resolved in
    the registry on the effective date (observed mappings only)."""
    registry, prices = SecurityRegistry(session), RawPriceStore(session)
    out: List[TerminalEvidence] = []
    skipped: List[Tuple[Any, str]] = []

    def default_acquirer(a: Any) -> Optional[str]:
        if a.counterparty_security_id:
            return a.counterparty_security_id
        if not a.new_symbol:
            return None
        res = registry.resolve(IdentifierType.TICKER, a.new_symbol, a.effective_date)
        return res.security_id if res.outcome is ResolutionOutcome.RESOLVED else None

    for a in actions:
        if ActionType(a.action_type) is not ActionType.MERGER:
            continue
        if a.cancelled:
            skipped.append((a, "withdrawn"))
            continue
        cash = a.cash_amount if a.cash_amount is not None else 0.0
        if cash < 0 or (a.cash_amount is None and not a.ratio):
            skipped.append((a, "the action states neither cash nor a share ratio"))
            continue
        value, known, stock_px, acquirer = cash, a.known_at, None, None
        note = "cash per share as stated by the vendor"
        if a.ratio:
            acquirer = (acquirer_of or default_acquirer)(a)
            if not acquirer or not price_source:
                skipped.append((a, "stock consideration: the acquirer is not a known security or no price series given"))
                continue
            bar = prices.get_bars(acquirer, price_source, start=a.effective_date, end=a.effective_date)
            if not bar or bar[0].close <= 0:
                skipped.append((a, f"stock consideration: no raw bar of the acquirer on {a.effective_date}"))
                continue
            stock_px = bar[0].close
            value = cash + a.ratio * stock_px
            known = max(a.known_at, a.effective_date)
            note = (f"{a.ratio} acquirer shares x raw close {stock_px} on {a.effective_date}"
                    + (f" + {cash} cash" if cash else "") + "; the share value is derived from the raw store")
        out.append(TerminalEvidence(
            security_id=security_id, source=a.source, basis=TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE,
            status=HistoryStatus.ACQUIRED_MERGED, verification=Verification.VENDOR_STATED, known_at=known,
            effective_date=a.effective_date, value_per_share=value, cash_per_share=a.cash_amount,
            stock_ratio=a.ratio, stock_reference_price=stock_px, counterparty=acquirer or a.new_symbol,
            reference=a.action_key,
            note=note + (f"; {a.note}" if a.note else "") + "; per share of the acquired security on the vendor's basis"))
    return out, skipped


# ---------------------------------------------------------------------------
# Corroboration and applying
# ---------------------------------------------------------------------------

def _family(source: str) -> str:
    return source.split(":", 1)[0]


def corroborate(records: Iterable[TerminalEvidence], rel_tol: float = 0.005) -> List[TerminalEvidence]:
    """Pairs of recovery-value records of one security from different source
    families whose values agree within ``rel_tol`` -> one ``corroborated`` record
    each, knowable when the later of the two is. Derived records never corroborate."""
    recs = [r for r in records if r.basis is TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE
            and r.verification in (Verification.OFFICIAL_TEXT, Verification.VENDOR_STATED)]
    out: List[TerminalEvidence] = []
    for i, a in enumerate(recs):
        for b in recs[i + 1:]:
            if a.security_id != b.security_id or _family(a.source) == _family(b.source):
                continue
            hi = max(a.value_per_share, b.value_per_share)
            if hi <= 0 or abs(a.value_per_share - b.value_per_share) / hi > rel_tol:
                continue
            first, second = sorted((a, b), key=lambda r: (r.source, r.reference))
            out.append(replace(
                first, source=f"corroborated:{_family(first.source)}+{_family(second.source)}",
                verification=Verification.CORROBORATED, known_at=max(a.known_at, b.known_at),
                reference=f"{first.reference}+{second.reference}"[:160],
                note=f"{first.source} {first.value_per_share} and {second.source} {second.value_per_share} agree"))
    return out


@dataclass(frozen=True)
class TerminalApplyPolicy:
    accept: frozenset = frozenset({Verification.CORROBORATED, Verification.MANUAL, Verification.OFFICIAL_TEXT,
                                   Verification.VENDOR_STATED})
    apply_derived_final_price: bool = True
    plausible_ratio: Optional[Tuple[float, float]] = (0.2, 5.0)     # value / last raw close; None: no check
    # A derived final price outranks a recovery value (fixed priority order) and its
    # return is 0 by construction, so it is held when a recovery value of the same
    # security is known on or before its own knowable date.
    derived_yields_to_recovery_value: bool = True


@dataclass
class TerminalApplyReport:
    applied: List[TerminalEvidence] = field(default_factory=list)
    held: List[Tuple[TerminalEvidence, str]] = field(default_factory=list)      # stored, not applied
    unchanged: int = 0


def _status_source(ev: TerminalEvidence) -> str:
    return f"{STATUS_SOURCE_PREFIX}:{ev.verification.value}:{ev.source}:{ev.reference}"[:200]


def apply_terminal_evidence(session: Session, records: Iterable[TerminalEvidence], *,
                            price_source: Optional[str] = None,
                            policy: TerminalApplyPolicy = TerminalApplyPolicy()) -> TerminalApplyReport:
    """Store every record; turn the accepted ones into status evidence. Idempotent.

    A record that is held changes nothing in the status store, so a security
    whose only records are held keeps a terminal return of ``unavailable``."""
    store, statuses, prices = TerminalEvidenceStore(session), StatusStore(session), RawPriceStore(session)
    report = TerminalApplyReport()
    records = sorted(records, key=lambda r: (r.known_at, r.security_id, r.source, r.reference))
    for ev in records:
        store.record(ev)
        derived = ev.verification is Verification.DERIVED
        if derived and not policy.apply_derived_final_price:
            report.held.append((ev, "derived final price: switched off by policy"))
            continue
        if derived and policy.derived_yields_to_recovery_value:
            known_value = any(r.security_id == ev.security_id and r.known_at <= ev.known_at
                              and r.basis is TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE for r in records) or (
                session.query(SecurityStatusEvidence)
                .filter(SecurityStatusEvidence.security_id == ev.security_id,
                        SecurityStatusEvidence.terminal_basis == TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE.value,
                        SecurityStatusEvidence.evidence_date <= ev.known_at).first() is not None)
            if known_value:
                report.held.append((ev, "derived final price: a recovery value is known by "
                                        f"{ev.known_at} and the policy yields to it"))
                continue
        if not derived and ev.verification not in policy.accept:
            report.held.append((ev, f"verification {ev.verification.value} is not accepted by policy"))
            continue
        current = statuses.status_as_of(ev.security_id, ev.known_at)
        if derived and (not current.is_terminal or current.status is not ev.status):
            report.held.append((ev, f"derived for status {ev.status.value}, but the status on {ev.known_at} "
                                    f"is {current.status.value}"))
            continue
        if not derived and current.is_terminal and current.status is not ev.status and (
                current.status is HistoryStatus.BANKRUPT or ev.status is not HistoryStatus.ACQUIRED_MERGED):
            report.held.append((ev, f"evidence is for {ev.status.value}; the status on {ev.known_at} is "
                                    f"{current.status.value}: a person decides"))
            continue
        if ev.value_per_share is not None and policy.plausible_ratio is not None and price_source:
            bars = prices.get_bars(ev.security_id, price_source, end=ev.known_at)
            if bars and bars[-1].close > 0:
                ratio = ev.value_per_share / bars[-1].close
                lo, hi = policy.plausible_ratio
                if not lo <= ratio <= hi:
                    report.held.append((ev, f"value {ev.value_per_share} is {ratio:.2f}x the last raw close "
                                            f"{bars[-1].close} ({bars[-1].bar_date}): possibly another share basis"))
                    continue
        source = _status_source(ev)
        exists = (session.query(SecurityStatusEvidence)
                  .filter_by(security_id=ev.security_id, evidence_source=source, evidence_date=ev.known_at,
                             terminal_basis=ev.basis.value).first())
        if exists is not None:
            report.unchanged += 1
            continue
        statuses.record(ev.security_id, StatusEvidence(
            status=ev.status, evidence_source=source, evidence_date=ev.known_at,
            # a derived price restates nothing about when the security ended: keep the established date
            effective_date=current.effective_date if derived else ev.effective_date,
            terminal_basis=ev.basis, terminal_return=ev.stated_return, terminal_value_per_share=ev.value_per_share,
            successor_security_id=None, note=(ev.note or None)))
        report.applied.append(ev)
    return report
