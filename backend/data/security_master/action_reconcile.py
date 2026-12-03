"""Corporate-action validation: reported actions against the actions the prices imply.

The ledger does not trust one source. For one security and date range this
compares

1. actions **reported** by one or more sources (``CorporateActionRecord``s, for
   example Alpaca's corporate-actions endpoint mapped by ``alpaca_actions``;
   every record carries its ``source``), with
2. actions **implied** by the price series: the vendor's adjusted close divided
   by its raw close is a factor that steps on every ex-date.

Implied steps
-------------
For consecutive bars p < t present in both series::

    factor(d) = adjusted_close(d) / raw_close(d)
    g(p, t)   = factor(p) / factor(t)            # 1.0 when nothing happened in (p, t]

A split of R new shares per old gives g = 1/R; a cash dividend D gives
g = 1 - D/raw_close(p) (the proportional method) or raw_close(t)/(raw_close(t)+D)
(reinvestment at the ex-date close, which is what ``returns.py`` computes).
Which one the vendor uses is not documented, so a reported dividend is
accepted under either and the method that matched is recorded.

Tolerance, and why
------------------
Both series are published rounded. With rounding units ``u_adj`` and ``u_raw``
(the smallest decimal step actually seen in each series, between 1e-6 and one cent), the
factor ratio of two exact-equal factors can differ from 1 by at most about::

    tol(p, t) = u_adj * (1/adj(p) + 1/adj(t)) + u_raw * (1/raw(p) + 1/raw(t))

That is twice the worst case of half-unit rounding on the four prices, so
rounding alone cannot produce a step and a real step smaller than ``tol``
cannot be seen. Consequences, all on the safe side:

* ``|g - 1| <= tol``  no step
* a reported cash dividend with ``D/raw_close(p) <= 2 * tol`` is below what the
  prices can confirm: it is unresolved (``below_resolution``), never verified
* a reported split or stock dividend must match within ``tol`` alone (ratios
  are exact); a group with cash gets ``tol + 2% of the dividend's own effect``
  to absorb a vendor's rounding of the amount. A dividend misreported by more
  than about 2% (plus the rounding noise) is an ``amount_mismatch``.

Outcomes per interval (p, t]
----------------------------
* **verified**               a source's actions effective in (p, t] reproduce the step
* ``implied_not_reported``   a step and no reported action (labelled split-like or
                             dividend-like, with the implied ratio and cash)
* ``reported_not_implied``   a reported action and no step
* ``amount_mismatch``        a step and reported actions that do not reproduce it
* ``date_mismatch``          a step that a reported action within three sessions reproduces
* ``source_conflict``        two sources report the interval and only one reproduces the step
* ``below_resolution``       a reported dividend too small for the prices to confirm
* ``spin_off_value_unknown`` a reported spin-off: the value received is not in the record
* ``evidence_incomplete``    a bar is missing from one of the two series, or a price is not positive
* ``evidence_unavailable``   the adjusted series could not be fetched or has fewer than two common bars

When two sources agree, the first source's records (the order of ``reported``)
are the fact; the others are named as corroboration, so one dividend is never
stored twice. Symbol changes and mergers have no price-factor implication and
are returned under ``not_checked``; they are neither verified nor excluded.

What ``persist`` writes
-----------------------
* each verified record -> ``CorporateActionStore`` (unchanged, with the
  ``known_at`` the caller gave it) plus an ``ActionVerification`` attestation
  for exactly that version. Nothing else is written to the action store:
  an implied-but-unreported step does not become an invented action.
* the compared range -> an ``action_reconciliation`` coverage interval
* each unresolved interval -> a blocking ``unresolved_action_interval`` quality
  event over (p, t] (stored as [p + 1 day, t]) with the evidence. A later run
  over the same range in which the interval comes out clean closes the event;
  a previously verified action that is now unresolved has its attestation revoked.

The adjusted closes are evidence only. They are read from
``AdjustedCloseEvidence`` and never reach ``RawPriceStore``.

A second reported source
------------------------
Looked for in the repository before adding anything (2026-12-03): the SEC
ingest holds the filing index (form type and acceptance time) and can download
XBRL company facts. Neither carries an ex-date or a per-event amount, so
neither can confirm an action at the granularity compared here. No second
source is wired in; ``reported`` accepts records from any number of sources
when one exists.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import Enum
from fractions import Fraction
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy.orm import Session

from app.models.pit_data import ActionVerification
from data.providers.ohlcv.alpaca_adjusted_evidence import AdjustedCloseEvidence
from data.security_master.corporate_actions import ActionType, CorporateActionRecord, CorporateActionStore
from data.security_master.quality import CoverageKind, QualityEventType, QualityStore
from data.security_master.raw_prices import RawPriceStore
from data.security_master.trading_calendar import TradingCalendar

VERIFICATION_METHOD = "price-implied-factor"
PRICE_AFFECTING = (ActionType.SPLIT, ActionType.STOCK_DIVIDEND, ActionType.CASH_DIVIDEND, ActionType.SPIN_OFF)
CASH_RELATIVE_TOLERANCE = 0.02      # of the dividend's own effect on the factor
DATE_WINDOW_INTERVALS = 3           # a reported date this many bars from the step is a date mismatch
SPLIT_LIKE_MIN_STEP = 0.04          # an unreported step smaller than 4% is labelled dividend-like
MIN_ROUNDING_UNIT = 1e-6


class UnresolvedKind(str, Enum):
    IMPLIED_NOT_REPORTED = "implied_not_reported"
    REPORTED_NOT_IMPLIED = "reported_not_implied"
    AMOUNT_MISMATCH = "amount_mismatch"
    DATE_MISMATCH = "date_mismatch"
    SOURCE_CONFLICT = "source_conflict"
    BELOW_RESOLUTION = "below_resolution"
    SPIN_OFF_VALUE_UNKNOWN = "spin_off_value_unknown"
    EVIDENCE_INCOMPLETE = "evidence_incomplete"
    EVIDENCE_UNAVAILABLE = "evidence_unavailable"


@dataclass(frozen=True)
class VerifiedFact:
    record: CorporateActionRecord
    interval_start: date                 # p: the last bar before the step
    step_date: date                      # t: the bar the step lands on
    observed_factor: float
    expected_factor: float
    method: str                          # exact | proportional | reinvested
    corroborated_by: Tuple[str, ...]     # other sources that reproduce the same step
    evidence: Dict[str, Any]


@dataclass(frozen=True)
class UnresolvedItem:
    kind: UnresolvedKind
    start: date                          # first calendar day of the excluded interval (p + 1 day)
    end: date                            # last day (t)
    reason: str
    evidence: Dict[str, Any]
    actions: Tuple[CorporateActionRecord, ...] = ()


@dataclass
class ReconciliationResult:
    security_id: str
    source: str                                      # the raw vendor series compared
    requested: Tuple[date, date]
    evaluated: Optional[Tuple[date, date]] = None    # first and last bar common to both series
    verified: List[VerifiedFact] = field(default_factory=list)
    unresolved: List[UnresolvedItem] = field(default_factory=list)
    not_checked: List[Tuple[CorporateActionRecord, str]] = field(default_factory=list)
    intervals_examined: int = 0
    rounding_units: Dict[str, float] = field(default_factory=dict)

    def summary(self) -> Dict[str, Any]:
        kinds: Dict[str, int] = {}
        for u in self.unresolved:
            kinds[u.kind.value] = kinds.get(u.kind.value, 0) + 1
        return {"security_id": self.security_id, "source": self.source,
                "requested": [d.isoformat() for d in self.requested],
                "evaluated": [d.isoformat() for d in self.evaluated] if self.evaluated else None,
                "intervals_examined": self.intervals_examined, "verified": len(self.verified),
                "unresolved": kinds, "not_checked": len(self.not_checked),
                "rounding_units": self.rounding_units}


@dataclass
class PersistReport:
    actions_recorded: int = 0            # new versions written to the action store
    actions_unchanged: int = 0
    attestations: int = 0
    revoked: int = 0
    coverage_recorded: bool = False
    events_opened: List[int] = field(default_factory=list)
    events_closed: List[int] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Pure comparison
# ---------------------------------------------------------------------------

def rounding_unit(values: Sequence[float]) -> float:
    """The smallest decimal step the series is published in, between 1e-6 and one cent.

    Capped at a cent: US equity prices are published to at least two decimals, and
    a series that merely happens to hold round numbers must not widen the tolerance
    (a wider tolerance would hide a real step)."""
    places = 2
    for v in values:
        text = f"{abs(v):.6f}".rstrip("0")
        places = max(places, len(text.split(".")[1]) if "." in text else 0)
    return max(MIN_ROUNDING_UNIT, 10.0 ** -places)


def step_tolerance(adj_p: float, adj_t: float, raw_p: float, raw_t: float, u_adj: float, u_raw: float) -> float:
    return u_adj * (1.0 / adj_p + 1.0 / adj_t) + u_raw * (1.0 / raw_p + 1.0 / raw_t)


def _describe(a: CorporateActionRecord) -> Dict[str, Any]:
    return {"action_key": a.action_key, "type": a.action_type.value, "effective_date": a.effective_date.isoformat(),
            "known_at": a.known_at.isoformat(), "source": a.source, "ratio": a.ratio, "cash_amount": a.cash_amount}


def _expected(actions: Sequence[CorporateActionRecord], raw_p: float, raw_t: float
              ) -> Tuple[Optional[Dict[str, float]], float, float]:
    """({method: expected g}, share factor f, cash) for one source's actions; None when not computable."""
    f, cash = 1.0, 0.0
    for a in actions:
        if a.action_type is ActionType.SPLIT:
            f *= a.ratio
        elif a.action_type is ActionType.STOCK_DIVIDEND:
            f *= 1.0 + a.ratio
        elif a.action_type is ActionType.CASH_DIVIDEND:
            cash += a.cash_amount
        elif a.action_type is ActionType.SPIN_OFF:
            return None, f, cash
    if cash == 0.0:
        return {"exact": 1.0 / f}, f, cash
    # ``cash`` is per share on the ex-date (post-split) basis, as in ``returns.py``.
    out = {"reinvested": raw_t / (f * (raw_t + cash)) if raw_t > 0 else math.nan}
    if raw_p > cash * f:
        out["proportional"] = (1.0 / f) * (1.0 - cash * f / raw_p)
    return out, f, cash


def _match(g: float, actions: Sequence[CorporateActionRecord], raw_p: float, raw_t: float, tol: float
           ) -> Tuple[Optional[str], Optional[float], Dict[str, Any]]:
    """(matching method, expected g, detail). method is None when the actions do not reproduce g."""
    expected, f, cash = _expected(actions, raw_p, raw_t)
    if expected is None:
        return None, None, {"spin_off": True}
    cash_effect = (cash / raw_p) if raw_p > 0 else 0.0
    allowed = tol + CASH_RELATIVE_TOLERANCE * cash_effect
    best = min(expected.items(), key=lambda kv: abs(kv[1] - g))
    detail = {"expected_factor": {k: v for k, v in expected.items()}, "share_factor": f, "cash": cash,
              "allowed_difference": allowed, "difference": abs(best[1] - g)}
    return (best[0] if abs(best[1] - g) <= allowed else None), best[1], detail


def _classify(g: float, raw_p: float) -> Dict[str, Any]:
    """Label an unreported step. A label, not a fact: both readings are given."""
    ratio = 1.0 / g
    out: Dict[str, Any] = {"implied_split_ratio": ratio, "implied_cash_per_share": (1.0 - g) * raw_p}
    nearest = Fraction(ratio).limit_denominator(20)
    rational = abs(float(nearest) - ratio) <= 1e-3 * ratio and nearest != 1
    if g > 1.0 or (abs(1.0 - g) >= SPLIT_LIKE_MIN_STEP and rational):
        out.update(label="split_like", nearest_ratio=f"{nearest.numerator}:{nearest.denominator}")
    else:
        out.update(label="dividend_like")
    return out


def compare_actions(security_id: str, source: str, start: date, end: date,
                    raw_closes: Dict[date, float], adjusted: AdjustedCloseEvidence,
                    reported: Sequence[CorporateActionRecord]) -> ReconciliationResult:
    """Pure function: no database, no network. See the module docstring for the rules."""
    result = ReconciliationResult(security_id, source, (start, end))
    for a in reported:
        if a.cancelled:
            result.not_checked.append((a, "withdrawn by its source"))
    live = [a for a in reported if not a.cancelled]
    for a in live:
        if a.action_type not in PRICE_AFFECTING:
            result.not_checked.append((a, f"{a.action_type.value} has no price-factor implication"))
    candidates = [a for a in live if a.action_type in PRICE_AFFECTING]

    def unavailable(why: str) -> ReconciliationResult:
        result.unresolved.append(UnresolvedItem(
            UnresolvedKind.EVIDENCE_UNAVAILABLE, start, end, why,
            {"adjusted_complete": adjusted.complete, "adjusted_http_status": adjusted.http_status,
             "adjusted_detail": adjusted.detail, "adjusted_bars": len(adjusted.closes),
             "raw_bars": len(raw_closes)}, tuple(candidates)))
        return result

    if not adjusted.usable:
        return unavailable(f"the adjusted series is not usable as evidence: {adjusted.detail}")
    adj = {d: c for d, c in adjusted.closes.items() if start <= d <= end}
    raw = {d: c for d, c in raw_closes.items() if start <= d <= end}
    common = sorted(set(adj) & set(raw))
    if len(common) < 2:
        return unavailable(f"{len(common)} bar(s) common to the raw and adjusted series: no interval to compare")
    union = sorted(d for d in set(adj) | set(raw) if common[0] <= d <= common[-1])
    position = {d: i for i, d in enumerate(union)}
    result.evaluated = (common[0], common[-1])
    u_adj, u_raw = rounding_unit([adj[d] for d in common]), rounding_unit([raw[d] for d in common])
    result.rounding_units = {"adjusted": u_adj, "raw": u_raw}

    for a in candidates:
        if not (common[0] < a.effective_date <= common[-1]):
            result.not_checked.append((a, f"effective {a.effective_date} is outside the compared bars "
                                          f"({common[0]}, {common[-1]}]"))
    in_range = [a for a in candidates if common[0] < a.effective_date <= common[-1]]
    sources: List[str] = []
    for a in in_range:
        if a.source not in sources:
            sources.append(a.source)

    steps: List[Dict[str, Any]] = []            # unexplained steps, for the date-mismatch pass
    pending: List[Dict[str, Any]] = []          # reported with no step, for the date-mismatch pass
    for idx in range(1, len(common)):
        p, t = common[idx - 1], common[idx]
        lo, hi = p + timedelta(days=1), t
        here = [a for a in in_range if p < a.effective_date <= t]
        groups = {s: [a for a in here if a.source == s] for s in sources if any(a.source == s for a in here)}
        result.intervals_examined += 1
        if position[t] - position[p] != 1:
            between = union[position[p] + 1:position[t]]
            result.unresolved.append(UnresolvedItem(
                UnresolvedKind.EVIDENCE_INCOMPLETE, lo, hi,
                f"{len(between)} bar date(s) between {p} and {t} are in only one of the two series",
                {"only_raw": [d.isoformat() for d in between if d in raw],
                 "only_adjusted": [d.isoformat() for d in between if d in adj]}, tuple(here)))
            continue
        if min(adj[p], adj[t], raw[p], raw[t]) <= 0:
            result.unresolved.append(UnresolvedItem(
                UnresolvedKind.EVIDENCE_INCOMPLETE, lo, hi, "a close of the interval is not positive",
                {"raw": [raw[p], raw[t]], "adjusted": [adj[p], adj[t]]}, tuple(here)))
            continue
        g = (adj[p] / raw[p]) / (adj[t] / raw[t])
        tol = step_tolerance(adj[p], adj[t], raw[p], raw[t], u_adj, u_raw)
        stepped = abs(g - 1.0) > tol
        ev: Dict[str, Any] = {"interval": [p.isoformat(), t.isoformat()], "raw_close": [raw[p], raw[t]],
                              "adjusted_close": [adj[p], adj[t]], "observed_factor": g, "tolerance": tol,
                              "reported": [_describe(a) for a in here]}
        if not stepped and not here:
            continue
        if any(a.action_type is ActionType.SPIN_OFF for a in here):
            result.unresolved.append(UnresolvedItem(
                UnresolvedKind.SPIN_OFF_VALUE_UNKNOWN, lo, hi,
                "a spin-off is reported in the interval; the value received per share is not in the record, "
                "so the step cannot be checked", ev, tuple(here)))
            continue
        if stepped and not here:
            steps.append({"p": p, "t": t, "g": g, "tol": tol, "ev": ev, "idx": idx})
            continue

        matches = {s: _match(g, acts, raw[p], raw[t], tol) for s, acts in groups.items()}
        small = [s for s, acts in groups.items()
                 if all(a.action_type is ActionType.CASH_DIVIDEND for a in acts)
                 and sum(a.cash_amount for a in acts) / raw[p] <= 2.0 * tol]
        ev["by_source"] = {s: m[2] for s, m in matches.items()}
        if small:
            result.unresolved.append(UnresolvedItem(
                UnresolvedKind.BELOW_RESOLUTION, lo, hi,
                f"the dividend reported by {', '.join(small)} moves the factor by no more than twice the "
                f"rounding tolerance ({tol:.2e}); the prices cannot confirm or refute it", ev, tuple(here)))
            continue
        if not stepped:
            pending.append({"p": p, "t": t, "idx": idx, "ev": ev, "actions": here, "groups": groups})
            continue
        good = [s for s in groups if matches[s][0] is not None]
        if good and len(good) == len(groups):
            primary = good[0]
            for a in groups[primary]:
                result.verified.append(VerifiedFact(
                    a, p, t, g, matches[primary][1], matches[primary][0], tuple(good[1:]),
                    {**ev, "price_source": source, "evidence_feed": adjusted.feed,
                     "evidence_asof": adjusted.asof}))
        elif good:
            bad = [s for s in groups if s not in good]
            result.unresolved.append(UnresolvedItem(
                UnresolvedKind.SOURCE_CONFLICT, lo, hi,
                f"{', '.join(good)} reproduce(s) the step and {', '.join(bad)} do(es) not", ev, tuple(here)))
        else:
            implied = _classify(g, raw[p])
            share = matches[sources[0] if sources[0] in matches else next(iter(matches))][2].get("share_factor", 1.0)
            ev["implied"] = {**implied, "implied_cash_given_reported_ratio": (1.0 - g * share) * raw[p]}
            result.unresolved.append(UnresolvedItem(
                UnresolvedKind.AMOUNT_MISMATCH, lo, hi,
                f"the reported action(s) do not reproduce the observed factor step {g:.6f}", ev, tuple(here)))

    # A step with no report next to a report with no step: the same action on two dates.
    for step in steps:
        hit = None
        for pend in pending:
            if pend.get("used") or abs(pend["idx"] - step["idx"]) > DATE_WINDOW_INTERVALS:
                continue
            p, t = step["p"], step["t"]
            if any(_match(step["g"], acts, raw[p], raw[t], step["tol"])[0] for acts in pend["groups"].values()):
                hit = pend
                break
        if hit is not None:
            hit["used"] = True
            lo = min(step["p"], hit["p"]) + timedelta(days=1)
            hi = max(step["t"], hit["t"])
            result.unresolved.append(UnresolvedItem(
                UnresolvedKind.DATE_MISMATCH, lo, hi,
                f"the prices step on {step['t']} but the action is reported effective "
                f"{hit['actions'][0].effective_date}",
                {"step": step["ev"], "reported_interval": hit["ev"]}, tuple(hit["actions"])))
        else:
            step["ev"]["implied"] = _classify(step["g"], raw[step["p"]])
            result.unresolved.append(UnresolvedItem(
                UnresolvedKind.IMPLIED_NOT_REPORTED, step["p"] + timedelta(days=1), step["t"],
                f"the adjusted/raw factor steps by {step['g']:.6f} ({step['ev']['implied']['label']}) and no "
                "source reports an action", step["ev"]))
    for pend in pending:
        if not pend.get("used"):
            result.unresolved.append(UnresolvedItem(
                UnresolvedKind.REPORTED_NOT_IMPLIED, pend["p"] + timedelta(days=1), pend["t"],
                "an action is reported and the adjusted/raw factor does not step", pend["ev"],
                tuple(pend["actions"])))
    result.unresolved.sort(key=lambda u: (u.start, u.end, u.kind.value))
    return result


# ---------------------------------------------------------------------------
# Store-backed reconciler
# ---------------------------------------------------------------------------

def latest_attestations(session: Session, security_id: str, *, max_id: Optional[int] = None
                        ) -> Dict[Tuple[str, int], ActionVerification]:
    """Latest attestation row per (action_key, action_version)."""
    q = session.query(ActionVerification).filter_by(security_id=security_id)
    if max_id is not None:
        q = q.filter(ActionVerification.id <= max_id)
    out: Dict[Tuple[str, int], ActionVerification] = {}
    for r in q.order_by(ActionVerification.id).all():
        out[(r.action_key, r.action_version)] = r
    return out


class ActionReconciler:
    def __init__(self, session: Session, *, calendar: Optional[TradingCalendar] = None) -> None:
        self.session = session
        self.calendar = calendar or TradingCalendar()
        self.quality = QualityStore(session, calendar=self.calendar)
        self.actions = CorporateActionStore(session)

    def reconcile(self, security_id: str, source: str, start: date, end: date, *,
                  reported: Sequence[CorporateActionRecord],
                  adjusted: AdjustedCloseEvidence) -> ReconciliationResult:
        """Compare. Reads raw closes from the raw price store; writes nothing."""
        bars = RawPriceStore(self.session).get_bars(security_id, source, start=start, end=end)
        return compare_actions(security_id, source, start, end, {b.bar_date: b.close for b in bars}, adjusted,
                               reported)

    def persist(self, result: ReconciliationResult, *, known_on: date) -> PersistReport:
        """Write what the comparison established (see the module docstring). ``known_on`` is the
        day of this reconciliation: the date the verifications and the exclusions became known."""
        report = PersistReport()
        sid, source = result.security_id, result.source
        attested = latest_attestations(self.session, sid)

        for fact in result.verified:
            before = len(self.actions.versions(sid, fact.record.action_key))
            version = self.actions.record(sid, fact.record)
            if len(self.actions.versions(sid, fact.record.action_key)) > before:
                report.actions_recorded += 1
            else:
                report.actions_unchanged += 1
            current = attested.get((fact.record.action_key, version))
            if current is None or current.status != "verified":
                self.session.add(ActionVerification(
                    security_id=sid, action_key=fact.record.action_key, action_version=version,
                    status="verified", verified_on=known_on, method=VERIFICATION_METHOD,
                    evidence=json.dumps({**fact.evidence, "expected_factor": fact.expected_factor,
                                         "matched_method": fact.method,
                                         "corroborated_by": list(fact.corroborated_by)},
                                        sort_keys=True, default=str)))
                report.attestations += 1

        # A fact verified earlier that this run could not confirm loses its attestation.
        for item in result.unresolved:
            for a in item.actions:
                for (key, version), row in attested.items():
                    if key == a.action_key and row.status == "verified":
                        self.session.add(ActionVerification(
                            security_id=sid, action_key=key, action_version=version, status="revoked",
                            verified_on=known_on, method=VERIFICATION_METHOD,
                            evidence=json.dumps({"kind": item.kind.value, "reason": item.reason},
                                                sort_keys=True)))
                        attested[(key, version)] = ActionVerification(status="revoked")
                        report.revoked += 1
        self.session.flush()

        if result.evaluated is not None:
            _, created = self.quality.record_coverage(
                sid, source, CoverageKind.ACTION_RECONCILIATION, result.evaluated[0], result.evaluated[1],
                known_at=known_on, evidence={**result.summary(), "method": VERIFICATION_METHOD})
            report.coverage_recorded = created

        by_interval: Dict[Tuple[date, date], List[UnresolvedItem]] = {}
        for item in result.unresolved:
            by_interval.setdefault((item.start, item.end), []).append(item)
        for (lo, hi), items in sorted(by_interval.items()):
            ev, created = self.quality.open_event(
                sid, source, QualityEventType.UNRESOLVED_ACTION_INTERVAL, lo, hi, known_at=known_on,
                reason="; ".join(f"{i.kind.value}: {i.reason}" for i in items),
                evidence={"items": [{"kind": i.kind.value, "reason": i.reason, "evidence": i.evidence,
                                     "actions": [_describe(a) for a in i.actions]} for i in items]})
            if created:
                report.events_opened.append(ev.id)

        if result.evaluated is not None:
            first, last = result.evaluated
            for e in self.quality.events(sid, source=source, start=first, end=last, open_only=True,
                                         event_type=QualityEventType.UNRESOLVED_ACTION_INTERVAL):
                wanted = self.calendar.sessions(e.start, e.end)
                inside = bool(wanted) and first <= wanted[0] and wanted[-1] <= last
                still = any(u.start <= e.end and e.start <= u.end for u in result.unresolved)
                if e.source == source and inside and not still and e.known_at <= known_on:
                    self.quality.resolve(e.id, resolved_on=known_on, actor="action_reconcile",
                                         reason="a later reconciliation of the interval found nothing unresolved",
                                         evidence=result.summary())
                    report.events_closed.append(e.id)
        return report


__all__ = ["ActionReconciler", "PersistReport", "ReconciliationResult", "UnresolvedItem", "UnresolvedKind",
           "VERIFICATION_METHOD", "VerifiedFact", "compare_actions", "latest_attestations", "rounding_unit",
           "step_tolerance"]
