"""Backfill stages that link LIVE securities to their issuer's CIK, point in time.

Why. ``sector_sic`` reads the SIC of an issuer's filings and gives it to the
securities the issuer is linked to: validated registry CIK mappings, or STRONG
``pit_cik_security_links``. Before these stages the only producer of strong links
was ``delisting_evidence`` (the cover pages read for a Form 25 notice), so only
ended securities could ever have a sector: the pilot (plan ``pilot2``) finished
with one link and one sector row.

The stages, in order (``STAGE_ORDER`` in ``data.backfill.stages``), after
``terminal_values`` and before ``sector_sic``::

    cik_candidates    one unit per plan      -> candidate issuer CIKs per security (unit evidence)
    cik_cover_links   one unit per issuer    -> STRONG cover-page CIK links, dated by filing

Candidates (``cik_candidates``) are NOT evidence
------------------------------------------------
SEC's ``company_tickers_exchange.json`` maps today's tickers to CIKs. It is
current-only (``cik_link`` lists it as knowable on its fetch date only), so it is
used here for one thing: to decide which issuers' filings to download. Each
security's tickers (its validated fails-to-deliver tickers of any date and its
OpenFIGI ticker) are looked up in it, and the CIKs found become candidates,
together with any CIK a link row or a validated registry mapping already ties to
the security. A candidate never becomes a link by itself: a wrong candidate (a
ticker since given to another company) costs a few requests and links nothing,
because the cover-page check below fails for it.

Links (``cik_cover_links``): the ``cik_link`` rule, unchanged
------------------------------------------------------------
For each candidate issuer, the stage reads the cover page of some of its
10-K / 10-Q / 8-K / 20-F / 40-F filings (``dei:Security12bTitle``,
``dei:TradingSymbol``, ``dei:SecurityExchangeName`` in the XBRL instance; tagged
from mid-2019) and calls ``cik_link.propose_from_cover_pages``. A link is STRONG
only when the cover page's ticker resolves, on the FILING DATE, to exactly one
security through a VALIDATED ticker row (here a fails-to-deliver window, from
``ftd_tickers``). An inferred or OpenFIGI ticker never links strongly. The
link's ``observed_on`` is the filing date and its ``known_at`` the later of the
filing date + 1 and the date the validated ticker row was knowable (the
fails-to-deliver file's publication). ``sector_sic`` then uses a link only for
filings dated from ``observed_on`` to 400 days after it (``cik_link`` and
``sector`` both use ``DEFAULT_MAX_LINK_AGE_DAYS``), so a link learned in 2019
never gives a sector to a 2017 filing.

Which filings are read. Requests are spent only where a strong link is
possible: a filing qualifies when its filing date lies inside a validated ticker
window of one of the issuer's candidate securities (the cover page's ticker must
resolve on that date). Among those, the stage keeps one strong link at most
``RESEARCH_BACKFILL_COVER_LINK_SPACING_DAYS`` (default 365, under the 400-day
link age) after the previous one: it takes the latest qualifying filing inside
the spacing, falls back to earlier ones when a read gives no strong link, and
takes the next qualifying filing after a gap. At most
``RESEARCH_BACKFILL_COVER_LINK_MAX_READS`` cover pages are read per issuer.

Coverage. From the issuer's first tagged cover page (mid-2019) that falls in a
fails-to-deliver window, on to the end date, with a hole wherever two
qualifying filings are more than 400 days apart. Filings before mid-2019 have
no tagged cover page, so the sector of those years stays ``unknown`` for live
securities (the reader says so: ``no_sic_history``). Ended securities keep the
links ``delisting_evidence`` records.

Requests. All through the job's one ``SECDownloader`` (``BackfillContext.sec``:
``app.services.sec_http``, 7 requests/s process-wide, the 403/429 breaker,
``EDGAR_USER_AGENT``) with its raw cache under ``RESEARCH_BACKFILL_DATA_DIR``.
``cik_candidates``: one request per plan. ``cik_cover_links``: per issuer the
submissions JSON (plus older pages that overlap the window, rarely needed from
2019), then per cover page read one request for the XBRL instance (its name is
derived from the primary document of an inline-XBRL filing) or two when the
filing index must be read to find it. About 1 + 1.3 x years requests per issuer.
Both stages refuse before any request when the User-Agent has no contact address.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from sqlalchemy.orm import Session

from app.models.security_master import SecurityIdentifierMapping
from data.backfill.delisting import (COVER_FORMS, COVER_TAGGING_FROM, DELISTING, FTD_TICKERS, CacheArea, _ua_refusal,
                                     ftd_scope)
from data.backfill.models import DONE, PARKED, RETRY
from data.backfill.plan import PlanStore, Result, UnitSpec
from data.backfill.stages import REGISTRY, Stage, _payload, _waiting

CIK_CANDIDATES, COVER_LINKS = "cik_candidates", "cik_cover_links"
CIK_LINK_STAGES = (CIK_CANDIDATES, COVER_LINKS)

COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
SUBMISSIONS_PAGE_URL = "https://data.sec.gov/submissions/{name}"
CURRENT_FILE_TTL_H = 24.0
SUBMISSIONS_TTL_H = 24.0                 # the index grows; older pages, filing indexes and instances never change
LINK_FORMS = frozenset(COVER_FORMS | {"40-F", "40-F/A"})
CALLS_PER_READ = 1.3                     # instance, plus the filing index when the name cannot be derived


def _tkey(ticker: str) -> str:
    """A ticker as a lookup key: "BRK.B", "BRK-B" and "BRKB" are one key. Candidates only."""
    return re.sub(r"[^A-Z0-9]", "", str(ticker or "").upper())


def _digest(items: Iterable[str]) -> str:
    return hashlib.sha1(",".join(sorted(items)).encode()).hexdigest()[:16]


def _latest_rows(session: Session, sids: List[str], id_type: str) -> List[Any]:
    """Latest version of every mapping of ``id_type`` of the securities, not rejected (column rows)."""
    m = SecurityIdentifierMapping
    latest: Dict[Tuple[str, str], Any] = {}
    for i in range(0, len(sids), 500):
        for r in (session.query(m.security_id, m.mapping_key, m.version, m.value, m.validation_status,
                                m.valid_from, m.valid_to)
                  .filter(m.id_type == id_type, m.security_id.in_(sids[i:i + 500])).all()):
            k = (r.security_id, r.mapping_key)
            if k not in latest or r.version > latest[k].version:
                latest[k] = r
    return [r for r in latest.values() if r.validation_status != "rejected"]


def _has_links_table(session: Session) -> bool:
    from sqlalchemy import inspect as sa_inspect

    return sa_inspect(session.connection()).has_table("pit_cik_security_links")


def _tables_refusal(stage: str, session: Session) -> Optional[str]:
    from sqlalchemy import inspect as sa_inspect

    from app.models.pit_evidence import PIT_EVIDENCE_TABLES

    have = set(sa_inspect(session.connection()).get_table_names())
    missing = [m.__tablename__ for m in PIT_EVIDENCE_TABLES if m.__tablename__ not in have]
    if missing:
        return (f"stage {stage} cannot start: the evidence tables are missing ({', '.join(missing)}). "
                "Run: python -m data.research_db create")
    return None


# ---------------------------------------------------------------------------
# 1. Candidate issuers (a download prefilter, never evidence)
# ---------------------------------------------------------------------------

def candidate_ciks(session: Session, sids: List[str], current_rows: Iterable[Any]) -> Dict[str, List[str]]:
    """CIK -> security IDs whose tickers (validated, any date, or OpenFIGI's) the current SEC ticker
    file names under that CIK, plus CIKs that link rows or validated registry CIK mappings already
    tie to them. ``current_rows``: ``sec_issuer_facts.CurrentTickerRow``."""
    by_ticker: Dict[str, Set[str]] = {}
    for row in current_rows:
        by_ticker.setdefault(_tkey(row.ticker), set()).add(str(row.cik).zfill(10))
    out: Dict[str, Set[str]] = {}
    for r in _latest_rows(session, sids, "ticker"):
        if r.validation_status in ("validated", "unvalidated"):
            for cik in by_ticker.get(_tkey(r.value), ()):
                out.setdefault(cik, set()).add(r.security_id)
    for r in _latest_rows(session, sids, "cik"):
        if r.validation_status == "validated" and str(r.value).strip().isdigit():
            out.setdefault(str(r.value).strip().zfill(10), set()).add(r.security_id)
    if _has_links_table(session):
        from app.models.pit_evidence import CikSecurityLink

        rejected = set()
        rows = []
        for i in range(0, len(sids), 500):
            rows += session.query(CikSecurityLink).filter(CikSecurityLink.security_id.in_(sids[i:i + 500])).all()
        for r in rows:
            if r.confidence == "rejected":
                rejected.add((r.cik, r.security_id))
        for r in rows:
            if r.confidence != "rejected" and (r.cik, r.security_id) not in rejected:
                out.setdefault(r.cik, set()).add(r.security_id)
    return {cik: sorted(s) for cik, s in sorted(out.items())}


class CikCandidatesStage(Stage):
    name = CIK_CANDIDATES

    def _sids(self, session) -> List[str]:
        return sorted(set(ftd_scope(session, self.ctx.cfg.only_cusips).values()))

    def prerequisite(self, session, plan):
        waiting = (_waiting(plan, REGISTRY, self.name) or _waiting(plan, FTD_TICKERS, self.name)
                   or _waiting(plan, DELISTING, self.name))
        if waiting:
            return waiting
        return _tables_refusal(self.name, session) or _ua_refusal(self.name, plan, self.ctx.sec)

    def plan(self, session, plan):
        sids = self._sids(session)
        if not sids:
            return []
        # A new key when the plan's securities change; a finished unit is not asked again for the same set.
        return [UnitSpec(self.name, f"cik_candidates:{_digest(sids)}", "sec_company_tickers_exchange",
                         {"securities": len(sids)})]

    def execute(self, session, units):
        from data.providers.identifiers.sec_download import SECFetchError
        from data.providers.identifiers.sec_issuer_facts import parse_company_tickers_exchange

        area = CacheArea(self.ctx.sec, "cik_links")
        for unit in units:
            before = self.ctx.sec.network_calls
            try:
                raw = area.get(COMPANY_TICKERS_URL, cache_name="company_tickers_exchange.json",
                               ttl_h=CURRENT_FILE_TTL_H)
                rows = parse_company_tickers_exchange(raw, fetched=self.ctx.today())
            except SECFetchError as e:
                yield unit, Result(RETRY, "error", str(e)[:500], {}, self.ctx.sec.network_calls - before)
                continue
            except (ValueError, KeyError, TypeError) as e:
                yield unit, Result(PARKED, "unreadable", f"company_tickers_exchange.json: {e}"[:500], {},
                                   self.ctx.sec.network_calls - before)
                continue
            calls = self.ctx.sec.network_calls - before
            sids = self._sids(session)
            cands = candidate_ciks(session, sids, rows)
            covered = {sid for v in cands.values() for sid in v}
            missing = [sid for sid in sids if sid not in covered]
            evidence = {"fetched": self.ctx.today().isoformat(), "file_rows": len(rows), "securities": len(sids),
                        "with_candidate": len(covered), "without_candidate": len(missing),
                        "without_candidate_sample": missing[:20], "candidates": cands,
                        "note": "current-only file: decides which issuers' filings are read, never a link"}
            yield unit, Result(DONE, "candidates" if cands else "no_candidates",
                               f"{len(cands)} candidate issuer(s) for {len(covered)} of {len(sids)} securities",
                               evidence, calls)

    def estimate_calls(self, outstanding_units):
        return float(outstanding_units)


# ---------------------------------------------------------------------------
# 2. Strong links from cover pages
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CoverFiling:
    form: str
    filed: date
    accession: str
    primary_document: str = ""
    inline_xbrl: Optional[bool] = None        # None: the index does not say
    xbrl: Optional[bool] = None


def _flag(values: Any, i: int) -> Optional[bool]:
    if not isinstance(values, list) or i >= len(values) or values[i] in (None, ""):
        return None
    try:
        return bool(int(values[i]))
    except (TypeError, ValueError):
        return None


def cover_filings_in(block: Dict[str, Any]) -> List[CoverFiling]:
    """Filings of a submissions block (``filings.recent`` or an older page) whose cover page may be tagged."""
    forms = block.get("form") or []
    out = []
    for i, form in enumerate(forms):
        if form not in LINK_FORMS:
            continue
        try:
            filed = date.fromisoformat(str(block["filingDate"][i])[:10])
            acc = str(block["accessionNumber"][i])
        except (KeyError, IndexError, ValueError):
            continue
        docs = block.get("primaryDocument") or []
        out.append(CoverFiling(form, filed, acc, str(docs[i]) if i < len(docs) and docs[i] else "",
                               _flag(block.get("isInlineXBRL"), i), _flag(block.get("isXBRL"), i)))
    return out


def ticker_windows(session: Session, sids: List[str]) -> List[Tuple[date, Optional[date]]]:
    """Validated ticker windows of the securities (the dates a cover-page ticker can resolve on)."""
    return sorted(((r.valid_from or date.min), r.valid_to) for r in _latest_rows(session, sids, "ticker")
                  if r.validation_status == "validated")


def _inside(d: date, windows: List[Tuple[date, Optional[date]]]) -> bool:
    return any(a <= d and (b is None or d <= b) for a, b in windows)


def next_pick(eligible: List[CoverFiling], tried: Set[str], anchor: Optional[date],
              spacing_days: int) -> Optional[CoverFiling]:
    """The next filing to read (module docstring): after the last strong link (``anchor``), the
    latest untried filing at most ``spacing_days`` after it, else the first one after that."""
    remaining = [f for f in eligible if f.accession not in tried and (anchor is None or f.filed > anchor)]
    if not remaining:
        return None
    if anchor is None:
        return remaining[0]
    within = [f for f in remaining if f.filed <= anchor + timedelta(days=spacing_days)]
    return within[-1] if within else remaining[0]


class CoverLinksStage(Stage):
    name = COVER_LINKS

    def prerequisite(self, session, plan):
        waiting = _waiting(plan, CIK_CANDIDATES, self.name) or _waiting(plan, FTD_TICKERS, self.name)
        if waiting:
            return waiting
        if not plan.units(self.name) and not plan.count(CIK_CANDIDATES, [DONE]):
            return None          # nothing to plan; plan() says so with no units
        return _tables_refusal(self.name, session) or _ua_refusal(self.name, plan, self.ctx.sec)

    def window(self, plan: PlanStore) -> Tuple[date, date]:
        cfg, key = self.ctx.cfg, f"cik_cover_links_end:{plan.plan_id}"
        stored = plan.get_control(key)
        end = date.fromisoformat(stored) if stored else None
        if end is None or (cfg.end_date and cfg.end_date > end):
            end = cfg.end_date or (self.ctx.today() - timedelta(days=1))
            plan.set_control(key, end.isoformat(), "last filing date of the cover-page link plan")
        start = max(COVER_TAGGING_FROM, cfg.start_date - timedelta(days=cfg.sector_lookback_days))
        return start, end

    def plan(self, session, plan):
        by_cik: Dict[str, Set[str]] = {}
        for u in plan.units(CIK_CANDIDATES, DONE):
            for cik, sids in (json.loads(u.evidence or "{}").get("candidates") or {}).items():
                by_cik.setdefault(cik, set()).update(sids)
        if not by_cik:
            return []
        start, end = self.window(plan)
        if end < start:
            return []
        return [UnitSpec(self.name, f"cover:{cik}:{start}:{end}", "edgar_cover_page",
                         {"cik": cik, "securities": sorted(sids)}, start_date=start, end_date=end)
                for cik, sids in sorted(by_cik.items())]

    # -- reading ------------------------------------------------------------

    def _filings(self, area: CacheArea, cik: str, start: date, end: date) -> List[CoverFiling]:
        from data.providers.identifiers.sec_filing_header import page_overlaps

        body = json.loads(area.get(SUBMISSIONS_URL.format(cik=cik), cache_name=f"CIK{cik}.json",
                                   ttl_h=SUBMISSIONS_TTL_H))
        filings = body.get("filings") or {}
        rows = cover_filings_in(filings.get("recent") or {})
        for page in filings.get("files") or []:
            if isinstance(page, dict) and page.get("name") and page_overlaps(page, start, end):
                rows += cover_filings_in(json.loads(area.get(SUBMISSIONS_PAGE_URL.format(name=page["name"]),
                                                             cache_name=str(page["name"]))))
        seen: Dict[str, CoverFiling] = {}
        for f in rows:
            if start <= f.filed <= end and f.xbrl is not False and f.accession not in seen:
                seen[f.accession] = f
        return sorted(seen.values(), key=lambda f: (f.filed, f.accession))

    def _instance(self, area: CacheArea, cik: str, f: CoverFiling) -> Optional[bytes]:
        """The filing's XBRL instance: by the name EDGAR gives an inline-XBRL filing's instance
        (``<primary document>_htm.xml``), else (or when that is not there) from the filing index."""
        from data.providers.identifiers.sec_download import SECFetchError
        from data.providers.identifiers.sec_issuer_facts import filing_index_url, instance_name, instance_url

        doc = f.primary_document
        if f.inline_xbrl and doc.lower().endswith(".htm"):
            name = doc[:-4] + "_htm.xml"
            try:
                return area.get(instance_url(cik, f.accession, name), cache_name=f"{f.accession}/{name}")
            except SECFetchError as e:
                if "HTTP 404" not in str(e):
                    raise
        index = area.get(filing_index_url(cik, f.accession), cache_name=f"{f.accession}/index.json")
        name = instance_name(index)
        if not name:
            return None
        return area.get(instance_url(cik, f.accession, name), cache_name=f"{f.accession}/{name}")

    @staticmethod
    def _strong_dates(session, cik: str) -> List[Tuple[date, str, str]]:
        from app.models.pit_evidence import CikSecurityLink
        from data.security_master.cik_link import SOURCE_COVER

        return sorted((r.observed_on, r.security_id, r.reference or "") for r in session.query(CikSecurityLink)
                      .filter(CikSecurityLink.cik == cik, CikSecurityLink.source == SOURCE_COVER,
                              CikSecurityLink.confidence == "strong").all())

    def execute(self, session, units):
        from data.providers.identifiers.sec_download import SECFetchError
        from data.providers.identifiers.sec_issuer_facts import parse_cover_page_instance
        from data.security_master.cik_link import propose_from_cover_pages

        cfg = self.ctx.cfg
        area = CacheArea(self.ctx.sec, "cik_links")
        for unit in units:
            p = _payload(unit)
            cik, sids = str(p["cik"]).zfill(10), list(p.get("securities") or [])
            start, end = unit.start_date, unit.end_date
            before = self.ctx.sec.network_calls
            base = {"cik": cik, "securities": sids, "window": [start.isoformat(), end.isoformat()]}
            try:
                filings = self._filings(area, cik, start, end)
            except SECFetchError as e:
                m = re.search(r"retry after (\d+)", str(e))
                yield unit, Result(RETRY, "rate_limited" if m else "error", str(e)[:500], dict(base, step="index"),
                                   self.ctx.sec.network_calls - before,
                                   retry_after_s=float(m.group(1)) if m else None)
                continue
            except (ValueError, KeyError, TypeError) as e:
                yield unit, Result(PARKED, "index_unreadable", f"submissions index of CIK {cik}: {e}"[:500], base,
                                   self.ctx.sec.network_calls - before)
                continue
            windows = ticker_windows(session, sids)
            eligible = [f for f in filings if _inside(f.filed, windows)]
            # The same choices on every attempt: a retried unit reads what it read before from the
            # raw cache (no request) and recording a link twice is a no-op, so it resumes where it stopped.
            tried: Set[str] = set()
            anchor: Optional[date] = None
            reads, recorded, notes, stopped = 0, 0, [], None
            while reads < cfg.cover_link_max_reads:
                f = next_pick(eligible, tried, anchor, cfg.cover_link_spacing_days)
                if f is None:
                    break
                tried.add(f.accession)
                reads += 1
                try:
                    raw = self._instance(area, cik, f)
                except SECFetchError as e:
                    if "HTTP 404" in str(e):
                        notes.append(f"{f.form} {f.accession} {f.filed}: not found")
                        continue
                    stopped = e
                    break
                if raw is None:
                    notes.append(f"{f.form} {f.accession} {f.filed}: no XBRL instance")
                    continue
                try:
                    rows = parse_cover_page_instance(raw, accession=f.accession, filed=f.filed, form=f.form)
                except Exception as e:  # noqa: BLE001 - an unreadable instance is skipped, never guessed
                    notes.append(f"{f.form} {f.accession} {f.filed}: {type(e).__name__}: {e}"[:200])
                    continue
                rep = propose_from_cover_pages(session, [r for r in rows if r.cik == cik])
                recorded += len(rep.recorded)
                strong = [lk for lk in rep.recorded if lk.confidence.value == "strong"]
                if strong or f.accession in {acc for _, _, acc in self._strong_dates(session, cik)}:
                    anchor = f.filed
                else:
                    notes.append(f"{f.form} {f.accession} {f.filed}: no strong link; "
                                 + "; ".join(why for _, why in rep.not_linked)[:200])
            links = self._strong_dates(session, cik)
            per_sid: Dict[str, List[str]] = {}
            for on, sid, _ in links:
                per_sid.setdefault(sid, []).append(on.isoformat())
            evidence = dict(base, filings_in_window=len(filings), eligible=len(eligible), reads=reads,
                            links_recorded=recorded, strong_links={k: [v[0], v[-1], len(v)] for k, v in per_sid.items()},
                            notes=notes[:30], n_notes=len(notes))
            calls = self.ctx.sec.network_calls - before
            if stopped is not None:
                m = re.search(r"retry after (\d+)", str(stopped))
                yield unit, Result(RETRY, "rate_limited" if m else "error", str(stopped)[:500],
                                   dict(evidence, step="cover_pages"), calls, recorded,
                                   retry_after_s=float(m.group(1)) if m else None)
            elif not eligible:
                yield unit, Result(DONE, "no_eligible_filing",
                                   f"none of the {len(filings)} cover-page filing(s) of CIK {cik} in {start}..{end} "
                                   "falls inside a validated ticker window of its candidate securities",
                                   evidence, calls)
            elif links:
                yield unit, Result(DONE, "linked", f"{len(links)} strong link(s) for {len(per_sid)} security(ies), "
                                   f"{reads} cover page(s) read", evidence, calls, recorded)
            else:
                yield unit, Result(DONE, "no_strong_link", f"{reads} cover page(s) read, none linked strongly",
                                   evidence, calls, recorded)

    def estimate_calls(self, outstanding_units):
        cfg = self.ctx.cfg
        end = cfg.end_date or self.ctx.today()
        start = max(COVER_TAGGING_FROM, cfg.start_date - timedelta(days=cfg.sector_lookback_days))
        years = max(1.0, (end - start).days / 365.25)
        reads = min(float(cfg.cover_link_max_reads), years * 365.25 / max(1, cfg.cover_link_spacing_days) + 1)
        return float(outstanding_units) * (1.0 + CALLS_PER_READ * reads)


def build_cik_link_stages(ctx) -> List[Stage]:
    if ctx.sec is None or not ctx.cfg.cover_links:
        return []
    return [CikCandidatesStage(ctx), CoverLinksStage(ctx)]


__all__ = ["CIK_CANDIDATES", "CIK_LINK_STAGES", "COVER_LINKS", "CikCandidatesStage", "CoverFiling",
           "CoverLinksStage", "build_cik_link_stages", "candidate_ciks", "cover_filings_in", "next_pick",
           "ticker_windows"]
