"""Historical security discovery: SEC 13(f) lists, OpenFIGI identity, dated evidence.

Offline pipeline code.  Nothing here is imported by the web application and
nothing schedules it; run it by hand or from a batch job:

    python -m data.ingestion.security_lists lists --start 2019q4 --end 2020q1
    python -m data.ingestion.security_lists map --as-of 2020-06-30 --limit 200
    python -m data.ingestion.security_lists listed --as-of 2020-02-01
    python -m data.ingestion.security_lists report

Stored under ``FreeDataConfig.security_lists_dir`` (parquet, not in git):

    sec_13f_list/<quarter>.parquet   one official list (sec_13f_list.LIST_COLUMNS)
    openfigi/mappings.parquet        latest OpenFIGI answer per CUSIP (openfigi.MAPPING_COLUMNS)
    manifest.json                    per quarter: rows, available_at, or the error

Raw downloads and OpenFIGI answers are cached under ``raw_sec_13f_lists`` and
``raw_openfigi``; a rerun reads the cache and sends nothing.

The point-in-time rule
----------------------
1. Every stored row has ``available_at``: the first date the fact was public.  For
   a 13(f) list it is the list's publication estimate (``sec_13f_list`` module
   docstring), never the quarter end the list describes.
2. Every read function takes ``as_of`` and uses only rows with
   ``available_at <= as_of``.  A date without a time means the start of that day.
3. OpenFIGI answers are identity resolution, not history.  Their ``available_at`` is
   the fetch time, so ``mappings_as_of`` returns nothing for a date before the
   fetch.  ``attach_identity`` may join FIGIs onto as-of rows as opaque keys, and
   only that: membership is decided before the join and is never filtered by
   whether, or to what, a CUSIP maps.  OpenFIGI's descriptive fields (latest ticker,
   name, exchange, security type) are left out unless ``include_non_pit=True``.
   Do not use any OpenFIGI column, including the mapping status, as a model
   feature or a universe filter for dates before ``identity_fetched_at``.

This module assigns no internal security id and no lifecycle status; see
``data.providers.identifiers.records`` for the records other layers consume.
"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pandas as pd

from data.config import FreeDataConfig
from data.providers.identifiers import openfigi as figi
from data.providers.identifiers.cusip import MAPPABLE_CLASSES
from data.providers.identifiers.sec_13f_list import (LIST_COLUMNS, SEC13FListProvider, content_sha256,
                                                     parse_quarter, raw_sha256)
from data.providers.identifiers.validation import cusip_history, validate_mappings

log = logging.getLogger(__name__)

TXT_DUPLICATE = "txt_duplicates_other_quarter"
TXT_RESOLVED = "txt_shared_resolved_by_other_quarter_pdf"
PDF_ROWS_MIN_SHARE = 0.5          # a fallback PDF with fewer rows than this share of the median stored list is refused


class ListParked(Exception):
    """A quarter that must not be stored: its TXT is another quarter's file and no usable PDF replaces it."""

    def __init__(self, reason: str, detail: str, evidence: Dict[str, Any]) -> None:
        super().__init__(detail)
        self.reason, self.detail, self.evidence = reason, detail, evidence


IDENTITY_OUTPUT = ["cusip", "mapping_status", "mapping_reason", "mapping_flags", "figi", "composite_figi",
                   "share_class_figi", "identity_fetched_at"]


# ---------------------------------------------------------------------------
# point-in-time reads (pure functions over frames)
# ---------------------------------------------------------------------------

def normalize_as_of(as_of: Any) -> pd.Timestamp:
    """``as_of`` as a naive timestamp; an aware one is read on the US Eastern clock."""
    ts = pd.Timestamp(as_of)
    if pd.isna(ts):
        raise ValueError("as_of is required")
    if ts.tzinfo is not None:
        ts = ts.tz_convert("America/New_York").tz_localize(None)
    return ts


def knowable(df: pd.DataFrame, as_of: Any, column: str = "available_at") -> pd.DataFrame:
    """Rows whose ``column`` is on or before ``as_of`` (a missing date is never knowable)."""
    return df[df[column].notna() & (df[column] <= normalize_as_of(as_of))]


def list_as_of(observations: pd.DataFrame, as_of: Any) -> pd.DataFrame:
    """The newest official list that was public at ``as_of`` (empty before the first)."""
    k = knowable(observations, as_of)
    if k.empty:
        return k.copy()
    return k[k["quarter_end"] == k["quarter_end"].max()].reset_index(drop=True)


def ever_listed_as_of(observations: pd.DataFrame, as_of: Any) -> pd.DataFrame:
    """Every CUSIP on any list public at ``as_of``, including those since deleted
    (``validation.HISTORY_COLUMNS``): the survivorship-free superset."""
    return cusip_history(knowable(observations, as_of))


def mappings_as_of(mappings: pd.DataFrame, as_of: Any) -> pd.DataFrame:
    """OpenFIGI answers that had been fetched by ``as_of``.  Empty for any date before
    the first fetch: a mapping is not knowledge about the past."""
    return knowable(mappings, as_of, "fetched_at").reset_index(drop=True)


def attach_identity(rows: pd.DataFrame, mappings: Optional[pd.DataFrame],
                    include_non_pit: bool = False) -> pd.DataFrame:
    """Left-join identity keys onto ``rows`` by CUSIP.  Never drops or reorders a row.

    Adds ``IDENTITY_OUTPUT`` columns (status ``not_requested`` where no answer is
    stored) and, with ``include_non_pit=True``, OpenFIGI's descriptive columns as
    they stood at ``identity_fetched_at``."""
    cols = IDENTITY_OUTPUT + (figi.NON_PIT_COLUMNS if include_non_pit else [])
    if mappings is None or mappings.empty:
        ident = pd.DataFrame(columns=cols)
    else:
        m = mappings if "mapping_flags" in mappings.columns else validate_mappings(mappings)
        m = m[m["cusip"].notna()].sort_values("fetched_at").drop_duplicates("cusip", keep="last")
        ident = m.rename(columns={"fetched_at": "identity_fetched_at"})[cols]
    out = rows.merge(ident, on="cusip", how="left", validate="many_to_one")
    out["mapping_status"] = out["mapping_status"].fillna("not_requested")
    for c in ("mapping_reason", "mapping_flags"):
        out[c] = out[c].fillna("")
    return out


def listed_as_of(observations: pd.DataFrame, as_of: Any, classes: Optional[Iterable[str]] = MAPPABLE_CLASSES,
                 include_deleted: bool = False, mappings: Optional[pd.DataFrame] = None,
                 include_non_pit: bool = False) -> pd.DataFrame:
    """Securities on the newest list public at ``as_of``.

    ``classes`` filters on the list's own description (None = all rows);
    ``include_deleted`` keeps rows the list marks DELETED.  ``mappings`` only adds
    identity columns: the rows returned are the same with or without it."""
    snap = list_as_of(observations, as_of)
    if classes is not None:
        snap = snap[snap["security_class"].isin(list(classes))]
    if not include_deleted:
        snap = snap[snap["status"] != "DELETED"]
    snap = snap.drop_duplicates("cusip", keep="last").reset_index(drop=True)
    return attach_identity(snap, mappings, include_non_pit) if mappings is not None else snap


def coverage(observations: pd.DataFrame, mappings: Optional[pd.DataFrame], as_of: Any) -> Dict[str, Any]:
    """Counts for a report: lists and CUSIPs knowable at ``as_of`` and how the
    mappable ones are mapped today."""
    hist = ever_listed_as_of(observations, as_of)
    out: Dict[str, Any] = {
        "as_of": str(normalize_as_of(as_of).date()),
        "lists": int(knowable(observations, as_of)["quarter"].nunique()),
        "cusips_ever_listed": int(len(hist)),
        "mappable_cusips": int(hist["is_mappable"].sum()) if len(hist) else 0,
        "by_class": hist["security_class"].value_counts().to_dict() if len(hist) else {},
        "history_flags": (hist["history_flags"].str.split(";").explode().loc[lambda s: s != ""]
                          .value_counts().to_dict() if len(hist) else {}),
    }
    if mappings is not None and len(hist):
        joined = attach_identity(hist[hist["is_mappable"]][["cusip"]], mappings)
        out["mapping_status"] = joined["mapping_status"].value_counts().to_dict()
        out["mapping_flags"] = (joined["mapping_flags"].str.split(";").explode().loc[lambda s: s != ""]
                                .value_counts().to_dict())
    return out


# ---------------------------------------------------------------------------
# ingestion and storage
# ---------------------------------------------------------------------------

class SecurityListIngestion:
    """Download, parse and store the official lists; map their CUSIPs through OpenFIGI."""

    def __init__(self, config: FreeDataConfig, list_provider: Optional[SEC13FListProvider] = None,
                 mapping_provider: Optional[figi.OpenFIGIProvider] = None) -> None:
        self.config = config
        self.root = Path(config.security_lists_dir)
        self._list_provider = list_provider
        self._mapping_provider = mapping_provider

    @property
    def list_provider(self) -> SEC13FListProvider:
        if self._list_provider is None:
            c = self.config
            self._list_provider = SEC13FListProvider(
                user_agent=c.sec_user_agent, raw_dir=c.raw_sec_13f_lists, max_retries=c.sec_max_retries,
                timeout=max(c.sec_request_timeout, 60.0), publication_lag_days=c.sec_13f_publication_lag_days,
                fallback_lag_days=c.sec_13f_fallback_lag_days)
        return self._list_provider

    @property
    def mapping_provider(self) -> figi.OpenFIGIProvider:
        if self._mapping_provider is None:
            c = self.config
            self._mapping_provider = figi.OpenFIGIProvider(
                cache_dir=c.raw_openfigi, exch_code=c.openfigi_exch_code or None,
                max_retries=c.openfigi_max_retries, timeout=c.openfigi_timeout,
                cache_ttl_days=c.openfigi_cache_ttl_days)
        return self._mapping_provider

    # -- paths ------------------------------------------------------------------
    def _list_path(self, quarter: str) -> Path:
        return self.root / "sec_13f_list" / f"{quarter}.parquet"

    @property
    def _mappings_path(self) -> Path:
        return self.root / "openfigi" / "mappings.parquet"

    def _manifest(self) -> Dict[str, Any]:
        p = self.root / "manifest.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def _write_manifest(self, manifest: Dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True, default=str))

    # -- lists ------------------------------------------------------------------
    def ingest_13f_lists(self, start: Optional[str] = None, end: Optional[str] = None,
                         force: bool = False) -> Dict[str, Any]:
        """Store every machine-readable list in [start, end].  A quarter already stored
        is skipped unless ``force``; a quarter that fails is recorded and the run goes on.

        Duplicate files (seen on the real index, 2026-12-12: the 2025q3 TXT link serves the
        byte-identical 2025q1 file). Before a TXT is used its raw SHA-256 and its parsed-content
        fingerprint are compared with every OTHER quarter's (stored lists, cached raw files,
        manifest). When one matches, neither TXT can be trusted for its quarter (the file does
        not say which quarter it is), so each of those quarters is read from its own PDF instead
        (strict: the PDF must name its Year/Qtr and yield rows, and its content must not match
        another quarter's). A quarter whose PDF is missing, unparseable, of another quarter, a
        duplicate itself, or implausibly short is PARKED with reason
        ``txt_duplicates_other_quarter``: its stored file is removed and nothing is stored, unless the
        resolution rule (``_resolve_shared``) attributes the shared TXT to it: its own TXT URL names it,
        every other quarter sharing the file is settled from its OWN PDF listing different CUSIPs, and
        the TXT is no copy of a neighbouring quarter. Then it is stored from the TXT with reason
        ``txt_shared_resolved_by_other_quarter_pdf`` (the real case: 2025q1 has no PDF, 2025q3's PDF
        differs). A parked quarter is decided again whenever its partner runs.
        The check runs on stored quarters too, so the order of quarters does not matter and a
        re-run (``reopen --stage sec_13f_lists``) repairs a list stored from a duplicate TXT
        before this check existed. Summary keys: stored, skipped, failed, parked (quarter ->
        {reason, detail, evidence}), redone (other quarters re-read because of a duplicate)."""
        lo = parse_quarter(start) if start else (0, 0)
        hi = parse_quarter(end) if end else (9999, 4)
        manifest = self._manifest()
        summary: Dict[str, Any] = {"stored": [], "skipped": [], "failed": {}, "parked": {}, "redone": [],
                                   "resolved": {}}
        done: set = set()
        redone: set = set()

        def process(quarter: str, redo: bool) -> None:
            if redo:                          # re-read once, even if processed earlier in this run
                if quarter in redone:
                    return
                redone.add(quarter)
            elif quarter in done:
                return
            done.add(quarter)
            path = self._list_path(quarter)
            try:
                if path.exists() and not force and not redo:
                    # a list read from its PDF, or a TXT no other quarter shares, stays as stored
                    if (self._stored_format(quarter) != "txt" or not self._txt_duplicates(quarter, manifest)
                            or self._resolution_holds(quarter, manifest)):
                        if quarter in manifest and "content_sha256" not in manifest[quarter]:
                            manifest[quarter].update(self._fingerprint_of_stored(quarter))
                        summary["skipped"].append(quarter)
                        return
                df, info, dups = self._fetch_checked(quarter, manifest)
            except ListParked as e:
                if path.exists():
                    path.unlink()                     # a wrong list must not stay readable
                log.error("security lists %s parked: %s", quarter, e.detail)
                summary["parked"][quarter] = {"reason": e.reason, "detail": e.detail, "evidence": e.evidence}
                manifest[quarter] = {"status": "parked", "reason": e.reason, "detail": e.detail, **e.evidence}
                for other in e.evidence.get("duplicate_of", {}):
                    if self._needs_redo(other, manifest) and other not in redone:
                        summary["redone"].append(other)
                        process(other, True)
                return
            except Exception as e:  # noqa: BLE001 - one bad quarter must not stop the backfill
                log.error("security lists %s: %s", quarter, e)
                summary["failed"][quarter] = f"{type(e).__name__}: {e}"
                manifest[quarter] = {"status": "failed", "error": summary["failed"][quarter]}
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            df.to_parquet(path, index=False)
            manifest[quarter] = {
                "status": "done", "rows": int(len(df)), "format": df["source_format"].iloc[0] if len(df) else "",
                "available_at": str(df["available_at"].iloc[0].date()) if len(df) else "",
                "available_at_basis": df["available_at_basis"].iloc[0] if len(df) else "",
                "added": int((df["status"] == "ADDED").sum()), "deleted": int((df["status"] == "DELETED").sum()),
                **info}
            summary["stored"].append(quarter)
            summary["parked"].pop(quarter, None)          # parked earlier in this run, settled since
            if "txt_resolution" in info:
                summary["resolved"][quarter] = info["txt_resolution"]
            log.info("security lists %s: %d rows, available %s", quarter, len(df), manifest[quarter]["available_at"])
            # the other side of a duplicate: a quarter stored from the shared TXT, or parked for it, is
            # decided again now that this quarter is settled
            for other in dups:
                if self._needs_redo(other, manifest) and other not in redone:
                    summary["redone"].append(other)
                    process(other, True)

        for quarter in self.list_provider.supported_periods():
            if lo <= parse_quarter(quarter) <= hi:
                process(quarter, False)
        # a quarter parked for a TXT it shares with a quarter of this run is decided again: the partner
        # may be settled now (reopening the stage re-runs the partner's unit, not the parked one)
        for other, m in sorted(manifest.items()):
            if (other not in redone and m.get("status") == "parked" and m.get("reason") == TXT_DUPLICATE
                    and set(m.get("duplicate_of") or {}) & done):
                summary["redone"].append(other)
                process(other, True)
        for key in ("stored", "redone"):
            summary[key] = list(dict.fromkeys(summary[key]))
        summary["skipped"] = [q for q in dict.fromkeys(summary["skipped"]) if q not in summary["stored"]]
        self._write_manifest(manifest)
        return summary

    # -- duplicate detection --------------------------------------------------
    def _needs_redo(self, quarter: str, manifest: Dict[str, Any]) -> bool:
        if self._stored_format(quarter) == "txt":
            return True
        m = manifest.get(quarter) or {}
        return m.get("status") == "parked" and m.get("reason") == TXT_DUPLICATE

    def _cusips(self, quarter: str) -> Optional[frozenset]:
        path = self._list_path(quarter)
        return frozenset(pd.read_parquet(path, columns=["cusip"])["cusip"]) if path.exists() else None

    def _resolution_holds(self, quarter: str, manifest: Dict[str, Any]) -> bool:
        """A TXT stored by the resolution rule stays while every quarter that resolved it is still the
        list read from its own PDF that was compared."""
        res = (manifest.get(quarter) or {}).get("txt_resolution") or {}
        by = res.get("resolved_by") or {}
        return bool(by) and all(self._stored_format(b) == "pdf"
                                and (manifest.get(b) or {}).get("content_sha256") == v.get("pdf_content_sha256")
                                for b, v in by.items())

    def _resolve_shared(self, quarter: str, df_txt: pd.DataFrame, dups: Dict[str, str],
                        manifest: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
        """Who owns a TXT two quarters share, when this quarter has no usable PDF of its own.

        The TXT is attributed to this quarter only when (1) SEC served it at a URL whose file name
        names this quarter, (2) every other quarter sharing it is settled from its OWN PDF and that
        PDF lists a different set of CUSIPs than the TXT (so the TXT is not that quarter's list), and
        (3) the TXT's CUSIPs differ from both neighbouring quarters' stored lists (it is not another
        copy). CUSIP sets are compared, not the formatted content: a PDF and a TXT of the same list
        format names differently. Returns (manifest evidence, "") or (None, why not)."""
        from data.providers.identifiers.sec_13f_list import _FILE_RE, quarter_key

        prov = self.list_provider
        ref = prov.ref(quarter)
        m = _FILE_RE.search((ref.txt_url or "").split("?", 1)[0])
        if not m or quarter_key(int(m.group(1)), int(m.group(2))) != quarter:
            return None, f"the TXT URL {ref.txt_url} does not name {quarter}"
        txt = frozenset(df_txt["cusip"])
        by: Dict[str, Any] = {}
        for b in sorted(dups):
            if self._stored_format(b) != "pdf":
                return None, f"{b} is not settled from its own PDF"
            theirs = self._cusips(b)
            if theirs == txt:
                return None, f"the shared TXT lists the same CUSIPs as {b}'s own PDF: it is {b}'s list"
            mb = manifest.get(b) or {}
            pdf_sha = (mb.get("txt_rejected") or {}).get("pdf_sha256")
            if not pdf_sha and prov.ref(b).pdf_url:
                pdf_sha = raw_sha256(prov._raw(prov.ref(b), "pdf"))
            by[b] = {"pdf_url": prov.ref(b).pdf_url, "pdf_sha256": pdf_sha,
                     "pdf_content_sha256": mb.get("content_sha256"), "pdf_cusips": len(theirs or ()),
                     "txt_cusips_only_in_txt": len(txt - (theirs or frozenset()))}
        y, q = parse_quarter(quarter)
        prev = quarter_key(y - 1, 4) if q == 1 else quarter_key(y, q - 1)
        nxt = quarter_key(y + 1, 1) if q == 4 else quarter_key(y, q + 1)
        for n in (prev, nxt):
            if n not in dups and self._cusips(n) == txt:
                return None, f"the TXT lists the same CUSIPs as the stored {n} list: another copy"
        return {"reason": TXT_RESOLVED, "txt_url": ref.txt_url, "shared_with": dups, "resolved_by": by,
                "neighbours_checked": [prev, nxt]}, ""

    def _stored_format(self, quarter: str) -> Optional[str]:
        path = self._list_path(quarter)
        if not path.exists():
            return None
        f = pd.read_parquet(path, columns=["source_format"])
        return str(f["source_format"].iloc[0]) if len(f) else None

    def _fingerprint_of_stored(self, quarter: str) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        path = self._list_path(quarter)
        if path.exists():
            out["content_sha256"] = content_sha256(pd.read_parquet(path))
        raw = self._cached_txt(quarter)
        if raw is not None:
            out["txt_sha256"] = raw_sha256(raw)
        return out

    def _cached_txt(self, quarter: str) -> Optional[bytes]:
        cache = self.list_provider.downloader.cache_path(f"13flist{quarter}.txt")
        return cache.read_bytes() if cache is not None and cache.exists() else None

    def _others(self, quarter: str, manifest: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
        """Fingerprints of every other quarter known on this machine: stored lists (content), cached
        raw TXT files (bytes) and the manifest (both, as recorded when the quarter was stored)."""
        quarters = {p.stem for p in (self.root / "sec_13f_list").glob("*.parquet")} | set(manifest)
        raw_dir = self.list_provider.downloader.raw_dir
        if raw_dir is not None and raw_dir.exists():
            quarters |= {p.name[len("13flist"):-len(".txt")] for p in raw_dir.glob("13flist*.txt")}
        out: Dict[str, Dict[str, str]] = {}
        for q in sorted(quarters - {quarter}):
            try:
                parse_quarter(q)
            except ValueError:
                continue
            fp = {k: v for k, v in (manifest.get(q) or {}).items() if k in ("txt_sha256", "content_sha256")}
            if "txt_sha256" not in fp:
                raw = self._cached_txt(q)
                if raw is not None:
                    fp["txt_sha256"] = raw_sha256(raw)
            if "content_sha256" not in fp and self._list_path(q).exists():
                fp["content_sha256"] = content_sha256(pd.read_parquet(self._list_path(q)))
            fp["stored_format"] = self._stored_format(q) or ""
            out[q] = fp
        return out

    def _txt_duplicates(self, quarter: str, manifest: Dict[str, Any]) -> Optional[Dict[str, str]]:
        """Other quarters whose TXT bytes or content equal this quarter's TXT, from local files only.
        None when this quarter's TXT is not on this machine (nothing to compare)."""
        raw = self._cached_txt(quarter)
        if raw is None:
            return None
        tsha = raw_sha256(raw)
        stored = self._list_path(quarter)
        csha = content_sha256(pd.read_parquet(stored)) if stored.exists() and self._stored_format(quarter) == "txt" else None
        return {q: ("txt_bytes" if fp.get("txt_sha256") == tsha else "content")
                for q, fp in self._others(quarter, manifest).items()
                if fp.get("txt_sha256") == tsha or (csha and fp.get("content_sha256") == csha
                                                    and fp.get("stored_format") == "txt")}

    def _fetch_checked(self, quarter: str, manifest: Dict[str, Any]):
        """(frame, manifest fingerprints, duplicate quarters) for one quarter, or ``ListParked``."""
        prov = self.list_provider
        raw = prov.txt_raw(quarter)
        if raw is None:                                   # PDF era: nothing to compare the TXT with
            df = prov.fetch_list(quarter)
            return df, {"content_sha256": content_sha256(df)}, {}
        tsha = raw_sha256(raw)
        df_txt = prov.fetch_list(quarter)
        csha = content_sha256(df_txt)
        others = self._others(quarter, manifest)
        dups = {q: ("txt_bytes" if fp.get("txt_sha256") == tsha else "content") for q, fp in others.items()
                if fp.get("txt_sha256") == tsha or (fp.get("content_sha256") == csha and fp.get("stored_format") != "pdf")}
        if not dups:
            return df_txt, {"txt_sha256": tsha, "content_sha256": csha}, {}
        ref = prov.ref(quarter)
        evidence: Dict[str, Any] = {
            "reason": TXT_DUPLICATE, "txt_url": ref.txt_url, "txt_sha256": tsha, "txt_content_sha256": csha,
            "duplicate_of": dups,
            "duplicate_urls": {q: (prov.refs()[q].txt_url if q in prov.refs() else None) for q in dups},
            "duplicate_txt_sha256": {q: others[q].get("txt_sha256") for q in dups}, "pdf_url": ref.pdf_url}
        try:
            df_pdf = prov.fetch_list(quarter, source_format="pdf")
        except Exception as e:  # noqa: BLE001 - missing, scanned, of another quarter, unrecognised layout
            resolution, why = self._resolve_shared(quarter, df_txt, dups, manifest)
            if resolution is not None:
                resolution["pdf_error"] = f"{type(e).__name__}: {e}"[:500]
                return df_txt, {"txt_sha256": tsha, "content_sha256": csha, "txt_resolution": resolution}, dups
            raise ListParked(TXT_DUPLICATE, f"the TXT of {quarter} is the file of {', '.join(sorted(dups))} and "
                             f"its PDF cannot replace it: {type(e).__name__}: {e}; not attributed to "
                             f"{quarter}: {why}"[:1000],
                             dict(evidence, pdf_error=f"{type(e).__name__}: {e}"[:500], unresolved=why)) from None
        psha = content_sha256(df_pdf)
        evidence.update(pdf_rows=int(len(df_pdf)), pdf_content_sha256=psha,
                        pdf_sha256=raw_sha256(prov._raw(ref, "pdf")))
        # compared with quarters not caught in the same duplicate (their stored content is suspect)
        same = sorted(q for q, fp in others.items() if q not in dups and fp.get("content_sha256") == psha)
        if same:
            raise ListParked(TXT_DUPLICATE, f"the TXT of {quarter} duplicates {', '.join(sorted(dups))} and its "
                             f"PDF duplicates {', '.join(same)}", dict(evidence, pdf_duplicate_of=same))
        sizes = [int(m.get("rows")) for q, m in manifest.items()
                 if q != quarter and q not in dups and m.get("status") == "done" and m.get("rows")]
        if sizes:
            median = sorted(sizes)[len(sizes) // 2]
            if len(df_pdf) < PDF_ROWS_MIN_SHARE * median:
                raise ListParked(TXT_DUPLICATE, f"the TXT of {quarter} duplicates {', '.join(sorted(dups))} and its "
                                 f"PDF gave {len(df_pdf)} rows, under {PDF_ROWS_MIN_SHARE:.0%} of the median "
                                 f"stored list ({median}): layout not read completely",
                                 dict(evidence, pdf_rows_median_other=median))
        info = {"content_sha256": psha, "txt_rejected": evidence}
        return df_pdf, info, dups

    def load_13f_lists(self) -> pd.DataFrame:
        files = sorted((self.root / "sec_13f_list").glob("*.parquet"))
        if not files:
            return pd.DataFrame(columns=LIST_COLUMNS)
        return pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)

    # -- mappings ---------------------------------------------------------------
    def load_mappings(self) -> pd.DataFrame:
        """Stored OpenFIGI answers with cross-row ``mapping_flags``."""
        if not self._mappings_path.exists():
            return validate_mappings(pd.DataFrame(columns=figi.MAPPING_COLUMNS))
        obs = self.load_13f_lists()
        return validate_mappings(pd.read_parquet(self._mappings_path), obs[["cusip", "issuer_name"]])

    def map_identifiers(self, as_of: Optional[Any] = None, classes: Optional[Iterable[str]] = None,
                        limit: Optional[int] = None, refresh: bool = False,
                        cusips: Optional[Iterable[str]] = None) -> Dict[str, Any]:
        """Map the mappable CUSIPs of every list public at ``as_of`` (default: all
        stored lists).  CUSIPs already answered are skipped unless ``refresh``;
        ``limit`` caps how many are sent in this run.  ``cusips`` restricts the run to
        those CUSIPs (a backfill unit); one that is not a mappable listed CUSIP is ignored."""
        obs = self.load_13f_lists()
        hist = ever_listed_as_of(obs, as_of) if as_of is not None else cusip_history(obs)
        classes = list(classes if classes is not None else self.config.identifier_map_classes)
        want = hist[hist["is_mappable"] & hist["security_class"].isin(classes)]["cusip"].tolist()
        if cusips is not None:
            only = set(cusips)
            want = [c for c in want if c in only]
        old = pd.read_parquet(self._mappings_path) if self._mappings_path.exists() else pd.DataFrame(
            columns=figi.MAPPING_COLUMNS)
        if not refresh:
            answered = set(old[old["mapping_status"] != figi.STATUS_ERROR]["cusip"])
            want = [c for c in want if c not in answered]
        if limit is not None:
            want = want[:limit]
        new = self.mapping_provider.map_cusips(want)
        merged = new if old.empty else pd.concat([old[~old["cusip"].isin(new["cusip"])], new], ignore_index=True)
        self._mappings_path.parent.mkdir(parents=True, exist_ok=True)
        merged.to_parquet(self._mappings_path, index=False)
        return {"requested": len(want), "status": new["mapping_status"].value_counts().to_dict(),
                "requests_sent": self.mapping_provider.requests_sent,
                "cache_hits": self.mapping_provider.cache_hits, "stored": int(len(merged))}

    # -- as-of reads over the store -----------------------------------------------
    def listed_as_of(self, as_of: Any, classes: Optional[Iterable[str]] = MAPPABLE_CLASSES,
                     include_deleted: bool = False, with_identity: bool = True,
                     include_non_pit: bool = False) -> pd.DataFrame:
        return listed_as_of(self.load_13f_lists(), as_of, classes, include_deleted,
                            self.load_mappings() if with_identity else None, include_non_pit)

    def ever_listed_as_of(self, as_of: Any) -> pd.DataFrame:
        return ever_listed_as_of(self.load_13f_lists(), as_of)

    def coverage(self, as_of: Optional[Any] = None) -> Dict[str, Any]:
        return coverage(self.load_13f_lists(), self.load_mappings(), as_of or pd.Timestamp.now().normalize())


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--config", help="FreeDataConfig YAML (default: built-in defaults)")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("lists", help="download and store official 13(f) lists")
    a.add_argument("--start")
    a.add_argument("--end")
    a.add_argument("--force", action="store_true")
    a = sub.add_parser("map", help="map stored CUSIPs through OpenFIGI")
    a.add_argument("--as-of")
    a.add_argument("--limit", type=int)
    a.add_argument("--refresh", action="store_true")
    a = sub.add_parser("listed", help="print the securities listed as of a date")
    a.add_argument("--as-of", required=True)
    a = sub.add_parser("report", help="coverage counts")
    a.add_argument("--as-of")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    ing = SecurityListIngestion(FreeDataConfig.from_yaml(args.config) if args.config else FreeDataConfig())
    if args.cmd == "lists":
        out: Any = ing.ingest_13f_lists(args.start, args.end, args.force)
    elif args.cmd == "map":
        out = ing.map_identifiers(args.as_of, limit=args.limit, refresh=args.refresh)
    elif args.cmd == "listed":
        df = ing.listed_as_of(args.as_of)
        print(df.to_string(max_rows=40))
        out = {"rows": len(df)}
    else:
        out = ing.coverage(args.as_of)
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
