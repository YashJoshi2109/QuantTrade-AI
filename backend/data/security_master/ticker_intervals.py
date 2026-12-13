"""Ticker validity intervals from dated observations, with honest uncertainty.

The sources that say "this security carried this ticker" say it for dates, not
for intervals: a fails-to-deliver file shows a (CUSIP, ticker) pair on the days
it had fails, and nothing on the others. This module turns such observations
into three kinds of interval per (security, ticker):

    observed          the dates a source actually shows the pair (the observation's
                      own window). Stored as a VALIDATED ticker mapping, exactly as
                      the discovery adapter already stores them.
    inferred_between  the days between two observations of the same pair, when the
                      gap is at most ``max_gap_days`` and nothing observed in the
                      gap contradicts it. Stored with validation status INFERRED.
    inferred_edge     up to ``max_edge_days`` before the first and after the last
                      observation, cut short at any observation that contradicts it.
                      Stored with validation status INFERRED.

A contradiction is an observation, dated inside the span, of the same security
under another ticker or of the same ticker for another security.

Point in time. An inferred interval is knowable only once the observations that
bound it are: ``known_at`` of a gap is the later of its two bounding
observations' dates, of an edge the date of the observation it leans on. Pass
``as_of`` to build from what was knowable on a date.

What the registry then answers (``SecurityRegistry.resolve``):

    a date inside an observed window   -> resolved
    a date inside an inferred interval -> unknown / ``only_inferred`` by default,
                                          the outcome ``inferred`` with
                                          ``include_inferred=True``; never ``resolved``
    anything else                      -> unknown

Universe membership (``status.universe_as_of``) counts validated rows only, so an
inferred interval never puts a security in a universe.

Conflicts. Two securities observed under the same ticker on overlapping dates
are both stored as observed (the registry then answers ``ambiguous`` there) and
a review flag is raised. Nothing is merged and neither is preferred.

Sources that are not point in time (an OpenFIGI lookup, the SEC's current
ticker file, a vendor asset record) say what a security is called on the day
they were fetched. They never create or extend an interval here; each is only
compared with the intervals and reported as corroborating, differing or
uncorroborated.

This module creates no security: it writes ticker rows for security IDs that
already exist. Only validated FIGI/CUSIP evidence creates an ID (registry rule).
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy.orm import Session

from data.research_db.guard import require_research_bind

from app.models.security_master import SecurityIdentifierMapping, SecurityReviewFlag
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.registry import SecurityRegistry

OBSERVED, INFERRED_BETWEEN, INFERRED_EDGE = "observed", "inferred_between", "inferred_edge"
SOURCE_PREFIX = "ticker_intervals"
FLAG_OBSERVATION_CONFLICT = "ticker_observation_conflict"
DEFAULT_MAX_GAP_DAYS = 45
DEFAULT_MAX_EDGE_DAYS = 7


@dataclass(frozen=True)
class TickerObservation:
    security_id: str
    ticker: str
    first: date                 # first date the source shows the pair
    last: date                  # last date it shows it (inclusive)
    source: str
    known_at: date              # first date the observation was publicly knowable
    exchange: str = ""
    pit_safe: bool = True       # False: a "current" lookup, true only on its fetch date

    def __post_init__(self) -> None:
        object.__setattr__(self, "ticker", (self.ticker or "").strip().upper())
        object.__setattr__(self, "exchange", (self.exchange or "").strip().upper())
        if not self.ticker or not self.security_id or not (self.source or "").strip():
            raise ValueError("security_id, ticker and source are required")
        if self.last < self.first:
            raise ValueError("last is before first")


@dataclass(frozen=True)
class TickerInterval:
    security_id: str
    ticker: str
    exchange: str
    start: date
    end: date
    certainty: str              # observed | inferred_between | inferred_edge
    known_at: date
    source: str
    basis: str                  # what bounds it, in words


@dataclass(frozen=True)
class ObservationConflict:
    ticker: str
    start: date
    end: date
    security_ids: Tuple[str, ...]
    sources: Tuple[str, ...]


@dataclass(frozen=True)
class CurrentCheck:
    observation: TickerObservation
    verdict: str                # corroborates | differs | uncorroborated
    detail: str


@dataclass
class IntervalBuild:
    intervals: List[TickerInterval] = field(default_factory=list)
    conflicts: List[ObservationConflict] = field(default_factory=list)
    current_checks: List[CurrentCheck] = field(default_factory=list)
    knowledge_date: Optional[date] = None       # as_of, or the newest known_at used

    def of(self, certainty: str) -> List[TickerInterval]:
        return [i for i in self.intervals if i.certainty == certainty]


def _exchange_compatible(a: str, b: str) -> bool:
    return not a or not b or a == b


def _overlap(a1: date, a2: date, b1: date, b2: date) -> Optional[Tuple[date, date]]:
    lo, hi = max(a1, b1), min(a2, b2)
    return (lo, hi) if lo <= hi else None


def build_ticker_intervals(
    observations: Iterable[TickerObservation],
    *,
    max_gap_days: int = DEFAULT_MAX_GAP_DAYS,
    max_edge_days: int = DEFAULT_MAX_EDGE_DAYS,
    as_of: Optional[date] = None,
) -> IntervalBuild:
    """Observations -> observed and inferred intervals, conflicts and current-source checks.

    ``as_of`` keeps only observations knowable on that date. Deterministic: the
    same observations give the same build whatever their order."""
    if max_gap_days < 0 or max_edge_days < 0:
        raise ValueError("max_gap_days and max_edge_days cannot be negative")
    obs = sorted({o for o in observations if as_of is None or o.known_at <= as_of},
                 key=lambda o: (o.security_id, o.ticker, o.exchange, o.first, o.last, o.known_at, o.source))
    pit = [o for o in obs if o.pit_safe]
    build = IntervalBuild(knowledge_date=as_of or max((o.known_at for o in obs), default=None))

    # ---- observed windows, one per distinct (pair, window); earliest knowledge wins
    windows: Dict[Tuple[str, str, str, date, date], TickerObservation] = {}
    for o in pit:
        k = (o.security_id, o.ticker, o.exchange, o.first, o.last)
        if k not in windows or o.known_at < windows[k].known_at:
            windows[k] = o
    observed = list(windows.values())
    for o in observed:
        build.intervals.append(TickerInterval(o.security_id, o.ticker, o.exchange, o.first, o.last, OBSERVED,
                                              o.known_at, o.source, "dates the source shows"))

    # Indexes so the conflict search and the blockers compare only observations that share a
    # ticker or a security, not every pair (the registry holds one window per FTD file).
    by_ticker: Dict[str, List[int]] = {}
    by_security: Dict[str, List[int]] = {}
    for i, o in enumerate(observed):
        by_ticker.setdefault(o.ticker, []).append(i)
        by_security.setdefault(o.security_id, []).append(i)

    # ---- conflicts: the same ticker observed for two securities on overlapping dates
    # (pairs visited in the order of ``observed``, as a full pairwise scan would)
    pairs = sorted((i, j) for idx in by_ticker.values() for n, i in enumerate(idx) for j in idx[n + 1:])
    seen = set()
    for i, j in pairs:
        a, b = observed[i], observed[j]
        if a.security_id == b.security_id or not _exchange_compatible(a.exchange, b.exchange):
            continue
        ov = _overlap(a.first, a.last, b.first, b.last)
        if ov is None:
            continue
        ids = tuple(sorted((a.security_id, b.security_id)))
        key = (a.ticker, ov, ids)
        if key not in seen:
            seen.add(key)
            build.conflicts.append(ObservationConflict(a.ticker, ov[0], ov[1], ids,
                                                       tuple(sorted({a.source, b.source}))))

    def blockers(o: TickerObservation) -> List[TickerObservation]:
        """Observations that contradict extending ``o``'s pair over other dates."""
        idx = sorted({i for i in by_security.get(o.security_id, ()) if observed[i].ticker != o.ticker}
                     | {i for i in by_ticker.get(o.ticker, ())
                        if observed[i].security_id != o.security_id
                        and _exchange_compatible(observed[i].exchange, o.exchange)})
        return [observed[i] for i in idx]

    groups: Dict[Tuple[str, str, str], List[TickerObservation]] = {}
    for o in observed:
        groups.setdefault((o.security_id, o.ticker, o.exchange), []).append(o)

    for (sid, ticker, exch), ws in sorted(groups.items()):
        ws = sorted(ws, key=lambda o: (o.first, o.last))
        block = blockers(ws[0])
        # ---- gaps between consecutive observations of the pair
        reach, reach_obs = ws[0].last, ws[0]
        for w in ws[1:]:
            if w.first > reach + timedelta(days=1):
                g1, g2 = reach + timedelta(days=1), w.first - timedelta(days=1)
                n = (g2 - g1).days + 1
                clash = [x for x in block if _overlap(x.first, x.last, g1, g2)]
                if n <= max_gap_days and not clash:
                    build.intervals.append(TickerInterval(
                        sid, ticker, exch, g1, g2, INFERRED_BETWEEN, max(reach_obs.known_at, w.known_at),
                        f"{SOURCE_PREFIX}:{INFERRED_BETWEEN}",
                        f"between observations ending {reach} ({reach_obs.source}) and starting {w.first} ({w.source})"))
            if w.last > reach:
                reach, reach_obs = w.last, w
        # ---- edges before the first and after the last observation
        first, last = ws[0], reach_obs
        if max_edge_days > 0:
            lo = first.first - timedelta(days=max_edge_days)
            for x in block:
                if x.last < first.first and x.last >= lo:
                    lo = x.last + timedelta(days=1)
            hi = first.first - timedelta(days=1)
            if lo <= hi:
                build.intervals.append(TickerInterval(
                    sid, ticker, exch, lo, hi, INFERRED_EDGE, first.known_at, f"{SOURCE_PREFIX}:{INFERRED_EDGE}",
                    f"before the first observation on {first.first} ({first.source})"))
            hi = min(last.last + timedelta(days=max_edge_days), last.known_at)
            for x in block:
                if x.first > last.last and x.first <= hi:
                    hi = x.first - timedelta(days=1)
            lo = last.last + timedelta(days=1)
            if lo <= hi:
                build.intervals.append(TickerInterval(
                    sid, ticker, exch, lo, hi, INFERRED_EDGE, last.known_at, f"{SOURCE_PREFIX}:{INFERRED_EDGE}",
                    f"after the last observation on {last.last} ({last.source})"))

    # ---- sources that are not point in time: compared, never used
    for o in obs:
        if o.pit_safe:
            continue
        mine = [i for i in build.intervals if i.security_id == o.security_id and i.start <= o.first <= i.end]
        if any(i.ticker == o.ticker for i in mine):
            verdict, detail = "corroborates", f"{o.ticker} agrees with an interval covering {o.first}"
        elif mine:
            verdict = "differs"
            detail = f"{o.source} says {o.ticker} on {o.first}; intervals say {', '.join(sorted({i.ticker for i in mine}))}"
        else:
            verdict, detail = "uncorroborated", f"no dated observation covers {o.first}; {o.ticker} is a current label only"
        build.current_checks.append(CurrentCheck(o, verdict, detail))

    build.intervals.sort(key=lambda i: (i.security_id, i.ticker, i.exchange, i.start, i.certainty))
    build.conflicts.sort(key=lambda c: (c.ticker, c.start, c.security_ids))
    return build


@dataclass
class IntervalApplyReport:
    observed_added: int = 0
    inferred_added: int = 0
    inferred_revised: int = 0        # an inferred row got a new version (shorter, longer or re-asserted)
    inferred_withdrawn: int = 0      # an inferred row of an earlier build is no longer supported: rejected
    unchanged: int = 0
    flags_raised: int = 0


def _latest_inferred(session: Session, security_ids: Sequence[str]) -> Dict[Tuple[str, str], SecurityIdentifierMapping]:
    if not security_ids:
        return {}
    rows = (session.query(SecurityIdentifierMapping)
            .filter(SecurityIdentifierMapping.id_type == IdentifierType.TICKER.value,
                    SecurityIdentifierMapping.security_id.in_(list(security_ids)),
                    SecurityIdentifierMapping.source.like(f"{SOURCE_PREFIX}:%")).all())
    best: Dict[Tuple[str, str], SecurityIdentifierMapping] = {}
    for r in rows:
        k = (r.security_id, r.mapping_key)
        if k not in best or r.version > best[k].version:
            best[k] = r
    return best


def apply_ticker_intervals(session: Session, build: IntervalBuild) -> IntervalApplyReport:
    """Write a build into the registry. Idempotent.

    * observed intervals -> VALIDATED ticker rows (the same rows the discovery
      adapter writes for a fails-to-deliver window; an existing one is left alone)
    * inferred intervals -> INFERRED ticker rows
    * an inferred row written by an earlier build that this build no longer
      supports (an observation filled the gap or contradicted it) gets a new
      version: shortened, or REJECTED. The earlier version stays readable for
      a knowledge date before the change.
    * each conflict -> one review flag (not repeated)
    """
    require_research_bind(session)       # never the production database
    registry, report = SecurityRegistry(session), IntervalApplyReport()
    securities = sorted({i.security_id for i in build.intervals})
    before = _latest_inferred(session, securities)
    floor = build.knowledge_date or date.min
    wanted = set()
    for iv in build.intervals:
        inferred = iv.certainty != OBSERVED
        m = IdentifierMapping(
            subject_key=f"{SOURCE_PREFIX}:{iv.security_id}", id_type=IdentifierType.TICKER, value=iv.ticker,
            known_at=iv.known_at, source=iv.source,
            validation_status=ValidationStatus.INFERRED if inferred else ValidationStatus.VALIDATED,
            valid_from=iv.start, valid_to=iv.end, exchange=iv.exchange or None)
        if inferred:
            wanted.add((iv.security_id, m.mapping_key))
            prev = before.get((iv.security_id, m.mapping_key))
            if prev is not None and prev.known_at > m.known_at:
                m = replace(m, known_at=max(prev.known_at, floor))
            added = registry.add_mapping(iv.security_id, m)
            if added and prev is not None:
                report.inferred_revised += 1
            elif added:
                report.inferred_added += 1
            else:
                report.unchanged += 1
        elif registry.add_mapping(iv.security_id, m):
            report.observed_added += 1
        else:
            report.unchanged += 1
    for (sid, key), prev in before.items():
        if (sid, key) in wanted or prev.validation_status == ValidationStatus.REJECTED.value:
            continue
        registry.add_mapping(sid, IdentifierMapping(
            subject_key=f"{SOURCE_PREFIX}:{sid}", id_type=IdentifierType.TICKER, value=prev.value,
            known_at=max(prev.known_at, floor), source=f"{SOURCE_PREFIX}:withdrawn",
            validation_status=ValidationStatus.REJECTED, valid_from=prev.valid_from, valid_to=prev.valid_to,
            exchange=prev.exchange or None))
        report.inferred_withdrawn += 1
    for c in build.conflicts:
        detail = (f"ticker {c.ticker} observed for {', '.join(c.security_ids)} on overlapping dates "
                  f"{c.start}..{c.end} ({', '.join(c.sources)}); both kept, neither preferred")
        exists = session.query(SecurityReviewFlag).filter_by(kind=FLAG_OBSERVATION_CONFLICT, detail=detail).first()
        if exists is None:
            session.add(SecurityReviewFlag(security_id=None, kind=FLAG_OBSERVATION_CONFLICT, detail=detail,
                                           source=SOURCE_PREFIX))
            report.flags_raised += 1
    session.flush()
    return report


def observations_from_registry(session: Session, security_ids: Optional[Sequence[str]] = None,
                               knowledge_date: Optional[date] = None) -> List[TickerObservation]:
    """The dated ticker observations already in the registry: validated ticker rows
    with both bounds (a fails-to-deliver window, a closed rename interval) ->
    ``TickerObservation``; an open-ended row is not an observation window and is
    left out; unvalidated one-day rows (an OpenFIGI ticker) -> a non
    point-in-time observation."""
    q = session.query(SecurityIdentifierMapping).filter_by(id_type=IdentifierType.TICKER.value)
    if security_ids is not None:
        q = q.filter(SecurityIdentifierMapping.security_id.in_(list(security_ids)))
    best: Dict[Tuple[str, str], SecurityIdentifierMapping] = {}
    for r in q.all():
        if knowledge_date is not None and r.known_at > knowledge_date:
            continue
        k = (r.security_id, r.mapping_key)
        if k not in best or r.version > best[k].version:
            best[k] = r
    out = []
    for r in best.values():
        if r.valid_from is None or r.valid_to is None or r.source.startswith(f"{SOURCE_PREFIX}:"):
            continue
        if r.validation_status == ValidationStatus.VALIDATED.value:
            out.append(TickerObservation(r.security_id, r.value, r.valid_from, r.valid_to, r.source, r.known_at,
                                         r.exchange or ""))
        elif r.validation_status == ValidationStatus.UNVALIDATED.value and r.valid_from == r.valid_to:
            out.append(TickerObservation(r.security_id, r.value, r.valid_from, r.valid_to, r.source, r.known_at,
                                         r.exchange or "", pit_safe=False))
    return out
