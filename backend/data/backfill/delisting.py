"""Backfill stages that record how a security ENDED, and the ticker it ended under.

Why. Survivorship gate G03 (zone 07 training authorization) needs universe
members that later became delisted, acquired or bankrupt. Before these stages
nothing in the backfill recorded terminal evidence, and the symbol rule parked
every security that had left the 13(f) lists (its only ticker was OpenFIGI's
current one), so an ended security had neither a status nor bars.

The stages, in order (``STAGE_ORDER`` in ``data.backfill.stages``)::

    ftd_tickers          one unit per fails-to-deliver file   -> validated, effective-dated tickers of
                                                                  EVERY security of the plan (live and ended)
    form25_index         one unit per EDGAR quarterly index    -> candidate Form 25 / 25-NSE filings
    delisting_evidence   one unit per candidate filing         -> CIK links (cover pages), delisted
                                                                  status evidence, Form 25 cash terms
    (raw_bars, corporate_actions, action_reconcile)
    terminal_values      one unit per terminal security        -> terminal value evidence

Which securities
----------------
``ftd_tickers`` validates tickers for every security of the plan
(``ftd_scope``: each registry security with a CUSIP mapping, restricted by
``RESEARCH_BACKFILL_ONLY_CUSIPS``). Fails-to-deliver files list live securities
as much as ended ones, and a live security whose OpenFIGI answer was ambiguous
(or missing) otherwise has no ticker the symbol rule may use: the pilot parked
JNJ as ``no_defensible_symbol`` for that reason. The files planned are those
overlapping the plan's bar range (start date to end date) when the plan has a
live security, plus the window of each ended candidate. Each file is one unit:
it is downloaded and parsed ONCE and applied to every security of the plan, so
the request count does not grow with the number of securities (about 24 files
a year, about 265 for 2016-01 to 2026-11, plus the page that lists them).

The Form 25 stages look only at "ended candidates": securities of the registry
whose 13(f) CUSIP left the lists (the newest stored list does not show it, or
shows it as DELETED), restricted by ``RESEARCH_BACKFILL_ONLY_CUSIPS`` like every
other stage. Each candidate has a window around the last list that showed it;
only the EDGAR quarters that overlap a window are planned.

Validated historical tickers (``ftd_tickers``)
----------------------------------------------
Source: SEC fails-to-deliver files (``sec_ftd``): per settlement date, CUSIP +
symbol. A row says the CUSIP carried that symbol on that date. It is the
existing validation standard for a ticker: the discovery adapter
(``adapters.mappings_from_discovery_records``) stores exactly such a window as a
VALIDATED ticker row, and ``ticker_intervals`` calls it ``observed``. This stage
writes the same row (source ``sec_ftd``, ``valid_from``/``valid_to`` = the first
and last settlement date of the pair in the file, ``known_at`` = the file's
``available_at``), only for a CUSIP of a security of the plan, and only when the
file itself is unambiguous about it:

* the CUSIP passes its check digit
* the symbol is not an NSCC placeholder ending in XXXX or ZZZZ (``placeholder_symbol``)
* no other CUSIP carries the same symbol on overlapping dates in the file
  (``ticker_shared_in_file``), and the CUSIP carries no other symbol on
  overlapping dates (``cusip_two_symbols_in_file``)

What is skipped is counted with its reason in the unit's evidence. Two
securities validated for one ticker on overlapping dates are both kept and a
review flag is raised (``ticker_intervals.FLAG_OBSERVATION_CONFLICT``); the
symbol rule then refuses that ticker for both. A settlement date lags the trade
by the settlement cycle (T+1..T+3), so a window can run a few days past the last
trade; the symbol rule caps it at the delisting.

The Form 25 itself names no ticker and no CUSIP (``sec_form25``), so it is not
a ticker source. OpenFIGI answers today's ticker and stays unvalidated.

Delisting evidence (``form25_index`` -> ``delisting_evidence``)
--------------------------------------------------------------
Source: SEC Form 25 (issuer) and 25-NSE (exchange), found in the EDGAR quarterly
form index (``sec_delisting``) and read from the full submission
(``sec_form25.parse_form25_submission``).

* Which filings are fetched: an index row of a Form 25 family form whose
  company name shares words with a candidate's 13(f) issuer name
  (``validation.name_similarity`` >= ``NAME_MIN_SIMILARITY``), filed inside the
  candidate's window. This only limits what is downloaded; it never links a
  filing to a security.
* Which security a notice is about: ``cik_link.decide_link`` (#243), unchanged:
  a STRONG link of the issuer's CIK to a security of the class the notice names.
  When the issuer has no such link yet, the stage reads the cover page of up to
  ``RESEARCH_BACKFILL_COVER_FILINGS_PER_NOTICE`` of the issuer's 10-K / 10-Q /
  8-K / 20-F filed in the 400 days before the notice
  (``sec_issuer_facts.parse_cover_page_instance``; tagged cover pages exist
  from mid-2019) and proposes links with ``cik_link.propose_from_cover_pages``:
  strong only when the cover page's ticker resolves, on the filing date, to
  exactly one security through a VALIDATED ticker row (here, usually a
  fails-to-deliver window). An inferred or OpenFIGI ticker never links.
* Known-at: the EDGAR acceptance time (``sec_form25.form25_known_at``: the
  acceptance day when accepted by 09:30 ET, else the next day), and never
  before the link it rests on was knowable.
* Effective date: the removal date the exchange states in its notice, else the
  filing date + 10 days (17 CFR 240.12d2-2(d)(1); ``sec_form25.form25_effective_date``).
* What is recorded: ``cik_link.apply_form25_notices`` -> ``delisted`` status
  evidence in the security master (append-only, effective-dated, source =
  form + accession, the rule provision in the note), failure NOT confirmed. An
  amendment is never a delisting; one that says the original was filed in error
  records ``active``. A 12d2-2(a)(3) notice that states cash terms also yields a
  shareholder-recovery-value record (``terminal_evidence.terminal_evidence_from_form25``),
  stored now and applied by ``terminal_values``.
* Unresolved: a notice whose link is missing, ambiguous or unreadable is PARKED
  with the reason (``unresolved_link``), never guessed. A notice about another
  class of the issuer (notes, warrants) is done as ``not_our_class``.

Terminal values (``terminal_values``)
-------------------------------------
No new policy. The status store's priority order and the producers of #243
(``terminal_evidence``) are used as they are: recovery values stated in a Form
25-NSE or by the vendor's merger corporate actions, and the final trading price
derived from the raw store's last bar (switched on by default there, and not
for confirmed failures). ``apply_terminal_evidence`` decides what becomes
status evidence. A security with no accepted record keeps a terminal return
of ``unavailable``, which zone 06 flags (``terminal_return_unavailable``) and
which blocks training authorization: nothing is assumed.

Bounds. Every SEC request goes through ONE ``SECDownloader`` for the job
(``BackfillContext.sec``): ``app.services.sec_http`` (7 requests/s process-wide,
circuit breaker on 403/429), ``EDGAR_USER_AGENT``, and a raw cache under
``RESEARCH_BACKFILL_DATA_DIR`` so a re-run resumes without re-downloading.
The stages refuse before any request when the User-Agent has no contact
address (SEC answers 403 and trips the breaker).
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import pandas as pd
from sqlalchemy.orm import Session

from app.models.security_master import SecurityIdentifierMapping, SecurityReviewFlag, SecurityStatusEvidence
from data.backfill.models import DONE, PARKED, RETRY
from data.backfill.plan import PlanStore, Result, UnitSpec
from data.backfill.stages import (ACTIONS, LIST_SOURCE, RAW_BARS, RECONCILE, REGISTRY, Stage, _payload, _waiting)

FTD_TICKERS, FORM25_INDEX, DELISTING, TERMINAL = (
    "ftd_tickers", "form25_index", "delisting_evidence", "terminal_values")
SEC_EVIDENCE_STAGES = (FTD_TICKERS, FORM25_INDEX, DELISTING)

FTD_SOURCE = "sec_ftd"
FTD_FIRST_HALF_MONTH = date(2009, 7, 1)      # half-month files start July 2009 (earlier: quarterly archives)
FTD_WINDOW_BEFORE_DAYS = 450                 # cover pages up to 400 days before a notice need a ticker then
FTD_WINDOW_AFTER_DAYS = 120
FORM25_WINDOW_BEFORE_DAYS = 365
FORM25_WINDOW_AFTER_DAYS = 200               # a CUSIP leaves the list at the first list after it was removed
PUBLICATION_MARGIN_DAYS = 7                  # plan a file only once it is due
NAME_MIN_SIMILARITY = 0.5                    # validation.name_similarity: prefilter for downloads only
# NSCC parks a symbol on a retiring or not-yet-effective CUSIP with an XXXX or ZZZZ suffix
# ("CPACXXXX" on the old CUSIP, "CPACZZZZ" on the new one, days around a CUSIP change).
# It is not an exchange ticker, so it is never a validated one.
FTD_PLACEHOLDER_SYMBOL_RE = re.compile(r"^[A-Z0-9.]+(?:XXXX|ZZZZ)$")
COVER_FORMS = frozenset({"10-K", "10-K/A", "10-Q", "10-Q/A", "8-K", "8-K/A", "20-F", "20-F/A"})
COVER_TAGGING_FROM = date(2019, 6, 15)       # cover-page dei tags start with the inline XBRL phase-in
COVER_MAX_AGE_DAYS = 400                     # cik_link.DEFAULT_MAX_LINK_AGE_DAYS
EQUITY_KINDS = ("equity", "adr")             # the 13(f) classes the registry ingests as common stock / ADRs
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"


# ---------------------------------------------------------------------------
# Shared
# ---------------------------------------------------------------------------

class CacheArea:
    """The job's one ``SECDownloader`` with a sub-directory of its raw cache, so every
    SEC source shares the limiter, the breaker and the request count."""

    def __init__(self, downloader: Any, prefix: str) -> None:
        self.downloader = downloader
        self.prefix = prefix.rstrip("/") + "/"

    @property
    def user_agent(self) -> str:
        return self.downloader.user_agent

    @property
    def network_calls(self) -> int:
        return self.downloader.network_calls

    def get(self, url: str, cache_name: Optional[str] = None, ttl_h: Optional[float] = None) -> bytes:
        from data.providers.identifiers.sec_download import cache_name_for

        return self.downloader.get(url, cache_name=self.prefix + (cache_name or cache_name_for(url)), ttl_h=ttl_h)


@dataclass(frozen=True)
class EndedCandidate:
    security_id: str
    cusips: Tuple[str, ...]
    names: Tuple[str, ...]           # 13(f) issuer names (first and last)
    last_listed: date                # content date of the last 13(f) list that shows the CUSIP

    def window(self, before: int, after: int) -> Tuple[date, date]:
        return self.last_listed - timedelta(days=before), self.last_listed + timedelta(days=after)


def ended_candidates(session: Session, lists: Any, only: Sequence[str] = ()) -> Dict[str, EndedCandidate]:
    """Securities of the registry whose 13(f) CUSIP left the lists (module docstring)."""
    from data.providers.identifiers.sec_13f_list import parse_quarter
    from data.providers.identifiers.validation import cusip_history

    hist = cusip_history(lists.load_13f_lists())
    if hist.empty:
        return {}
    newest = max(parse_quarter(q) for q in hist["last_quarter"])
    left = hist[hist["is_mappable"] & ((hist["last_quarter"].map(parse_quarter) < newest)
                                       | (hist["last_status"] == "DELETED"))]
    if only:
        left = left[left["cusip"].isin(set(only))]
    if left.empty:
        return {}
    cusips = sorted(left["cusip"])
    owners: Dict[str, Set[str]] = {}
    for i in range(0, len(cusips), 500):
        rows = (session.query(SecurityIdentifierMapping.value, SecurityIdentifierMapping.security_id)
                .filter(SecurityIdentifierMapping.id_type == "cusip", SecurityIdentifierMapping.source == LIST_SOURCE,
                        SecurityIdentifierMapping.value.in_(cusips[i:i + 500]),
                        SecurityIdentifierMapping.validation_status != "rejected").all())
        for value, sid in rows:
            owners.setdefault(value, set()).add(sid)
    out: Dict[str, EndedCandidate] = {}
    for r in left.to_dict("records"):
        sids = owners.get(r["cusip"], set())
        if len(sids) != 1:            # not in the registry, or one CUSIP on two IDs: not ours to decide here
            continue
        sid = next(iter(sids))
        last = pd.Timestamp(r["last_content_as_of"]).date()
        names = tuple(dict.fromkeys(n for n in (r["issuer_name_first"], r["issuer_name_last"]) if n))
        prev = out.get(sid)
        if prev is not None:
            last = max(last, prev.last_listed)
            names = tuple(dict.fromkeys(prev.names + names))
        out[sid] = EndedCandidate(sid, tuple(sorted(set((prev.cusips if prev else ()) + (r["cusip"],)))), names, last)
    return out


def ftd_scope(session: Session, only: Sequence[str] = ()) -> Dict[str, str]:
    """CUSIP -> security ID for every security of the plan whose fails-to-deliver rows may give
    it a validated ticker: each CUSIP the registry maps (latest version not rejected, any
    source: the 13(f) list or OpenFIGI's answer for a listed CUSIP) to exactly one security.
    A CUSIP on two security IDs is left out: which one a row is about is not ours to decide here.
    ``only`` (``RESEARCH_BACKFILL_ONLY_CUSIPS``) restricts it."""
    q = session.query(SecurityIdentifierMapping).filter(SecurityIdentifierMapping.id_type == "cusip")
    if only:
        q = q.filter(SecurityIdentifierMapping.value.in_(sorted(set(only))))
    latest: Dict[Tuple[str, str], SecurityIdentifierMapping] = {}
    for r in q.all():
        k = (r.security_id, r.mapping_key)
        if k not in latest or r.version > latest[k].version:
            latest[k] = r
    owners: Dict[str, Set[str]] = {}
    for r in latest.values():
        if r.validation_status != "rejected":
            owners.setdefault(r.value, set()).add(r.security_id)
    return {c: next(iter(sids)) for c, sids in sorted(owners.items()) if len(sids) == 1}


def _union_overlaps(windows: Sequence[Tuple[date, date]], lo: date, hi: date) -> bool:
    return any(a <= hi and lo <= b for a, b in windows)


def _ua_refusal(stage: str, plan: PlanStore, downloader: Any) -> Optional[str]:
    from data.providers.identifiers.sec_download import sec_user_agent_problem

    if plan.units(stage) and not plan.outstanding(stage):
        return None
    problem = sec_user_agent_problem(downloader.user_agent)
    if problem:
        return f"stage {stage} cannot start: {problem}. SEC refuses such requests (HTTP 403); nothing was requested."
    return None


class _SecStage(Stage):
    def __init__(self, ctx):
        super().__init__(ctx)
        self._candidates: Optional[Dict[str, EndedCandidate]] = None

    def candidates(self, session) -> Dict[str, EndedCandidate]:
        if self._candidates is None:
            self._candidates = ended_candidates(session, self.ctx.lists, self.ctx.cfg.only_cusips)
        return self._candidates

    def _lists_refusal(self, plan: PlanStore) -> Optional[str]:
        if plan.units(self.name) and not plan.outstanding(self.name):
            return None          # a finished stage needs nothing (a worker that runs only the later stages)
        if self.ctx.lists.load_13f_lists().empty:
            return (f"stage {self.name} cannot start: no 13(f) list is stored under {self.ctx.lists.root}; the "
                    "ended securities are those whose CUSIP left the lists.")
        return None


# ---------------------------------------------------------------------------
# 1. Validated historical tickers from fails-to-deliver files
# ---------------------------------------------------------------------------

def half_month_keys(lo: date, hi: date) -> List[Tuple[str, date, date, date]]:
    """(key, first day, last day, scheduled publication) of every half-month file overlapping [lo, hi]."""
    out = []
    d = max(date(lo.year, lo.month, 1), FTD_FIRST_HALF_MONTH)
    while d <= hi:
        month_end = (pd.Timestamp(d) + pd.offsets.MonthEnd(0)).date()
        for half, a, b, sched in (("a", d, d.replace(day=15), month_end),
                                  ("b", d.replace(day=16), month_end, month_end + timedelta(days=15))):
            if a <= hi and lo <= b:
                out.append((f"{d.year}{d.month:02d}{half}", a, b, sched))
        d = month_end + timedelta(days=1)
    return out


def ftd_ticker_observations(obs: pd.DataFrame, wanted: Dict[str, str]) -> Tuple[List[dict], Counter]:
    """Rows of ``sec_ftd.symbol_observations`` for the CUSIPs in ``wanted`` (CUSIP -> security ID)
    that the file itself does not contradict. Returns (kept rows, skipped reasons)."""
    skipped: Counter = Counter()
    kept: List[dict] = []
    if obs.empty:
        return kept, skipped
    rows = obs.to_dict("records")
    by_symbol: Dict[str, List[dict]] = {}
    by_cusip: Dict[str, List[dict]] = {}
    for r in rows:
        if FTD_PLACEHOLDER_SYMBOL_RE.match(r["symbol"] or ""):
            continue                  # a placeholder contradicts nothing (it is not a ticker)
        by_symbol.setdefault(r["symbol"], []).append(r)
        by_cusip.setdefault(r["cusip"], []).append(r)

    def overlaps(a: dict, b: dict) -> bool:
        return (a["first_settlement_date"] <= b["last_settlement_date"]
                and b["first_settlement_date"] <= a["last_settlement_date"])

    for r in rows:
        if r["cusip"] not in wanted:
            continue
        if not r["symbol"]:
            skipped["no_symbol"] += 1
        elif FTD_PLACEHOLDER_SYMBOL_RE.match(r["symbol"]):
            skipped["placeholder_symbol"] += 1
        elif r["cusip_check"] != "ok":
            skipped[f"cusip_{r['cusip_check']}"] += 1
        elif any(o["cusip"] != r["cusip"] and overlaps(o, r) for o in by_symbol[r["symbol"]]):
            skipped["ticker_shared_in_file"] += 1
        elif any(o["symbol"] != r["symbol"] and overlaps(o, r) for o in by_cusip[r["cusip"]]):
            skipped["cusip_two_symbols_in_file"] += 1
        else:
            kept.append(r)
    return kept, skipped


def record_ticker_conflicts(session: Session, tickers: Sequence[str]) -> int:
    """A review flag for every two securities validated for one ticker on overlapping dates."""
    from data.security_master.ticker_intervals import (FLAG_OBSERVATION_CONFLICT, SOURCE_PREFIX,
                                                       build_ticker_intervals, observations_from_registry)

    if not tickers:
        return 0
    # Only a ticker that two securities hold validated rows of can conflict. Asking that first
    # keeps the interval build small: with every security of the plan in scope a file has
    # thousands of tickers, nearly all held by one security only.
    from sqlalchemy import distinct, func

    wanted = sorted(set(tickers))
    shared: Set[str] = set()
    for i in range(0, len(wanted), 500):
        shared |= {v for v, n in session.query(SecurityIdentifierMapping.value,
                                               func.count(distinct(SecurityIdentifierMapping.security_id)))
                   .filter(SecurityIdentifierMapping.id_type == "ticker",
                           SecurityIdentifierMapping.validation_status == "validated",
                           SecurityIdentifierMapping.value.in_(wanted[i:i + 500]))
                   .group_by(SecurityIdentifierMapping.value) if n > 1}
    if not shared:
        return 0
    tickers = sorted(shared)
    sids = sorted({sid for (sid,) in session.query(SecurityIdentifierMapping.security_id)
                   .filter(SecurityIdentifierMapping.id_type == "ticker",
                           SecurityIdentifierMapping.value.in_(tickers))})
    obs = [o for o in observations_from_registry(session, sids) if o.ticker in set(tickers)]
    raised = 0
    for c in build_ticker_intervals(obs, max_gap_days=0, max_edge_days=0).conflicts:
        detail = (f"ticker {c.ticker} observed for {', '.join(c.security_ids)} on overlapping dates "
                  f"{c.start}..{c.end} ({', '.join(c.sources)}); both kept, neither preferred")
        if session.query(SecurityReviewFlag).filter_by(kind=FLAG_OBSERVATION_CONFLICT, detail=detail).first() is None:
            session.add(SecurityReviewFlag(security_id=None, kind=FLAG_OBSERVATION_CONFLICT, detail=detail,
                                           source=SOURCE_PREFIX))
            raised += 1
    session.flush()
    return raised


class FtdTickersStage(_SecStage):
    """One unit per fails-to-deliver file, applied to every security of the plan (module
    docstring). Unit keys are ``ftd:all:<file>``: before 2026-12-12 the stage covered only
    ended securities under keys ``ftd:<file>``; those finished units stay as they are and the
    same files are applied again to the whole plan from the raw cache (no new download)."""

    name = FTD_TICKERS

    def __init__(self, ctx):
        super().__init__(ctx)
        self._scope: Optional[Dict[str, str]] = None

    def scope(self, session) -> Dict[str, str]:
        if self._scope is None:
            self._scope = ftd_scope(session, self.ctx.cfg.only_cusips)
        return self._scope

    def _area(self) -> CacheArea:
        return CacheArea(self.ctx.sec, "fails_to_deliver")

    def prerequisite(self, session, plan):
        return (_waiting(plan, REGISTRY, self.name) or self._lists_refusal(plan)
                or _ua_refusal(self.name, plan, self.ctx.sec))

    def windows(self, session) -> List[Tuple[date, date]]:
        """Date ranges whose files are planned: the bar range when a live security is in the plan,
        and the window of each ended candidate (which may reach before the start date)."""
        cands = self.candidates(session)
        windows = [c.window(FTD_WINDOW_BEFORE_DAYS, FTD_WINDOW_AFTER_DAYS) for c in cands.values()]
        ended = {cu for c in cands.values() for cu in c.cusips}
        if any(cu not in ended for cu in self.scope(session)):
            cfg = self.ctx.cfg
            windows.append((cfg.start_date, cfg.end_date or self.ctx.today()))
        return windows

    def plan(self, session, plan):
        if not self.scope(session):
            return []
        windows = self.windows(session)
        if not windows:
            return []
        due = self.ctx.today() - timedelta(days=PUBLICATION_MARGIN_DAYS)
        lo, hi = min(a for a, _ in windows), max(b for _, b in windows)
        return [UnitSpec(self.name, f"ftd:all:{key}", FTD_SOURCE, {"key": key}, start_date=a, end_date=b)
                for key, a, b, sched in half_month_keys(lo, hi)
                if sched <= due and _union_overlaps(windows, a, b)]

    def estimate_calls(self, outstanding_units):
        return float(outstanding_units)          # one zip per file; the listing page is cached for a day

    def execute(self, session, units):
        from data.providers.identifiers.sec_download import SECFetchError
        from data.providers.identifiers.sec_ftd import SECFailsToDeliverProvider
        from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
        from data.security_master.registry import SecurityRegistry

        provider = SECFailsToDeliverProvider(downloader=self._area())
        wanted = self.scope(session)
        registry = SecurityRegistry(session)
        for unit in units:
            key = _payload(unit)["key"]
            before = provider.downloader.network_calls
            try:
                refs = provider.refs()
                if key not in refs:
                    newest = max((r.scheduled for r in refs.values()), default=None)
                    calls = provider.downloader.network_calls - before
                    if newest is not None and newest.date() > unit.end_date + timedelta(days=15):
                        yield unit, Result(DONE, "no_file", f"the SEC page lists no fails-to-deliver file {key} "
                                           f"(it lists files up to {newest.date()})", {"key": key}, calls)
                    else:
                        yield unit, Result(RETRY, "not_published", f"file {key} is not on the SEC page yet",
                                           {"key": key}, calls, unresolved=True)
                    continue
                obs = provider.fetch_symbols(key)
            except SECFetchError as e:
                yield unit, Result(RETRY, "error", str(e)[:500], {"key": key},
                                   provider.downloader.network_calls - before)
                continue
            calls = provider.downloader.network_calls - before
            kept, skipped = ftd_ticker_observations(obs, wanted)
            added = 0
            for r in kept:
                m = IdentifierMapping(
                    subject_key=f"cusip:{r['cusip']}", id_type=IdentifierType.TICKER, value=r["symbol"],
                    known_at=pd.Timestamp(r["available_at"]).date(), source=FTD_SOURCE,
                    validation_status=ValidationStatus.VALIDATED,
                    valid_from=pd.Timestamp(r["first_settlement_date"]).date(),
                    valid_to=pd.Timestamp(r["last_settlement_date"]).date())
                added += bool(registry.add_mapping(wanted[r["cusip"]], m))
            flags = record_ticker_conflicts(session, [r["symbol"] for r in kept])
            evidence = {"key": key, "pairs_in_file": int(len(obs)),
                        "candidate_pairs": len(kept) + sum(skipped.values()),
                        "kept": len(kept), "skipped": dict(skipped), "added": added, "conflict_flags": flags,
                        "available_at": str(obs["available_at"].iloc[0].date()) if len(obs) else None}
            evidence["securities_in_plan"] = len(wanted)
            yield unit, Result(DONE, "ingested", f"{len(kept)} ticker window(s) of the plan's securities kept, "
                               f"{added} new, {sum(skipped.values())} skipped", evidence, calls, added)


# ---------------------------------------------------------------------------
# 2. Candidate Form 25 filings from the EDGAR quarterly form index
# ---------------------------------------------------------------------------

def _quarters(lo: date, hi: date) -> List[Tuple[int, int, date]]:
    out = []
    y, q = lo.year, (lo.month - 1) // 3 + 1
    while True:
        q_start = date(y, 3 * q - 2, 1)
        if q_start > hi:
            return out
        q_end = (pd.Timestamp(date(y, 3 * q, 1)) + pd.offsets.MonthEnd(0)).date()
        out.append((y, q, q_end))
        y, q = (y + 1, 1) if q == 4 else (y, q + 1)


def match_candidates(rows: pd.DataFrame, cands: Dict[str, EndedCandidate]) -> List[dict]:
    """Index rows (role issuer) whose company name is like a candidate's 13(f) name and whose filing
    date is inside its window. A prefilter for downloads, never a link."""
    from data.providers.identifiers.validation import name_similarity, name_tokens

    by_token: Dict[str, Set[str]] = {}
    for c in cands.values():
        for n in c.names:
            for t in name_tokens(n):
                by_token.setdefault(t, set()).add(c.security_id)
    out = []
    for r in rows.to_dict("records"):
        filed = pd.Timestamp(r["date_filed"]).date()
        hits = set()
        for sid in set().union(*[by_token.get(t, set()) for t in name_tokens(r["company_name"])] or [set()]):
            c = cands[sid]
            lo, hi = c.window(FORM25_WINDOW_BEFORE_DAYS, FORM25_WINDOW_AFTER_DAYS)
            if lo <= filed <= hi and max(name_similarity(r["company_name"], n) for n in c.names) >= NAME_MIN_SIMILARITY:
                hits.add(sid)
        if hits:
            out.append({"accession": r["accession"], "cik": r["cik"], "form": r["form"],
                        "date_filed": filed.isoformat(), "file_name": r["file_name"],
                        "company_name": r["company_name"], "candidates": sorted(hits)})
    return sorted(out, key=lambda x: (x["date_filed"], x["accession"]))


class Form25IndexStage(_SecStage):
    name = FORM25_INDEX

    def prerequisite(self, session, plan):
        return (_waiting(plan, FTD_TICKERS, self.name) or self._lists_refusal(plan)
                or _ua_refusal(self.name, plan, self.ctx.sec))

    def plan(self, session, plan):
        cands = self.candidates(session)
        if not cands:
            return []
        windows = [c.window(FORM25_WINDOW_BEFORE_DAYS, FORM25_WINDOW_AFTER_DAYS) for c in cands.values()]
        today = self.ctx.today()
        lo, hi = min(a for a, _ in windows), max(b for _, b in windows)
        return [UnitSpec(self.name, f"form25idx:{y}q{q}", "edgar_form_index", {"year": y, "qtr": q},
                         start_date=date(y, 3 * q - 2, 1), end_date=q_end)
                for y, q, q_end in _quarters(lo, hi)
                if q_end < today and _union_overlaps(windows, date(y, 3 * q - 2, 1), q_end)]

    def execute(self, session, units):
        from data.providers.identifiers.sec_delisting import DELISTING_FORMS, SECDelistingNoticeProvider
        from data.providers.identifiers.sec_download import SECFetchError

        provider = SECDelistingNoticeProvider(downloader=CacheArea(self.ctx.sec, "form_index"), forms=DELISTING_FORMS)
        cands = self.candidates(session)
        for unit in units:
            p = _payload(unit)
            before = self.ctx.sec.network_calls
            try:
                rows = provider.fetch_quarter(int(p["year"]), int(p["qtr"]), complete=True)
            except SECFetchError as e:
                yield unit, Result(RETRY, "error", str(e)[:500], {}, self.ctx.sec.network_calls - before)
                continue
            calls = self.ctx.sec.network_calls - before
            issuer_rows = rows[rows["role"] == "issuer"]
            found = match_candidates(issuer_rows, cands)
            yield unit, Result(DONE, "indexed", f"{len(issuer_rows)} Form 25 family filing(s), {len(found)} "
                               "about a company named like an ended security",
                               {"filings": int(len(issuer_rows)), "candidates": found}, calls)


# ---------------------------------------------------------------------------
# 3. Form 25 notices -> links -> delisted status evidence
# ---------------------------------------------------------------------------

def cover_filings(submissions: bytes, event: date, limit: int) -> List[Tuple[str, date, str]]:
    """(form, filing date, accession) of the issuer's filings whose cover page may be tagged,
    filed in the ``COVER_MAX_AGE_DAYS`` before ``event``, newest first."""
    rec = ((json.loads(submissions).get("filings") or {}).get("recent")) or {}
    forms = rec.get("form") or []
    out = []
    for i, form in enumerate(forms):
        if form not in COVER_FORMS:
            continue
        filed = date.fromisoformat(str(rec["filingDate"][i])[:10])
        if max(COVER_TAGGING_FROM, event - timedelta(days=COVER_MAX_AGE_DAYS)) <= filed <= event:
            out.append((form, filed, str(rec["accessionNumber"][i])))
    return sorted(out, key=lambda x: (x[1], x[2]), reverse=True)[:max(0, limit)]


class DelistingEvidenceStage(_SecStage):
    name = DELISTING

    def prerequisite(self, session, plan):
        waiting = _waiting(plan, FORM25_INDEX, self.name) or _waiting(plan, FTD_TICKERS, self.name)
        if waiting:
            return waiting
        if not plan.units(self.name) and not plan.count(FORM25_INDEX, [DONE]):
            return None          # nothing to plan; plan() says so with no units
        return _ua_refusal(self.name, plan, self.ctx.sec)

    def plan(self, session, plan):
        specs: Dict[str, UnitSpec] = {}
        for u in plan.units(FORM25_INDEX, DONE):
            for f in json.loads(u.evidence or "{}").get("candidates", []):
                key = f"form25:{f['accession']}"
                if key not in specs:
                    specs[key] = UnitSpec(self.name, key, "edgar_form25_body", f,
                                          start_date=date.fromisoformat(f["date_filed"]),
                                          end_date=date.fromisoformat(f["date_filed"]))
        return list(specs.values())

    def _link_by_cover_pages(self, session, cik: str, event: date) -> Dict[str, Any]:
        """Read cover pages of the issuer's recent filings and propose CIK links (module docstring)."""
        from data.providers.identifiers.sec_issuer_facts import (filing_index_url, instance_name, instance_url,
                                                                 parse_cover_page_instance)
        from data.security_master.cik_link import propose_from_cover_pages

        area = CacheArea(self.ctx.sec, "issuers")
        cik10 = str(cik).zfill(10)
        subs = area.get(SUBMISSIONS_URL.format(cik=cik10), cache_name=f"CIK{cik10}.json")
        tried, recorded = [], 0
        for form, filed, acc in cover_filings(subs, event, self.ctx.cfg.cover_filings_per_notice):
            index = area.get(filing_index_url(cik10, acc), cache_name=f"{acc}/index.json")
            name = instance_name(index)
            if not name:
                tried.append(f"{form} {acc} {filed}: no XBRL instance")
                continue
            try:
                rows = parse_cover_page_instance(area.get(instance_url(cik10, acc, name), cache_name=f"{acc}/{name}"),
                                                 accession=acc, filed=filed, form=form)
            except ValueError as e:
                tried.append(f"{form} {acc} {filed}: {e}"[:200])
                continue
            rep = propose_from_cover_pages(session, [r for r in rows if r.cik == cik10])
            recorded += len(rep.recorded)
            tried.append(f"{form} {acc} {filed}: {len(rep.recorded)} link(s), "
                         + "; ".join(why for _, why in rep.not_linked)[:300])
            if any(link.confidence.value == "strong" for link in rep.recorded):
                break
        return {"cover_filings": tried, "links_recorded": recorded}

    @staticmethod
    def _decide(session, n):
        from data.security_master.adapters import _to_date
        from data.security_master.cik_link import decide_link

        event = _to_date(n.removal_date) or _to_date(n.filed)
        return decide_link(session, cik=n.issuer_cik, class_text=n.class_text, event_date=min(event, _to_date(n.filed)),
                           knowledge_date=date.max, exchange_name=n.exchange_name,
                           classes_delimited="class_list_not_delimited" not in n.problems)

    def execute(self, session, units):
        from data.providers.identifiers.sec_download import SECFetchError
        from data.providers.identifiers.sec_form25 import (form25_effective_date, parse_form25_submission,
                                                           submission_url)
        from data.providers.identifiers.security_class import classes_named
        from data.security_master.adapters import _to_date
        from data.security_master.cik_link import apply_form25_notices
        from data.security_master.terminal_evidence import TerminalEvidenceStore, terminal_evidence_from_form25

        area = CacheArea(self.ctx.sec, "form25")
        for unit in units:
            p = _payload(unit)
            before = self.ctx.sec.network_calls
            base = {"accession": p["accession"], "cik": p["cik"], "form": p["form"], "candidates": p["candidates"]}
            try:
                raw = area.get(submission_url(p["file_name"]), cache_name=f"{p['accession']}.txt")
                n = parse_form25_submission(raw)
            except SECFetchError as e:
                yield unit, Result(RETRY, "error", str(e)[:500], base, self.ctx.sec.network_calls - before)
                continue
            except ValueError as e:
                yield unit, Result(PARKED, "unreadable", f"not a readable Form 25 submission: {e}"[:500], base,
                                   self.ctx.sec.network_calls - before)
                continue
            effective, basis = form25_effective_date(n)
            evidence = dict(base, provision=n.provision.cfr if n.provision else None, class_text=n.class_text[:200],
                            known_at=str(_to_date(n.knowable_at)), accepted=str(n.accepted),
                            effective_date=str(_to_date(effective)), effective_basis=basis,
                            problems=list(n.problems))
            if n.is_amendment and not n.withdraws_original:
                yield unit, Result(DONE, "amendment_not_a_delisting", "an amendment is never a delisting; it does "
                                   "not withdraw the original", evidence, self.ctx.sec.network_calls - before)
                continue
            named = classes_named(n.class_text, delimited="class_list_not_delimited" not in n.problems) or []
            ours = any(c.kind in EQUITY_KINDS for c in named)
            decision = self._decide(session, n)
            linkable = decision.reason_code in ("no_link", "no_linked_security_of_named_class")
            if not decision.linked and ours and linkable:
                try:
                    evidence.update(self._link_by_cover_pages(session, n.issuer_cik, decision.event_date))
                except SECFetchError as e:
                    session.rollback()
                    yield unit, Result(RETRY, "error", f"cover pages: {e}"[:500], evidence,
                                       self.ctx.sec.network_calls - before)
                    continue
                decision = self._decide(session, n)
            calls = self.ctx.sec.network_calls - before
            evidence.update(link=decision.reason_code, link_detail=decision.reason[:500],
                            link_candidates=[c.security_id for c in decision.candidates])
            if not decision.linked:
                if ours or not named:
                    yield unit, Result(PARKED, "unresolved_link", f"{decision.reason_code}: {decision.reason}"[:1000],
                                       evidence, calls)
                else:
                    yield unit, Result(DONE, "not_our_class", decision.reason[:1000], evidence, calls)
                continue
            report = apply_form25_notices(session, [n])
            cash = 0
            if not n.is_amendment:
                store = TerminalEvidenceStore(session)
                for m in decision.matches:
                    ev, _why = terminal_evidence_from_form25(n, m.security_id, m.link.known_at)
                    if ev is not None:
                        cash += bool(store.record(ev))
            evidence.update(applied=[sid for _, sid, _ in report.applied], unchanged=report.unchanged,
                            recovery_values_recorded=cash)
            if report.applied:
                yield unit, Result(DONE, "applied", f"{report.applied[0][2]} recorded for "
                                   f"{', '.join(sid for _, sid, _ in report.applied)} ({decision.reason})"[:1000],
                                   evidence, calls, len(report.applied) + cash)
            else:
                yield unit, Result(DONE, "already_recorded", "the notice is already recorded", evidence, calls, cash)

    def estimate_calls(self, outstanding_units):
        return float(outstanding_units) * (1 + 1 + 2 * self.ctx.cfg.cover_filings_per_notice) * 0.5


# ---------------------------------------------------------------------------
# 4. Terminal values (after the bars)
# ---------------------------------------------------------------------------

TERMINAL_STATUS_VALUES = ("delisted", "acquired_merged", "bankrupt")


class TerminalValuesStage(Stage):
    name = TERMINAL

    def price_source(self) -> str:
        p = self.ctx.alpaca_provider
        return getattr(p, "source_id", None) or f"alpaca:{self.ctx.cfg.feed}:raw"

    def prerequisite(self, session, plan):
        waiting = (_waiting(plan, RAW_BARS, self.name) or _waiting(plan, ACTIONS, self.name)
                   or _waiting(plan, RECONCILE, self.name) or _waiting(plan, DELISTING, self.name))
        if waiting:
            return waiting
        if session.query(SecurityStatusEvidence.id).filter(
                SecurityStatusEvidence.status.in_(TERMINAL_STATUS_VALUES)).first() is None:
            return None          # no terminal security: nothing to plan
        from sqlalchemy import inspect as sa_inspect

        from app.models.pit_evidence import PIT_EVIDENCE_TABLES

        have = set(sa_inspect(session.connection()).get_table_names())
        missing = [m.__tablename__ for m in PIT_EVIDENCE_TABLES if m.__tablename__ not in have]
        if missing:
            return (f"stage {self.name} cannot start: the evidence tables are missing ({', '.join(missing)}). "
                    "Run: python -m data.research_db create")
        return None

    def plan(self, session, plan):
        from app.models.security_master import RawPriceBar

        terminal = {sid for (sid,) in session.query(SecurityStatusEvidence.security_id)
                    .filter(SecurityStatusEvidence.status.in_(TERMINAL_STATUS_VALUES)).distinct()}
        if not terminal:
            return []
        with_bars = {sid for (sid,) in session.query(RawPriceBar.security_id)
                     .filter(RawPriceBar.source == self.price_source(),
                             RawPriceBar.security_id.in_(sorted(terminal))).distinct()}
        planned = {u.security_id for u in plan.units(self.name)}
        return [UnitSpec(self.name, f"terminal:{sid}", "terminal_evidence", {"price_source": self.price_source()},
                         security_id=sid) for sid in sorted(with_bars - planned)]

    def execute(self, session, units):
        from data.security_master.corporate_actions import CorporateActionStore
        from data.security_master.status import StatusStore
        from data.security_master.terminal_evidence import (TerminalEvidenceStore, apply_terminal_evidence,
                                                            derive_final_trading_price,
                                                            terminal_evidence_from_merger_actions)

        today = self.ctx.today()
        for unit in units:
            sid, source = unit.security_id, _payload(unit).get("price_source") or self.price_source()
            st = StatusStore(session).status_as_of(sid, today, price_source=source)
            if not st.is_terminal:
                yield unit, Result(DONE, "not_terminal", f"status on {today} is {st.status.value}",
                                   {"status": st.status.value})
                continue
            records = list(TerminalEvidenceStore(session).known_as_of(sid, today))
            mergers, merger_skipped = terminal_evidence_from_merger_actions(
                session, sid, CorporateActionStore(session).known_as_of(sid, today), price_source=source)
            records += mergers
            derived, why = derive_final_trading_price(session, sid, source, today)
            if derived is not None:
                records.append(derived)
            report = apply_terminal_evidence(session, records, price_source=source)
            after = StatusStore(session).status_as_of(sid, today, price_source=source)
            evidence = {"status": after.status.value, "terminal_basis": after.terminal.basis.value,
                        "terminal_return": after.terminal.value, "applied": [r.source for r in report.applied],
                        "held": [f"{r.source}: {reason}" for r, reason in report.held][:10],
                        "unchanged": report.unchanged, "derived_final_price": why,
                        "merger_actions_skipped": [reason for _, reason in merger_skipped][:10]}
            yield unit, Result(DONE, "applied" if report.applied else "nothing_applied",
                               f"terminal return basis {after.terminal.basis.value}"
                               + (f" ({after.terminal.detail})" if after.terminal.detail else ""),
                               evidence, 0, len(report.applied))

    def estimate_calls(self, outstanding_units):
        return 0.0


def build_evidence_stages(ctx) -> List[Stage]:
    """The stages of this module that the context can run: the SEC ones need ``ctx.sec``."""
    out: List[Stage] = []
    if ctx.sec is not None:
        out += [FtdTickersStage(ctx), Form25IndexStage(ctx), DelistingEvidenceStage(ctx)]
    out.append(TerminalValuesStage(ctx))
    return out


__all__ = ["CacheArea", "DELISTING", "DelistingEvidenceStage", "EndedCandidate", "FORM25_INDEX", "FTD_TICKERS",
           "Form25IndexStage", "FtdTickersStage", "SEC_EVIDENCE_STAGES", "TERMINAL", "TerminalValuesStage",
           "build_evidence_stages", "cover_filings", "ended_candidates", "ftd_scope", "ftd_ticker_observations",
           "half_month_keys", "match_candidates", "record_ticker_conflicts"]
