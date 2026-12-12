"""Diagnose the stored SEC 13(f) lists on a backfill worker. Offline: sends no request.

Reads only what the backfill already keeps on the worker's disk (the parsed lists under
``processed/security_lists/sec_13f_list`` and the raw files under ``raw/sec/13f_lists``,
both moved by ``RESEARCH_BACKFILL_DATA_DIR``) and prints:

1. per quarter: rows stored, source format, rows by class (option rows are CALL/PUT
   pseudo-CUSIPs), mappable rows, CUSIPs listed twice in one quarter, and for a TXT list
   the raw line count, lines that are not 80 characters and lines the parser rejected
2. for each CUSIP given with ``--cusip``: its row in every quarter (name, description,
   status, class, check digit), its 13(f) history flags, and whether the registry adapter
   would ingest its record or skip it (and why)

    cd backend && RESEARCH_BACKFILL_DATA_DIR=/data/backfill \\
        venv/bin/python scripts/diagnose_13f_lists.py --cusip 30303M102 --cusip 478160104

The output holds rows of the lists: print it on the worker, do not commit it (the lists
carry a CUSIP Global Services redistribution notice).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv=None) -> int:
    import pandas as pd

    from data.backfill.__main__ import free_data_config
    from data.backfill.config import load_config
    from data.ingestion.security_lists import SecurityListIngestion
    from data.providers.identifiers import records as rec
    from data.providers.identifiers.cusip import MAPPABLE_CLASSES, normalize_cusip
    from data.providers.identifiers.sec_13f_list import parse_txt
    from data.providers.identifiers.validation import cusip_history
    from data.security_master.adapters import mappings_from_discovery_records

    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--cusip", action="append", default=[], help="a CUSIP to trace (repeatable)")
    p.add_argument("--hashes", action="store_true",
                   help="SHA-256 of every cached raw TXT/PDF, and quarters whose TXT bytes are identical")
    p.add_argument("--parse-pdf", action="append", default=[], metavar="QUARTER",
                   help="parse that quarter's CACHED PDF with the PDF parser (the duplicate-TXT fallback) and "
                        "print what it reads: run header, rows, rows by class (repeatable)")
    args = p.parse_args(argv)
    if args.hashes or args.parse_pdf:
        return _raw_checks(args)

    free = free_data_config(load_config())
    lists = SecurityListIngestion(free)
    obs = lists.load_13f_lists()
    if obs.empty:
        print(f"no stored list under {lists.root}; nothing to diagnose (no request is sent)")
        return 1
    raw_dir = Path(free.raw_sec_13f_lists)
    print(f"lists: {lists.root}\nraw:   {raw_dir}\n")
    print(f"{'quarter':<8}{'fmt':>5}{'rows':>8}{'option':>8}{'equity':>8}{'adr':>6}{'fund':>6}{'debt':>6}"
          f"{'other':>7}{'mappable':>9}{'dup':>5}{'rawlines':>9}{'not80':>7}{'rejected':>9}")
    for q, f in obs.groupby("quarter", sort=False):
        by = f["security_class"].value_counts()
        raw_lines = not80 = rejected = ""
        txt = raw_dir / f"13flist{q}.txt"
        if txt.exists():
            data = txt.read_bytes()
            lines = [ln for ln in data.decode("latin-1").splitlines() if ln.strip()]
            raw_lines = len(lines)
            not80 = sum(1 for ln in lines if len(ln.rstrip("\r\n")) != 80)
            rejected = parse_txt(data)[1]["n_rejected_lines"]
        print(f"{q:<8}{f['source_format'].iloc[0]:>5}{len(f):>8}"
              f"{int(by.get('option_call', 0) + by.get('option_put', 0)):>8}{int(by.get('equity', 0)):>8}"
              f"{int(by.get('adr', 0)):>6}{int(by.get('fund', 0)):>6}{int(by.get('debt', 0)):>6}"
              f"{int(by.get('other', 0)):>7}{int(f['is_mappable'].sum()):>9}{int(f['cusip'].duplicated().sum()):>5}"
              f"{raw_lines!s:>9}{not80!s:>7}{rejected!s:>9}")

    wanted = [normalize_cusip(c) for c in args.cusip]
    if not wanted:
        return 0
    hist = cusip_history(obs)
    for c in wanted:
        print(f"\n== {c}")
        rows = obs[obs["cusip"] == c].sort_values("quarter_end")
        if rows.empty:
            near = sorted(set(obs.loc[obs["cusip"].str[:6] == c[:6], "cusip"]))
            print(f"   on no stored list. CUSIPs of the same issuer number: {near[:10]}")
            continue
        with pd.option_context("display.width", 200, "display.max_columns", 20):
            print(rows[["quarter", "issuer_name", "description", "status", "has_listed_option", "security_class",
                        "cusip_check", "is_mappable"]].to_string(index=False))
        h = hist[hist["cusip"] == c]
        print(f"   history flags: {h['history_flags'].iloc[0]!r}  quarters: {int(h['n_quarters'].iloc[0])}")
        out, skipped = mappings_from_discovery_records(rec.mapping_records_from_13f_list(h),
                                                       security_classes=MAPPABLE_CLASSES)
        print(f"   registry adapter: {len(out)} row(s)" + (f"; skipped: {[w for _, w in skipped]}" if skipped else ""))
    return 0


def _raw_checks(args) -> int:
    from data.backfill.__main__ import free_data_config
    from data.backfill.config import load_config
    from data.providers.identifiers.cusip import classify_security
    from data.providers.identifiers.sec_13f_list import parse_pdf, raw_sha256

    raw_dir = Path(free_data_config(load_config()).raw_sec_13f_lists)
    if args.hashes:
        by_sha = {}
        for f in sorted(raw_dir.glob("13flist*.*")):
            if f.suffix not in (".txt", ".pdf"):
                continue
            sha = raw_sha256(f.read_bytes())
            by_sha.setdefault((f.suffix, sha), []).append(f.name)
            print(f"{f.name:<24}{f.stat().st_size:>12}  {sha}")
        dups = {k: v for k, v in by_sha.items() if len(v) > 1}
        print("\nidentical files:" + ("" if dups else " none"))
        for (ext, sha), names in dups.items():
            print(f"  {ext} {sha[:16]}: {', '.join(names)}")
    for q in args.parse_pdf:
        f = raw_dir / f"13flist{q}.pdf"
        if not f.exists():
            print(f"\n{q}: no cached PDF at {f}")
            continue
        try:
            rows, meta = parse_pdf(f.read_bytes())
        except Exception as e:  # noqa: BLE001 - a report, not a pipeline step
            print(f"\n{q}: PDF not parsed: {type(e).__name__}: {e}")
            continue
        classes = {}
        for r in rows:
            k = classify_security(r["description"], r["cusip"], r["issuer_name"])
            classes[k] = classes.get(k, 0) + 1
        print(f"\n{q}: pages {meta.get('n_pages')}, run header year/qtr {meta.get('year')}/{meta.get('qtr')}, "
              f"run date {meta.get('run_date')}, rows {len(rows)}, by class {dict(sorted(classes.items()))}")
        print(f"   first rows: {[(r['cusip'], r['issuer_name'], r['description'], r['status']) for r in rows[:3]]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
