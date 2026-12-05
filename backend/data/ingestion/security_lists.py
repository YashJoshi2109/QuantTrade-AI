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
from typing import Any, Dict, Iterable, List, Optional

import pandas as pd

from data.config import FreeDataConfig
from data.providers.identifiers import openfigi as figi
from data.providers.identifiers.cusip import MAPPABLE_CLASSES
from data.providers.identifiers.sec_13f_list import LIST_COLUMNS, SEC13FListProvider, parse_quarter
from data.providers.identifiers.validation import cusip_history, validate_mappings

log = logging.getLogger(__name__)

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
        is skipped unless ``force``; a quarter that fails is recorded and the run goes on."""
        lo = parse_quarter(start) if start else (0, 0)
        hi = parse_quarter(end) if end else (9999, 4)
        manifest = self._manifest()
        summary: Dict[str, Any] = {"stored": [], "skipped": [], "failed": {}}
        for quarter in self.list_provider.supported_periods():
            if not lo <= parse_quarter(quarter) <= hi:
                continue
            path = self._list_path(quarter)
            if path.exists() and not force:
                summary["skipped"].append(quarter)
                continue
            try:
                df = self.list_provider.fetch_list(quarter)
            except Exception as e:  # noqa: BLE001 - one bad quarter must not stop the backfill
                log.error("security lists %s: %s", quarter, e)
                summary["failed"][quarter] = f"{type(e).__name__}: {e}"
                manifest[quarter] = {"status": "failed", "error": summary["failed"][quarter]}
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            df.to_parquet(path, index=False)
            manifest[quarter] = {
                "status": "done", "rows": int(len(df)), "format": df["source_format"].iloc[0] if len(df) else "",
                "available_at": str(df["available_at"].iloc[0].date()) if len(df) else "",
                "available_at_basis": df["available_at_basis"].iloc[0] if len(df) else "",
                "added": int((df["status"] == "ADDED").sum()), "deleted": int((df["status"] == "DELETED").sum())}
            summary["stored"].append(quarter)
            log.info("security lists %s: %d rows, available %s", quarter, len(df), manifest[quarter]["available_at"])
        self._write_manifest(manifest)
        return summary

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
