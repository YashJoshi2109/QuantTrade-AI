"""The backfill stages, in dependency order.

    sec_13f_lists      one unit per quarter      -> official lists (parquet on the worker's disk)
    openfigi           one unit per CUSIP batch  -> OpenFIGI answers (parquet on the worker's disk)
    registry           one unit per CUSIP batch  -> security IDs and identifier mappings (research DB)
    ftd_tickers        one unit per fails-to-deliver file -> validated tickers of ended securities
    form25_index       one unit per EDGAR quarter  -> candidate Form 25 / 25-NSE filings
    delisting_evidence one unit per candidate filing -> CIK links, delisted status evidence
    raw_bars           one unit per security and date segment -> raw bar versions (research DB)
    corporate_actions  one unit per symbol batch and window   -> corporate action ledger (research DB)
    action_reconcile   one unit per stored raw-bars unit      -> verified / unconfirmable actions,
                                                                 unresolved intervals (pit tables)
    terminal_values    one unit per terminal security         -> terminal value evidence
    cik_candidates     one unit per plan                      -> candidate issuer CIKs of every security
                                                                 (SEC's current ticker file: a download
                                                                 prefilter, never evidence)
    cik_cover_links    one unit per candidate issuer          -> STRONG CIK links from cover pages, dated
                                                                 by filing (live securities)
    sector_sic         one unit per issuer CIK and window     -> the SIC each EDGAR filing header carried
                                                                 and the security-level SIC history
                                                                 (pit_sector tables). After
                                                                 delisting_evidence and cik_cover_links,
                                                                 whose strong CIK links it uses.

The four evidence stages are in ``data.backfill.delisting`` (its docstring has
the sources, the known-at and effective-date rules and the ticker validation);
the two CIK-link stages in ``data.backfill.cik_links``.

Every stage has the same four parts:

* ``prerequisite``  a clear message when the stage before has not produced
  what this one needs (it still has work outstanding, or its product is not
  there); None when the stage may start
* ``plan``          the units this stage needs, derived from what the earlier
  stages produced. Adding them is idempotent
* ``execute``       run the claimed units; yields one ``Result`` per unit
* ``estimate_calls`` vendor requests still needed for N outstanding units

Each stage delegates to the existing pipeline code and adds no rule of its
own about identity:

* security IDs are created only by ``SecurityRegistry.ingest`` and only from a
  validated FIGI or CUSIP, as before
* bars go through ``AlpacaRawIngestion.store_fetch``: raw only, fingerprint
  checked, and a range that reaches an unverified rename is refused by
  ``alias_reconcile.ingest_block_reason`` before anything is requested
* corporate actions go through ``ingest_corporate_actions`` and its
  ``KnownAtPolicy``
* the reconciliation goes through ``ActionReconciler`` (#240) exactly as
  ``scripts/alpaca_action_reconciliation.py`` uses it, but on the security's
  real ID and the raw bars already stored; the adjusted closes it fetches are
  evidence only and are never stored as prices
* every raw-bars outcome is recorded in the coverage / quality tables through
  ``AlpacaRawIngestion.record_quality`` (as ``AlpacaRawIngestion.run`` does)

Which symbol is requested for a security (``choose_request_symbols``)
--------------------------------------------------------------------
The registry is keyed by security ID; Alpaca is keyed by symbol. A symbol is
requested for a security only on evidence that it was that security's symbol
on the ``asof`` date sent with the request:

1. a VALIDATED ticker mapping (for example from SEC fails-to-deliver data):
   the one valid latest; ``asof`` = the last day of the unit, or the mapping's
   last valid day if it has ended. For a security with a terminal status (a
   Form 25 recorded by ``delisting_evidence``) its active period ends the day
   before the effective date: a ticker row starting after that is not used,
   ``asof`` is capped at that day (a symbol may be reused once the security is
   gone), the request ends there, and a date segment that starts after it is
   done without a request (``ended_before_segment``). A security that left the
   13(f) lists is therefore requested under its historical ticker for the
   period that ticker is validated. The ticker is refused when another
   security holds a validated row of the same ticker on overlapping dates
   (parked, with both IDs in the reason)
2. otherwise the ticker OpenFIGI returned together with the security's CUSIP,
   with ``asof`` = the day OpenFIGI was asked, and only when (a) the security's
   CUSIP was still on the 13(f) list on that day (13(f)-list mappings only, and
   the newest stored list is at most ``LIST_STALE_DAYS`` older than that day)
   and (b) no other security has the same ticker observation. OpenFIGI reports the LATEST ticker, so for a
   security that left the list before the fetch the ticker may since have been
   given to another company: that case is not requested
3. otherwise no request is made: the unit is parked as
   ``no_defensible_symbol`` with the reason, and shows in the status report

Rule 2 uses an UNVALIDATED mapping to choose a vendor symbol. It does not
resolve a ticker in the registry, create an ID or decide universe membership,
and the basis is recorded in each unit's evidence.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.security_master import Security, SecurityIdentifierMapping
from data.backfill.config import BackfillConfig
from data.backfill.models import BLOCKED, DONE, PARKED, PENDING, RETRY, BackfillUnit
from data.backfill.plan import PlanStore, Result, UnitSpec

SEC_LISTS, OPENFIGI, REGISTRY, RAW_BARS, ACTIONS, RECONCILE, SECTOR = (
    "sec_13f_lists", "openfigi", "registry", "raw_bars", "corporate_actions", "action_reconcile", "sector_sic")
# data.backfill.delisting (names repeated here so the order is in one place without an import cycle)
FTD_TICKERS, FORM25_INDEX, DELISTING, TERMINAL = (
    "ftd_tickers", "form25_index", "delisting_evidence", "terminal_values")
# data.backfill.cik_links
CIK_CANDIDATES, COVER_LINKS = "cik_candidates", "cik_cover_links"
# sector_sic is last: it needs the registry's CIK mappings AND the strong CIK links that
# delisting_evidence (ended securities) and cik_cover_links (live securities) record from cover
# pages, nothing in the backfill reads its output, and it is the longest SEC crawl (one header
# request per periodic filing per issuer), so running it after the bars keeps it from delaying the
# price data. The two CIK-link stages run just before it, after the bars, for the same reason.
STAGE_ORDER = (SEC_LISTS, OPENFIGI, REGISTRY, FTD_TICKERS, FORM25_INDEX, DELISTING, RAW_BARS, ACTIONS, RECONCILE,
               TERMINAL, CIK_CANDIDATES, COVER_LINKS, SECTOR)
TERMINAL_STATUSES = ("delisted", "acquired_merged", "bankrupt")
PAGE_BARS = 10000                    # Alpaca's documented page limit
SESSIONS_PER_YEAR = 252
ACTIONS_MAX_SYMBOLS = 25             # data.ingestion.alpaca_actions.MAX_SYMBOLS
ACTIONS_WINDOW_DAYS = 365 * 3        # below its MAX_SPAN_DAYS
SEC_LIST_SETTLE_DAYS = 45            # a quarter's list is planned this long after the quarter ends
LIST_SOURCE = "sec_13f_list"         # source of the 13(f) list's CUSIP mappings in the registry
LIST_STALE_DAYS = 200                # lists come out quarterly: two missed lists make the evidence too old


def _payload(unit: BackfillUnit) -> dict:
    return json.loads(unit.payload or "{}")


def _digest(items: Sequence[str]) -> str:
    return hashlib.sha1(",".join(items).encode()).hexdigest()[:16]


def _chunks(items: Sequence[Any], size: int) -> Iterator[List[Any]]:
    for i in range(0, len(items), max(1, size)):
        yield list(items[i:i + size])


def _waiting(plan: PlanStore, stage: str, me: str) -> Optional[str]:
    n = plan.outstanding(stage)
    if n:
        return (f"stage {me} cannot start: stage {stage} still has {n} unit(s) pending, in flight or waiting "
                f"to retry. Run stage {stage} to completion first (units that are parked do not hold it up).")
    return None


@dataclass
class BackfillContext:
    """What the stages share for one job: settings, the pipeline objects (built
    once, so their rate limiters are global to the job) and the clock."""
    cfg: BackfillConfig
    lists: Any = None                    # data.ingestion.security_lists.SecurityListIngestion
    alpaca_http: Any = None              # data.providers.alpaca_http.AlpacaMarketDataHttp
    alpaca_provider: Any = None          # data.providers.ohlcv.alpaca.AlpacaRawProvider
    sec_downloader: Any = None           # data.providers.identifiers.sec_download.SECDownloader (sector_sic)
    sec: Any = None                      # data.providers.identifiers.sec_download.SECDownloader (evidence stages)
    today: Callable[[], date] = date.today


class Stage:
    name = ""
    batch_size = 1

    def __init__(self, ctx: BackfillContext) -> None:
        self.ctx = ctx

    def prerequisite(self, session: Session, plan: PlanStore) -> Optional[str]:
        return None

    def plan(self, session: Session, plan: PlanStore) -> List[UnitSpec]:
        raise NotImplementedError

    def execute(self, session: Session, units: List[BackfillUnit]) -> Iterator[Tuple[BackfillUnit, Result]]:
        raise NotImplementedError

    def estimate_calls(self, outstanding_units: int) -> float:
        return float(outstanding_units)


# ---------------------------------------------------------------------------
# 1. SEC 13(f) lists
# ---------------------------------------------------------------------------

class SecListsStage(Stage):
    name = SEC_LISTS

    def prerequisite(self, session, plan):
        """Refuse before any request when SEC is certain to answer 403: every unit would
        fail, trip the SEC circuit breaker and use up its attempts. Only while the stage
        still has (or has never planned) work: a finished stage needs no User-Agent."""
        from data.providers.identifiers.sec_download import sec_user_agent_problem

        if plan.units(self.name) and not plan.outstanding(self.name):
            return None
        problem = sec_user_agent_problem(self.ctx.lists.list_provider.downloader.user_agent)
        if problem:
            return (f"stage {self.name} cannot start: {problem}. SEC refuses such requests (HTTP 403); "
                    "nothing was requested.")
        return None

    def quarters(self, last: Optional[str] = None) -> List[str]:
        """Quarters from the first configured one to ``last`` (inclusive), or to
        the last quarter that ended ``SEC_LIST_SETTLE_DAYS`` before today."""
        from data.providers.identifiers.sec_13f_list import parse_quarter, quarter_key

        year, qtr = parse_quarter(self.ctx.cfg.sec_first_quarter)
        stop = parse_quarter(last) if last else None
        cutoff = self.ctx.today() - timedelta(days=SEC_LIST_SETTLE_DAYS)
        out = []
        while True:
            end_month = qtr * 3
            q_end = date(year + (end_month == 12), (end_month % 12) + 1, 1) - timedelta(days=1)
            if (stop is not None and (year, qtr) > stop) or (stop is None and q_end > cutoff):
                return out
            out.append(quarter_key(year, qtr))
            year, qtr = (year + 1, 1) if qtr == 4 else (year, qtr + 1)

    def plan(self, session: Session, plan: PlanStore) -> List[UnitSpec]:
        """The last quarter is pinned in the plan on the first run (like the bars'
        end date), so a later run of a finished plan adds no unit and sends no
        request. ``RESEARCH_BACKFILL_SEC_LAST_QUARTER`` set later extends it."""
        from data.providers.identifiers.sec_13f_list import parse_quarter

        key = f"sec_last_quarter:{plan.plan_id}"
        pinned = plan.get_control(key)
        wanted = self.ctx.cfg.sec_last_quarter
        if pinned and not (wanted and parse_quarter(wanted) > parse_quarter(pinned)):
            last = pinned
        else:
            quarters = self.quarters(wanted or None)
            if not quarters:
                return []
            last = quarters[-1]
            plan.set_control(key, last, "last 13(f) quarter of the plan")
        return [UnitSpec(self.name, f"13f:{q}", "sec_13f_list", {"quarter": q}) for q in self.quarters(last)]

    @staticmethod
    def _record_redone(session, unit: BackfillUnit, quarter: str, summary: dict) -> None:
        """Another quarter's list was re-read (or parked) because it shared this quarter's TXT: its own
        finished unit gets the new outcome in the attempt log, so the status report does not show
        it stored from the duplicate file."""
        from data.backfill.models import utcnow_naive

        plan = None
        for other in summary.get("redone") or []:
            if other == quarter:
                continue
            row = session.query(BackfillUnit).filter_by(plan_id=unit.plan_id, unit_key=f"13f:{other}").first()
            if row is None or row.state not in (DONE, PARKED):
                continue
            plan = plan or PlanStore(session, unit.plan_id)
            parked = (summary.get("parked") or {}).get(other)
            if parked:
                res = Result(PARKED, parked["reason"], parked["detail"], {"evidence": parked["evidence"],
                                                                          "found_by": f"13f:{quarter}"})
            elif other in (summary.get("resolved") or {}):
                res = Result(DONE, summary["resolved"][other]["reason"], f"list {other} stored from its TXT: the "
                             f"other quarter sharing it ({quarter}) is settled from its own, different PDF",
                             {"found_by": f"13f:{quarter}", "resolution": summary["resolved"][other]})
            elif other in summary.get("stored", []):
                res = Result(DONE, "stored_from_pdf", f"list {other} re-read from its PDF: its TXT is the file "
                             f"of {quarter}", {"found_by": f"13f:{quarter}"})
            else:
                continue
            plan.finish(row, res, utcnow_naive())

    def execute(self, session, units):
        lists = self.ctx.lists
        for unit in units:
            quarter = _payload(unit)["quarter"]
            downloader = lists.list_provider.downloader
            before = downloader.network_calls
            summary = lists.ingest_13f_lists(quarter, quarter)
            calls = downloader.network_calls - before
            self._record_redone(session, unit, quarter, summary)
            parked = (summary.get("parked") or {}).get(quarter)
            if parked:
                # its TXT is another quarter's file and no usable PDF replaces it: never stored, a person looks
                yield unit, Result(PARKED, parked["reason"], parked["detail"],
                                   {"evidence": parked["evidence"], "redone": summary.get("redone", [])}, calls)
            elif quarter in (summary.get("resolved") or {}):
                yield unit, Result(DONE, summary["resolved"][quarter]["reason"],
                                   f"list {quarter} stored from its TXT, which another quarter shares; that "
                                   "quarter is settled from its own, different PDF", {"summary": summary}, calls)
            elif quarter in summary["stored"]:
                yield unit, Result(DONE, "stored", f"list {quarter} stored", {"summary": summary}, calls)
            elif quarter in summary["skipped"]:
                yield unit, Result(DONE, "already_stored", f"list {quarter} was already stored", {}, calls)
            elif quarter in summary["failed"]:
                yield unit, Result(RETRY, "error", summary["failed"][quarter], {"summary": summary}, calls)
            else:
                yield unit, Result(RETRY, "not_listed", f"the SEC index shows no machine-readable 13(f) list for "
                                   f"{quarter} (not published yet, or the page changed)", {}, calls, unresolved=True)


# ---------------------------------------------------------------------------
# 2. OpenFIGI mapping
# ---------------------------------------------------------------------------

def _planned_ids(plan: PlanStore, stage: str, field: str = "cusips") -> set:
    done: set = set()
    for u in plan.units(stage):
        done.update(_payload(u).get(field, []))
    return done


def _wanted_cusips(lists: Any, classes: Sequence[str], only: Sequence[str] = ()) -> List[str]:
    """Mappable listed CUSIPs of ``classes``; restricted to ``only`` when it is not empty
    (``RESEARCH_BACKFILL_ONLY_CUSIPS``)."""
    from data.providers.identifiers.validation import cusip_history

    hist = cusip_history(lists.load_13f_lists())
    if hist.empty:
        return []
    want = hist[hist["is_mappable"] & hist["security_class"].isin(list(classes))]
    if only:
        want = want[want["cusip"].isin(set(only))]
    return sorted(want["cusip"].tolist())


class OpenFigiStage(Stage):
    name = OPENFIGI

    def prerequisite(self, session, plan):
        waiting = _waiting(plan, SEC_LISTS, self.name)
        if waiting:
            return waiting
        if self.ctx.lists.load_13f_lists().empty:
            return (f"stage {self.name} cannot start: no 13(f) list is stored under "
                    f"{self.ctx.lists.root}. Stage {SEC_LISTS} has not produced one on this machine (the lists "
                    "are files on the worker's disk; on a new worker run "
                    f"'python -m data.backfill reopen --stage {SEC_LISTS}' and run again).")
        return None

    def plan(self, session, plan):
        want = _wanted_cusips(self.ctx.lists, self.ctx.lists.config.identifier_map_classes,
                              self.ctx.cfg.only_cusips)
        planned = _planned_ids(plan, self.name)
        new = [c for c in want if c not in planned]
        return [UnitSpec(self.name, f"figi:{_digest(batch)}", "openfigi", {"cusips": batch})
                for batch in _chunks(new, self.ctx.cfg.openfigi_cusips_per_unit)]

    def execute(self, session, units):
        from data.providers.identifiers import openfigi as figi

        lists = self.ctx.lists
        for unit in units:
            batch = _payload(unit)["cusips"]
            provider = lists.mapping_provider
            before = provider.requests_sent
            summary = lists.map_identifiers(cusips=batch)
            calls = provider.requests_sent - before
            errors = int(summary["status"].get(figi.STATUS_ERROR, 0))
            evidence = {"requested": summary["requested"], "status": summary["status"], "cusips": len(batch)}
            if errors:
                yield unit, Result(RETRY, "error", f"{errors} of {summary['requested']} CUSIPs got no answer "
                                   "(the answered ones are stored and are not asked again)", evidence, calls)
            else:
                yield unit, Result(DONE, "mapped", f"{summary['requested']} CUSIPs asked", evidence, calls)

    def estimate_calls(self, outstanding_units):
        jobs = max(1, getattr(self.ctx.lists.mapping_provider, "max_jobs", 10)) if self.ctx.lists else 10
        return outstanding_units * -(-self.ctx.cfg.openfigi_cusips_per_unit // jobs)


# ---------------------------------------------------------------------------
# 3. Registry ingest
# ---------------------------------------------------------------------------

def correct_restated_history(session: Session, rows: List[Any], today: date) -> Tuple[List[Any], List[str]]:
    """Mapping rows re-derived after a source was corrected (a 13(f) list replaced because its TXT was
    another quarter's file) can describe an interval the registry already holds in another version,
    with a ``known_at`` from the source's own dates that is EARLIER than that version's. The registry
    is append-only and refuses a version known before the latest one, and back-dating the correction
    would rewrite what earlier point-in-time reads saw. So such a row is appended as a correction
    known TODAY: reads with a knowledge date before today keep the old answer (what the store held
    then), reads from today on get the corrected one. A row that is exactly a stored version (replay)
    and a row that is not earlier are left as they are. Returns (rows, mapping keys corrected)."""
    from dataclasses import replace

    out, corrected = [], []
    for m in rows:
        stored = session.query(SecurityIdentifierMapping).filter_by(mapping_key=m.mapping_key).all()
        if not stored:
            out.append(m)
            continue
        exact = any(r.valid_to == m.valid_to and r.known_at == m.known_at
                    and r.validation_status == m.validation_status.value for r in stored)
        latest = max(stored, key=lambda r: (r.version, r.known_at))
        if not exact and m.known_at < latest.known_at and (
                latest.valid_to != m.valid_to or latest.validation_status != m.validation_status.value):
            out.append(replace(m, known_at=max(today, latest.known_at)))
            corrected.append(m.mapping_key)
        else:
            out.append(m)
    return out, corrected


class RegistryStage(Stage):
    name = REGISTRY

    def __init__(self, ctx):
        super().__init__(ctx)
        self._frames: Optional[tuple] = None

    def prerequisite(self, session, plan):
        waiting = _waiting(plan, OPENFIGI, self.name)
        if waiting:
            return waiting
        if self.ctx.lists.load_13f_lists().empty:
            return f"stage {self.name} cannot start: no 13(f) list is stored under {self.ctx.lists.root}."
        if not plan.count(OPENFIGI, [DONE]):
            return (f"stage {self.name} cannot start: stage {OPENFIGI} has no finished unit, so no identifier "
                    "has been mapped. Security IDs are created only from validated FIGI/CUSIP evidence.")
        return None

    def plan(self, session, plan):
        from data.providers.identifiers.cusip import MAPPABLE_CLASSES

        want = _wanted_cusips(self.ctx.lists, MAPPABLE_CLASSES, self.ctx.cfg.only_cusips)
        planned = _planned_ids(plan, self.name)
        new = [c for c in want if c not in planned]
        return [UnitSpec(self.name, f"registry:{_digest(batch)}", "registry", {"cusips": batch})
                for batch in _chunks(new, self.ctx.cfg.registry_cusips_per_unit)]

    def _load(self):
        if self._frames is None:
            from data.providers.identifiers.validation import cusip_history

            self._frames = (cusip_history(self.ctx.lists.load_13f_lists()), self.ctx.lists.load_mappings())
        return self._frames

    def execute(self, session, units):
        from data.providers.identifiers import records as rec
        from data.providers.identifiers.cusip import MAPPABLE_CLASSES
        from data.security_master.adapters import mappings_from_discovery_records
        from data.security_master.registry import SecurityRegistry

        hist, mappings = self._load()
        for unit in units:
            batch = set(_payload(unit)["cusips"])
            records = (rec.mapping_records_from_13f_list(hist[hist["cusip"].isin(batch)])
                       + rec.mapping_records_from_openfigi(mappings[mappings["cusip"].isin(batch)]))
            rows, skipped = mappings_from_discovery_records(records, security_classes=MAPPABLE_CLASSES)
            rows, corrected = correct_restated_history(session, rows, self.ctx.today())
            report = SecurityRegistry(session).ingest(rows)
            evidence = {
                "cusips": len(batch), "created": len(report.created), "attached": len(report.attached),
                "deferred": len(report.deferred), "conflicts": len(report.conflicts),
                "flags_raised": report.flags_raised, "rows_added": report.rows_added,
                "rows_unchanged": report.rows_unchanged,
                "records_skipped": dict(Counter(why for _, why in skipped)),
                "corrections": len(corrected), "correction_sample": corrected[:5],
                "deferred_sample": [k for k, _ in report.deferred[:5]],
                "conflict_sample": [k for k, _ in report.conflicts[:5]],
            }
            yield unit, Result(DONE, "ingested",
                               f"{len(report.created)} created, {len(report.attached)} attached, "
                               f"{len(report.deferred)} deferred, {len(report.conflicts)} conflicts",
                               evidence, 0, report.rows_added)

    def estimate_calls(self, outstanding_units):
        return 0.0


# ---------------------------------------------------------------------------
# 4. Raw bars
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SymbolChoice:
    symbol: Optional[str]
    asof: Optional[str] = None           # YYYY-MM-DD, or None = the last day of the unit
    basis: str = ""
    reason: str = ""
    ended_on: Optional[date] = None      # effective date of the security's terminal status, when it has one


def ended_on_dates(session: Session, as_of: Optional[date] = None) -> Dict[str, Tuple[date, str]]:
    """security ID -> (effective date of its terminal status, evidence source), for every security
    whose status on ``as_of`` (default today) is delisted, acquired or bankrupt. The status store's
    own rule decides (``StatusStore.status_as_of``); a later ``active`` correction is honoured."""
    from app.models.security_master import SecurityStatusEvidence
    from data.security_master.status import StatusStore

    on = as_of or date.today()
    sids = [sid for (sid,) in session.query(SecurityStatusEvidence.security_id)
            .filter(SecurityStatusEvidence.status.in_(TERMINAL_STATUSES),
                    SecurityStatusEvidence.evidence_date <= on).distinct()]
    out: Dict[str, Tuple[date, str]] = {}
    store = StatusStore(session)
    for sid in sids:
        st = store.status_as_of(sid, on)
        ended = st.effective_date or st.evidence_date
        if st.is_terminal and ended is not None:
            out[sid] = (ended, st.evidence_source or "")
    return out


def _request_end(unit: BackfillUnit) -> date:
    """Last day requested for a raw-bars unit: the unit's end, or the day before the security's
    terminal status took effect when that is earlier (``request_end`` in the payload)."""
    end = _payload(unit).get("request_end")
    return date.fromisoformat(end) if end else unit.end_date


def newest_stored_list(lists: Any) -> Optional[date]:
    """The "current as of" date of the newest 13(f) list stored on this worker, or None
    when no list is on this machine (a worker that runs only the Alpaca stages)."""
    if lists is None:
        return None
    try:
        frame = lists.load_13f_lists()
    except Exception:  # noqa: BLE001 - unreadable files: fall back to what the registry shows
        return None
    if frame.empty or "content_as_of" not in frame:
        return None
    import pandas as pd

    newest = pd.to_datetime(frame["content_as_of"]).max()
    return None if pd.isna(newest) else newest.date()


def choose_request_symbols(session: Session, newest_list: Optional[date] = None,
                           as_of: Optional[date] = None) -> Dict[str, SymbolChoice]:
    """Request symbol per security ID (module docstring, rules 1-3). One query.

    ``newest_list`` is the date of the newest stored 13(f) list when the caller knows it
    (``newest_stored_list``). The registry alone cannot always tell: a CUSIP still on the
    newest list is stored with an open interval from its FIRST list, so when no CUSIP was
    added recently (a pilot on long-listed securities) the registry's newest first-seen
    date is years old and every OpenFIGI ticker would be refused as stale."""
    # Plain column rows, not ORM objects: with fails-to-deliver windows for every security of the plan
    # the registry holds on the order of a million ticker rows on the full universe.
    m = SecurityIdentifierMapping
    rows = (session.query(m.security_id, m.mapping_key, m.version, m.id_type, m.value, m.exchange, m.source,
                          m.validation_status, m.valid_from, m.valid_to)
            .filter(m.id_type.in_(["ticker", "cusip"])).all())
    latest: Dict[Tuple[str, str], Any] = {}
    for r in rows:
        k = (r.security_id, r.mapping_key)
        if k not in latest or r.version > latest[k].version:
            latest[k] = r
    by_sid: Dict[str, List[Any]] = {}
    for r in latest.values():
        if r.validation_status != "rejected":
            by_sid.setdefault(r.security_id, []).append(r)

    def observation(r) -> bool:
        return (r.id_type == "ticker" and r.validation_status == "unvalidated" and r.source == "openfigi"
                and r.valid_from is not None and r.valid_from == r.valid_to)

    # The newest 13(f) list known to the registry (its first-seen dates; an open
    # interval means "on the newest stored list", not "listed today").
    latest_list = max((r.valid_from for r in latest.values()
                       if r.id_type == "cusip" and r.source == LIST_SOURCE and r.valid_from), default=None)
    if newest_list is not None and (latest_list is None or newest_list > latest_list):
        latest_list = newest_list
    seen: Counter = Counter()
    for rs in by_sid.values():
        for key in {(r.value, r.exchange or "") for r in rs if observation(r)}:
            seen[key] += 1

    validated_by_value: Dict[str, List[Any]] = {}
    for rs in by_sid.values():
        for r in rs:
            if r.id_type == "ticker" and r.validation_status == "validated":
                validated_by_value.setdefault(r.value, []).append(r)
    terminal_on = ended_on_dates(session, as_of)

    def holders(r: Any, last: Optional[date]) -> List[str]:
        """Other securities with a validated row of the same ticker (exchange compatible) whose
        dates overlap ``r``'s, from its start to ``last`` (None: open-ended). Overlapping
        validated rows contradict each other, so neither is used to pick a vendor symbol."""
        lo, hi = r.valid_from or date.min, last or date.max
        found = set()
        for o in validated_by_value.get(r.value, []):
            if o.security_id == r.security_id or (o.exchange and r.exchange and o.exchange != r.exchange):
                continue
            if (o.valid_from or date.min) <= hi and lo <= (o.valid_to or date.max):
                found.add(o.security_id)
        return sorted(found)

    out: Dict[str, SymbolChoice] = {}
    for (sid,) in session.query(Security.security_id).order_by(Security.security_id):
        rs = by_sid.get(sid, [])
        end = terminal_on.get(sid)
        end_on = end[0] if end else None
        validated = [r for r in rs if r.id_type == "ticker" and r.validation_status == "validated"]
        if validated:
            # The active period ends the day before the effective date of a terminal status.
            cap = end_on - timedelta(days=1) if end_on else None
            usable = []
            for r in validated:
                if cap is not None and r.valid_from is not None and r.valid_from > cap:
                    continue
                last = r.valid_to if cap is None else min(r.valid_to or cap, cap)
                usable.append((r, last))
            if not usable:
                out[sid] = SymbolChoice(None, reason=(
                    f"every validated ticker of the security starts after it ended ({end[1]} effective {end_on})"),
                    ended_on=end_on)
                continue
            best, last = max(usable, key=lambda x: (x[1] is None, x[1] or date.min, x[0].valid_from or date.min))
            others = holders(best, last)
            if others:
                out[sid] = SymbolChoice(None, reason=(
                    f"validated ticker {best.value} ({best.valid_from}..{last or 'open'}) is also a validated "
                    f"ticker of {', '.join(others)} on overlapping dates: ambiguous, needs review"), ended_on=end_on)
                continue
            basis = "validated_ticker" if cap is None else "validated_ticker_active_period"
            out[sid] = SymbolChoice(best.value, last.isoformat() if last else None, basis, ended_on=end_on)
            continue
        obs = [r for r in rs if observation(r)]
        if not obs:
            out[sid] = SymbolChoice(None, reason="the registry holds no ticker for this security")
            continue
        best = max(obs, key=lambda r: r.valid_from)
        on = best.valid_from
        # Listing evidence is the 13(f) list only: OpenFIGI's own CUSIP mapping has no
        # validity range and says nothing about whether the security still trades.
        listed = [r for r in rs if r.id_type == "cusip" and r.source == LIST_SOURCE]
        if not any(c.valid_to is None or c.valid_to >= on for c in listed):
            ended = max((c.valid_to for c in listed if c.valid_to), default=None)
            out[sid] = SymbolChoice(None, reason=(
                f"only an OpenFIGI ticker observation ({best.value} on {on}) exists and the security's CUSIP "
                f"{'left the 13(f) list on ' + str(ended) if ended else 'is on no 13(f) list'}: OpenFIGI "
                "reports the latest ticker, which may since belong to another company. Needs a validated "
                "ticker mapping"))
            continue
        if latest_list is None or (on - latest_list).days > LIST_STALE_DAYS:
            out[sid] = SymbolChoice(None, reason=(
                f"only an OpenFIGI ticker observation ({best.value} on {on}) exists and the newest stored 13(f) "
                f"list is from {latest_list}, more than {LIST_STALE_DAYS} days before it: the list cannot show "
                "that the security was still listed when OpenFIGI was asked. Ingest the recent lists first"))
            continue
        if seen[(best.value, best.exchange or "")] > 1:
            out[sid] = SymbolChoice(None, reason=(
                f"ticker {best.value} was observed for {seen[(best.value, best.exchange or '')]} securities"))
            continue
        if end_on is not None and on >= end_on:
            out[sid] = SymbolChoice(None, reason=(
                f"only an OpenFIGI ticker observation ({best.value} on {on}) exists and the security ended "
                f"({end[1]} effective {end_on}) before it: today's ticker may belong to another company. "
                "Needs a validated ticker mapping"), ended_on=end_on)
            continue
        out[sid] = SymbolChoice(best.value, on.isoformat(), "openfigi_observation", ended_on=end_on)
    return out


class RawBarsStage(Stage):
    name = RAW_BARS

    def __init__(self, ctx):
        super().__init__(ctx)
        self.batch_size = ctx.cfg.alpaca_symbols_per_request
        self._ingestion: Optional[Tuple[Any, Any]] = None      # (session, AlpacaRawIngestion)

    def _ingest(self, session):
        from data.ingestion.alpaca_raw import AlpacaRawIngestion

        if self._ingestion is None or self._ingestion[0] is not session:
            self._ingestion = (session, AlpacaRawIngestion(session, self.ctx.alpaca_provider))
        return self._ingestion[1]

    def _quality(self, ingestion, outcome, unit) -> None:
        """Coverage / quality record of one outcome (#240), in the unit's transaction. For a
        security that ended inside the unit, over the range that was requested."""
        ingestion.record_quality(outcome, unit.start_date, _request_end(unit))

    def prerequisite(self, session, plan):
        waiting = (_waiting(plan, REGISTRY, self.name) or _waiting(plan, FTD_TICKERS, self.name)
                   or _waiting(plan, FORM25_INDEX, self.name) or _waiting(plan, DELISTING, self.name))
        if waiting:
            return waiting
        if not session.query(func.count(Security.security_id)).scalar():
            return (f"stage {self.name} cannot start: the security master is empty. Stage {REGISTRY} has "
                    "created no security ID, and bars are stored under a security ID only.")
        return None

    def segments(self, plan: PlanStore) -> List[Tuple[date, date]]:
        """Date segments of the plan. The end date is pinned on the first run
        so a later run plans nothing new; a later explicit end date adds a segment."""
        cfg, key = self.ctx.cfg, f"raw_bars_segments:{plan.plan_id}"
        stored = plan.get_control(key)
        segs = [(date.fromisoformat(a), date.fromisoformat(b)) for a, b in json.loads(stored)] if stored else []
        if not segs:
            segs = [(cfg.start_date, cfg.end_date or (self.ctx.today() - timedelta(days=1)))]
        elif cfg.end_date and cfg.end_date > segs[-1][1]:
            segs.append((segs[-1][1] + timedelta(days=1), cfg.end_date))
        else:
            return segs
        plan.set_control(key, json.dumps([[a.isoformat(), b.isoformat()] for a, b in segs]),
                         "date segments of the raw-bars plan")
        return segs

    def plan(self, session, plan):
        choices = choose_request_symbols(session, newest_stored_list(self.ctx.lists), as_of=self.ctx.today())
        source = f"alpaca:{self.ctx.cfg.feed}:raw"
        specs = []
        for start, end in self.segments(plan):
            if end < start:
                continue
            for sid, ch in choices.items():
                payload = {"symbol": ch.symbol, "asof": None, "basis": ch.basis, "reason": ch.reason}
                req_end = end
                if ch.ended_on is not None:
                    payload["ended_on"] = ch.ended_on.isoformat()
                    if ch.ended_on <= start:
                        # the security had ended before this segment: nothing to ask for
                        payload.update(symbol=None, skip="ended_before_segment", reason=(
                            f"the security's history ended (effective {ch.ended_on}) before {start}"))
                    elif ch.ended_on - timedelta(days=1) < end:
                        req_end = ch.ended_on - timedelta(days=1)
                        payload["request_end"] = req_end.isoformat()
                asof = ch.asof or req_end.isoformat()
                if payload["symbol"]:
                    payload["asof"] = asof
                specs.append(UnitSpec(
                    self.name, f"bars:{sid}:{start}:{end}", source, payload,
                    security_id=sid, group_key=f"{asof}|{start}|{req_end}" if payload["symbol"] else None,
                    start_date=start, end_date=end))
        # The request symbol is decided here, at plan time. A unit parked for want of a
        # defensible symbol (or not attempted yet) takes the new decision once newer evidence
        # exists (recent 13(f) lists, a validated ticker, a delisting); otherwise it would stay
        # parked for ever.
        plan.refresh_decisions(specs, reopen_outcomes=("no_defensible_symbol",),
                               reopen_if=lambda s: bool(s.payload.get("symbol") or s.payload.get("skip")))
        return specs

    def execute(self, session, units):
        from data.ingestion.alpaca_raw import SymbolIngestOutcome
        from data.security_master.alias_reconcile import ingest_block_reason

        cfg, provider = self.ctx.cfg, self.ctx.alpaca_provider
        if provider is None:
            for unit in units:
                yield unit, Result(RETRY, "error", "no Alpaca client: ALPACA_API_KEY / ALPACA_SECRET_KEY are "
                                   "not configured on this worker; nothing was requested")
            return
        ingestion = self._ingest(session)
        to_fetch: Dict[str, BackfillUnit] = {}
        for unit in units:
            p = _payload(unit)
            base = {"symbol": p.get("symbol"), "asof": p.get("asof"), "symbol_basis": p.get("basis")}
            if p.get("skip") == "ended_before_segment":
                yield unit, Result(DONE, "ended_before_segment", p.get("reason") or "",
                                   dict(base, ended_on=p.get("ended_on")))
                continue
            if not p.get("symbol"):
                yield unit, Result(PARKED, "no_defensible_symbol", p.get("reason") or "no request symbol", base)
                continue
            if not ingestion.registry.exists(unit.security_id):
                yield unit, Result(PARKED, "unresolved_security", f"unknown security_id {unit.security_id}", base)
                continue
            blocked = ingest_block_reason(session, unit.security_id, unit.start_date, _request_end(unit))
            if blocked:
                self._quality(ingestion, SymbolIngestOutcome(p["symbol"], unit.security_id, "blocked_pending_rename",
                                                             blocked, source_id=provider.source_id), unit)
                yield unit, Result(BLOCKED, "blocked_pending_rename", blocked, base)
                continue
            if p["symbol"] in to_fetch:      # two securities, one symbol: never in one request
                yield unit, Result(PENDING, "released", "same symbol as another unit of the batch", base)
                continue
            to_fetch[p["symbol"]] = unit
        if not to_fetch:
            return
        first = next(iter(to_fetch.values()))
        before = provider.http.requests_sent
        fetches = provider.fetch_raw_many(list(to_fetch), first.start_date.isoformat(), _request_end(first).isoformat(),
                                          asof=_payload(first)["asof"])
        calls = provider.http.requests_sent - before
        for i, (sym, unit) in enumerate(to_fetch.items()):
            p = _payload(unit)
            fetch = fetches[sym]
            outcome = ingestion.store_fetch(sym, unit.security_id, fetch, bulk=True, insert_rows=cfg.insert_rows)
            self._quality(ingestion, outcome, unit)
            evidence = {
                "symbol": sym, "asof": p["asof"], "symbol_basis": p["basis"], "source_id": outcome.source_id,
                "http_status": fetch.result.http_status, "symbols_in_request": len(to_fetch),
                "request_pages": fetch.pages, "inserted": outcome.inserted, "unchanged": outcome.unchanged,
                "restated": outcome.restated, "rows_skipped_null": outcome.rows_skipped_null,
                "first_bar": outcome.first_bar, "last_bar": outcome.last_bar, "fingerprint": outcome.fingerprint,
                "coverage_recorded": outcome.coverage_recorded,
            }
            if p.get("request_end"):
                evidence.update(request_end=p["request_end"], ended_on=p.get("ended_on"))
            unit_calls = calls if i == 0 else 0      # the request is counted once, on the first unit
            rows = outcome.inserted + outcome.restated
            if outcome.state == "stored":
                yield unit, Result(DONE, "stored", outcome.detail, evidence, unit_calls, rows)
            elif outcome.state == "empty_200":
                yield unit, Result(RETRY, "empty_200", outcome.detail, evidence, unit_calls, unresolved=True)
            elif outcome.state in ("rate_limited", "error"):
                yield unit, Result(RETRY, outcome.state, outcome.detail, evidence, unit_calls)
            else:   # not_found, fingerprint_mismatch: a person decides
                yield unit, Result(PARKED, outcome.state, outcome.detail, evidence, unit_calls)

    def estimate_calls(self, outstanding_units):
        cfg = self.ctx.cfg
        end = cfg.end_date or self.ctx.today()
        bars = max(1.0, (end - cfg.start_date).days / 365.25 * SESSIONS_PER_YEAR)
        per_request = max(1, cfg.alpaca_symbols_per_request)
        requests = -(-outstanding_units // per_request)
        pages = max(1.0, bars * min(per_request, max(1, outstanding_units)) / PAGE_BARS)
        return float(requests) * float(-(-pages // 1))


# ---------------------------------------------------------------------------
# 5. Corporate actions
# ---------------------------------------------------------------------------

class CorporateActionsStage(Stage):
    name = ACTIONS

    def prerequisite(self, session, plan):
        waiting = _waiting(plan, RAW_BARS, self.name)
        if waiting:
            return waiting
        if not plan.count(RAW_BARS, [DONE]):
            return (f"stage {self.name} cannot start: stage {RAW_BARS} has stored bars for no security, so there "
                    "is no security with a request symbol to ask corporate actions for.")
        return None

    def plan(self, session, plan):
        done = [u for u in plan.units(RAW_BARS, DONE) if u.last_outcome == "stored"]
        if not done:
            return []
        symbol_of: Dict[str, str] = {}
        for u in done:
            symbol_of.setdefault(u.security_id, _payload(u)["symbol"])
        start, end = min(u.start_date for u in done), max(u.end_date for u in done)
        planned: Dict[str, set] = {}
        for u in plan.units(self.name):
            planned.setdefault(f"{u.start_date}:{u.end_date}", set()).update(_payload(u)["securities"].values())
        specs = []
        w_start = start
        while w_start <= end:
            w_end = min(end, w_start + timedelta(days=ACTIONS_WINDOW_DAYS))
            have = planned.get(f"{w_start}:{w_end}", set())
            todo = sorted((sym, sid) for sid, sym in symbol_of.items() if sid not in have)
            batch: Dict[str, str] = {}
            batches: List[Dict[str, str]] = []
            for sym, sid in todo:
                if sym in batch or len(batch) >= ACTIONS_MAX_SYMBOLS:
                    batches.append(batch)
                    batch = {}
                batch[sym] = sid
            if batch:
                batches.append(batch)
            for b in batches:
                specs.append(UnitSpec(self.name, f"actions:{w_start}:{w_end}:{_digest(sorted(b.values()))}",
                                      "alpaca:corporate-actions", {"securities": b},
                                      start_date=w_start, end_date=w_end))
            w_start = w_end + timedelta(days=1)
        return specs

    def execute(self, session, units):
        from data.ingestion.alpaca_actions import ingest_corporate_actions
        from data.security_master.alpaca_actions import KnownAtPolicy

        http = self.ctx.alpaca_http
        for unit in units:
            if http is None:
                yield unit, Result(RETRY, "error", "no Alpaca client on this worker; nothing was requested")
                continue
            securities = _payload(unit)["securities"]
            before = http.requests_sent
            report = ingest_corporate_actions(
                session, http, securities, unit.start_date.isoformat(), unit.end_date.isoformat(),
                observed_on=self.ctx.today(), policy=KnownAtPolicy(self.ctx.cfg.actions_policy))
            calls = http.requests_sent - before
            evidence = {"symbols": len(securities), "http_status": report.http_status, "recorded": report.recorded,
                        "unchanged": report.unchanged, "skipped": report.skipped,
                        "policy": self.ctx.cfg.actions_policy}
            if report.status == "stored":
                yield unit, Result(DONE, "stored", f"{report.recorded} recorded, {report.unchanged} unchanged, "
                                   f"{sum(report.skipped.values())} skipped", evidence, calls, report.recorded)
            else:
                yield unit, Result(RETRY, report.status, report.detail, evidence, calls)


# ---------------------------------------------------------------------------
# 6. Reconcile reported corporate actions against the prices (#240)
# ---------------------------------------------------------------------------

RECONCILE_ACTIONS_MAX_PAGES = 10


class ActionReconcileStage(Stage):
    """One unit per raw-bars unit that stored bars: the same security, range,
    request symbol and ``asof``. Per unit, two vendor requests (plus pages):

    * adjusted closes (``adjustment=all``) through ``action_reconcile.fetch_adjusted_evidence``:
      evidence for the comparison, never written to the price store
    * the corporate actions Alpaca reports for the symbol over the range,
      mapped with ``known_at`` = the effective date (the documented upper
      bound, as in ``scripts/alpaca_action_reconciliation.py``)

    ``ActionReconciler.reconcile`` compares them with the raw closes already
    stored; ``persist`` writes only what the comparison established (verified
    and reported-unconfirmable actions with their attestation, revocations,
    blocking events over unresolved intervals). An incomplete answer from
    either request writes nothing and is retried.

    The corporate actions endpoint is keyed by today's symbol and takes no
    ``asof``: for a security whose symbol was since reused, the actions may
    belong to another company. Those cannot match this security's prices, so
    they surface as unresolved intervals (blocking), never as verified facts."""

    name = RECONCILE

    def prerequisite(self, session, plan):
        waiting = _waiting(plan, ACTIONS, self.name) or _waiting(plan, RAW_BARS, self.name)
        if waiting:
            return waiting
        from app.models.pit_data import PIT_DATA_TABLES
        from sqlalchemy import inspect as sa_inspect

        have = set(sa_inspect(session.connection()).get_table_names())
        missing = [m.__tablename__ for m in PIT_DATA_TABLES if m.__tablename__ not in have]
        if missing:
            return (f"stage {self.name} cannot start: the point-in-time tables are missing ({', '.join(missing)}). "
                    "Run: python -m data.research_db create")
        if not plan.count(RAW_BARS, [DONE]):
            return f"stage {self.name} cannot start: stage {RAW_BARS} has stored bars for no security."
        return None

    def plan(self, session, plan):
        planned = {u.unit_key for u in plan.units(self.name)}
        specs = []
        for u in plan.units(RAW_BARS, DONE):
            if u.last_outcome != "stored":
                continue
            key = f"reconcile:{u.security_id}:{u.start_date}:{u.end_date}"
            if key in planned:
                continue
            p = _payload(u)
            specs.append(UnitSpec(self.name, key, u.source, {"symbol": p["symbol"], "asof": p.get("asof")},
                                  security_id=u.security_id, start_date=u.start_date, end_date=u.end_date))
        return specs

    def execute(self, session, units):
        from data.providers.alpaca_http import CORPORATE_ACTIONS_PATH
        from data.security_master.action_reconcile import ActionReconciler, fetch_adjusted_evidence
        from data.security_master.alpaca_actions import KnownAtPolicy, map_corporate_actions

        http = self.ctx.alpaca_http
        for unit in units:
            if http is None:
                yield unit, Result(RETRY, "error", "no Alpaca client on this worker; nothing was requested")
                continue
            p = _payload(unit)
            sym, asof = p["symbol"], p.get("asof")
            start, end = unit.start_date, unit.end_date
            before = http.requests_sent
            adjusted = fetch_adjusted_evidence(http, sym, start, end, feed=self.ctx.cfg.feed, asof=asof)
            evidence: Dict[str, Any] = {"symbol": sym, "asof": asof, "adjusted_status": adjusted.http_status,
                                        "adjusted_complete": adjusted.complete}
            if not adjusted.complete:
                calls = http.requests_sent - before
                state = "rate_limited" if adjusted.http_status == 429 else "error"
                yield unit, Result(RETRY, state, f"adjusted closes incomplete: {adjusted.detail}", evidence, calls)
                continue
            paged = http.get_pages(CORPORATE_ACTIONS_PATH, {"symbols": sym, "start": start.isoformat(),
                                                           "end": end.isoformat(), "limit": 1000, "sort": "asc"},
                                   max_pages=RECONCILE_ACTIONS_MAX_PAGES)
            calls = http.requests_sent - before
            evidence["actions_status"] = paged.last.status
            if not paged.complete:
                state = "rate_limited" if paged.last.status == 429 else "error"
                yield unit, Result(RETRY, state, f"corporate actions incomplete: {paged.last.error or 'paging'}; "
                                   "nothing reconciled", evidence, calls)
                continue
            today = self.ctx.today()
            mapped = map_corporate_actions(paged.pages, observed_on=today,
                                           policy=KnownAtPolicy.EFFECTIVE_DATE_UPPER_BOUND)
            reported = [m.record for m in mapped.mapped if m.symbol == sym]
            reconciler = ActionReconciler(session)
            result = reconciler.reconcile(unit.security_id, unit.source, start, end, reported=reported,
                                          adjusted=adjusted)
            persisted = reconciler.persist(result, known_on=today)
            evidence.update(summary=result.summary(), reported=len(reported), mapping_skipped=dict(mapped.skipped),
                            actions_recorded=persisted.actions_recorded, attestations=persisted.attestations,
                            revoked=persisted.revoked, events_opened=len(persisted.events_opened),
                            events_closed=len(persisted.events_closed))
            s = result.summary()
            rows = persisted.actions_recorded + persisted.attestations + persisted.revoked
            yield unit, Result(DONE, "reconciled",
                               f"verified {s['verified']}, unconfirmable {s['reported_unconfirmable']}, "
                               f"unresolved {s['unresolved'] or 'none'}", evidence, calls, rows)

    def estimate_calls(self, outstanding_units):
        return 2.0 * outstanding_units


# ---------------------------------------------------------------------------
# 7. Point-in-time sector: the SIC each EDGAR filing header carried
# ---------------------------------------------------------------------------

SECTOR_SUBMISSIONS_TTL_H = 24.0      # the submissions index grows; the older pages and headers never change
SECTOR_HEADERS_PER_YEAR = 5          # 10-K + three 10-Q + an amendment, for the estimate only


def _sector_ciks(session: Session) -> List[str]:
    """Issuer CIKs the security master links to a security: validated registry CIK mappings
    and strong CIK links (the two link kinds ``data.security_master.sector`` uses)."""
    from sqlalchemy import inspect as sa_inspect

    from data.security_master.identifiers import IdentifierType, ValidationStatus

    ciks = {v for (v,) in session.query(SecurityIdentifierMapping.value).filter(
        SecurityIdentifierMapping.id_type == IdentifierType.CIK.value,
        SecurityIdentifierMapping.validation_status == ValidationStatus.VALIDATED.value).distinct()}
    if sa_inspect(session.connection()).has_table("pit_cik_security_links"):
        from app.models.pit_evidence import CikSecurityLink

        ciks |= {v for (v,) in session.query(CikSecurityLink.cik).filter(
            CikSecurityLink.confidence == "strong").distinct()}
    return sorted(str(c).zfill(10) for c in ciks if str(c).strip().isdigit())


class SectorSicStage(Stage):
    """One unit per issuer CIK and window. Per unit:

    1. the issuer's submissions JSON (``data.sec.gov``), used as an INDEX of
       accessions only (its ``sic`` field is current-only and is never read),
       plus the older pages whose date range overlaps the window
    2. the header of every filing of ``sector_forms`` filed in the window
       (``<accession>.hdr.sgml``) that is not stored yet, one request each
    3. one ``pit_issuer_sic_observations`` row per header, then the
       security-level history for the CIK (``derive_security_sic``)

    All SEC requests go through the job's ``SECDownloader`` (``app.services.sec_http``:
    7 requests/s process-wide, circuit breaker on 403/429, ``EDGAR_USER_AGENT``)
    and its raw cache. An accession already stored is not requested again, so a
    unit stopped by an error resumes where it stopped: what it recorded is
    committed with the ``retry`` outcome. A header that does not exist (HTTP 404)
    or names no block for the CIK is listed in the unit's evidence and skipped;
    the sector reader then sees one filing fewer, never a guessed code.

    The window runs from ``sector_lookback_days`` before the plan's start date
    (so the sector is known on the first day) to the end date, pinned on the
    first run like the bars' end date."""

    name = SECTOR

    def prerequisite(self, session, plan):
        # delisting_evidence and cik_cover_links record strong CIK links from cover pages; planning
        # before they have finished would leave those issuers out of this run (no-op for a stage
        # that is not built: it has no units).
        waiting = (_waiting(plan, REGISTRY, self.name) or _waiting(plan, DELISTING, self.name)
                   or _waiting(plan, CIK_CANDIDATES, self.name) or _waiting(plan, COVER_LINKS, self.name))
        if waiting:
            return waiting
        from sqlalchemy import inspect as sa_inspect

        from app.models.pit_sector import PIT_SECTOR_TABLES

        have = set(sa_inspect(session.connection()).get_table_names())
        missing = [m.__tablename__ for m in PIT_SECTOR_TABLES if m.__tablename__ not in have]
        if missing:
            return (f"stage {self.name} cannot start: the sector tables are missing ({', '.join(missing)}). "
                    "Run: python -m data.research_db create")
        # Same fail-fast as the other SEC stages: a User-Agent SEC is certain to refuse would trip
        # the process-wide 403 breaker and use up every unit's attempts. A finished stage needs none.
        if self.ctx.sec_downloader is not None and not (plan.units(self.name) and not plan.outstanding(self.name)):
            from data.providers.identifiers.sec_download import sec_user_agent_problem

            problem = sec_user_agent_problem(self.ctx.sec_downloader.user_agent)
            if problem:
                return (f"stage {self.name} cannot start: {problem}. SEC refuses such requests (HTTP 403); "
                        "nothing was requested.")
        return None

    def window(self, plan: PlanStore) -> Tuple[date, date]:
        cfg, key = self.ctx.cfg, f"sector_sic_end:{plan.plan_id}"
        stored = plan.get_control(key)
        end = date.fromisoformat(stored) if stored else None
        if end is None or (cfg.end_date and cfg.end_date > end):
            end = cfg.end_date or (self.ctx.today() - timedelta(days=1))
            plan.set_control(key, end.isoformat(), "last filing date of the sector plan")
        return cfg.start_date - timedelta(days=cfg.sector_lookback_days), end

    def plan(self, session, plan):
        start, end = self.window(plan)
        return [UnitSpec(self.name, f"sector:{cik}:{start}:{end}", "edgar_filing_header", {"cik": cik},
                         start_date=start, end_date=end) for cik in _sector_ciks(session)]

    def execute(self, session, units):
        import re

        from data.providers.identifiers.sec_download import SECFetchError
        from data.providers.identifiers.sec_filing_header import (header_url, page_overlaps, parse_filing_header,
                                                                  parse_submissions_index, parse_submissions_page,
                                                                  select_filings, submissions_page_url,
                                                                  submissions_url)
        from data.security_master.sector import SicObservationStore, derive_security_sic, observation_from_header

        dl = self.ctx.sec_downloader
        forms = self.ctx.cfg.sector_forms
        for unit in units:
            if dl is None:
                yield unit, Result(RETRY, "error", "no SEC downloader on this worker; nothing was requested")
                continue
            cik = _payload(unit)["cik"]
            start, end = unit.start_date, unit.end_date
            before = dl.network_calls
            store = SicObservationStore(session)

            def failed(e: Exception, evidence: Dict[str, Any], rows: int = 0) -> Result:
                m = re.search(r"retry after (\d+)", str(e))
                return Result(RETRY, "rate_limited" if m else "error", str(e)[:1000], evidence,
                              dl.network_calls - before, rows, retry_after_s=float(m.group(1)) if m else None)

            try:
                idx = parse_submissions_index(dl.get(submissions_url(cik), cache_name=f"sector/CIK{cik}.json",
                                                     ttl_h=SECTOR_SUBMISSIONS_TTL_H), cik)
                rows = list(idx.rows)
                for page in idx.extra_files:
                    if page_overlaps(page, start, end):
                        rows += parse_submissions_page(dl.get(submissions_page_url(page["name"]),
                                                              cache_name=f"sector/{page['name']}"), cik)
            except SECFetchError as e:
                yield unit, failed(e, {"cik": cik, "step": "submissions_index"})
                continue
            except ValueError as e:         # unreadable JSON: a person looks at it
                yield unit, Result(PARKED, "index_unreadable", f"submissions index of CIK {cik}: {e}"[:1000],
                                   {"cik": cik}, dl.network_calls - before)
                continue
            filings = select_filings(rows, forms, start, end)
            stored = store.recorded_accessions(cik)
            todo = [f for f in filings if f.accession not in stored]
            recorded, problems, stopped = 0, [], None
            for f in todo:
                url = header_url(cik, f.accession)
                try:
                    raw = dl.get(url, cache_name=f"sector/{cik}/{f.accession}.hdr.sgml")
                except SECFetchError as e:
                    if "HTTP 404" in str(e):
                        problems.append({"accession": f.accession, "reason": "header_not_found"})
                        continue
                    stopped = e
                    break
                header = parse_filing_header(raw, accession=f.accession)
                obs, why = observation_from_header(header, cik, index_row=f, reference=url)
                if obs is None:
                    problems.append({"accession": f.accession, "reason": why,
                                     "header_problems": list(header.problems)})
                    continue
                recorded += int(store.record(obs))
            derived = derive_security_sic(session, [cik])
            evidence = {"cik": cik, "window": [start.isoformat(), end.isoformat()], "filings_in_window": len(filings),
                        "already_stored": len(filings) - len(todo), "recorded": recorded,
                        "problems": problems[:50], "n_problems": len(problems),
                        "security_rows_recorded": derived.recorded, "unlinked_observations": len(derived.unlinked)}
            rows_written = recorded + derived.recorded
            if stopped is not None:
                yield unit, failed(stopped, {**evidence, "step": "headers"}, rows_written)
            elif not filings:
                yield unit, Result(DONE, "no_filings_in_window",
                                   f"CIK {cik} filed none of {', '.join(forms)} between {start} and {end}",
                                   evidence, dl.network_calls - before, rows_written)
            else:
                yield unit, Result(DONE, "stored", f"{recorded} header(s) recorded, {len(filings) - len(todo)} "
                                   f"already stored, {len(problems)} skipped; {derived.recorded} security row(s)",
                                   evidence, dl.network_calls - before, rows_written)

    def estimate_calls(self, outstanding_units):
        cfg = self.ctx.cfg
        end = cfg.end_date or self.ctx.today()
        years = max(1.0, ((end - cfg.start_date).days + cfg.sector_lookback_days) / 365.25)
        return float(outstanding_units) * (1.0 + SECTOR_HEADERS_PER_YEAR * years)


def build_stages(ctx: BackfillContext) -> Dict[str, Stage]:
    """Every stage the context can run. The delisting-evidence stages need ``ctx.sec`` (one
    ``SECDownloader`` for the job) and ``cfg.delisting_evidence``; the CIK-link stages also
    ``cfg.cover_links``. Without them the plan has no such units and nothing waits for them."""
    stages = [SecListsStage(ctx), OpenFigiStage(ctx), RegistryStage(ctx), RawBarsStage(ctx),
              CorporateActionsStage(ctx), ActionReconcileStage(ctx), SectorSicStage(ctx)]
    if ctx.cfg.delisting_evidence:
        from data.backfill.cik_links import build_cik_link_stages
        from data.backfill.delisting import build_evidence_stages

        stages += build_evidence_stages(ctx) + build_cik_link_stages(ctx)
    return {s.name: s for s in sorted(stages, key=lambda st: STAGE_ORDER.index(st.name))}
