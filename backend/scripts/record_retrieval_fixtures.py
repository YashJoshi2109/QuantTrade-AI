#!/usr/bin/env python
"""Record real SEC filings for the offline retrieval eval (run ONCE, needs network).

Downloads, per ticker, the latest 10-K (and the latest 10-Q for --tenq tickers)
through the filings_rag EDGAR client (declared User-Agent EDGAR_USER_AGENT,
<10 req/s throttle) and writes them, gzipped and unmodified, to
tests/copilot/retrieval_eval/fixtures/ plus a manifest.json with the filing
metadata.  The eval and its tests then run fully offline from these files.

  python scripts/record_retrieval_fixtures.py
  python scripts/record_retrieval_fixtures.py --tickers AAPL MSFT --tenq AAPL
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DEFAULT = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "JPM", "WMT", "JNJ", "TSLA"]
DEFAULT_TENQ = ["AAPL", "MSFT", "NVDA"]
OUT = Path(__file__).resolve().parent.parent / "tests" / "copilot" / "retrieval_eval" / "fixtures"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", nargs="*", default=DEFAULT)
    ap.add_argument("--tenq", nargs="*", default=DEFAULT_TENQ)
    a = ap.parse_args(argv)
    os.environ.setdefault("COPILOT_EDGAR_S3", "0")
    from app.services.copilot.filings_rag.edgar import EdgarClient, filing_refs, merged_submissions

    client = EdgarClient(cache_dir=Path(tempfile.mkdtemp(prefix="edgar-rec-")))
    OUT.mkdir(parents=True, exist_ok=True)
    man_path = OUT / "manifest.json"
    manifest = json.loads(man_path.read_text()) if man_path.exists() else {"filings": []}
    have = {f["accession"] for f in manifest["filings"]}
    for t in a.tickers:
        cik = str(client.cik(t)).zfill(10)
        sub = merged_submissions(client, cik, ["10-K", "10-Q"], 1)
        refs = filing_refs(t, cik, sub, ["10-K", "10-Q"])
        want = ["10-K"] + (["10-Q"] if t in a.tenq else [])
        for form in want:
            ref = next((r for r in refs if r.form == form), None)
            if ref is None or ref.accession in have:
                continue
            raw = client.document(ref.cik, ref.accession, ref.primary_doc)
            name = f"{t}_{form}_{ref.accession}.htm.gz"
            (OUT / name).write_bytes(gzip.compress(raw, compresslevel=9, mtime=0))
            manifest["filings"].append({"file": name, "ticker": t, "cik": ref.cik, "company": ref.company,
                                        "form": ref.form, "filing_date": ref.filing_date,
                                        "report_date": ref.report_date, "accession": ref.accession,
                                        "primary_doc": ref.primary_doc})
            print(f"{t} {form} {ref.accession} {len(raw) // 1024} KiB")
    manifest["filings"].sort(key=lambda f: (f["ticker"], f["form"]))
    manifest["note"] = ("recorded once via filings_rag.edgar.EdgarClient (declared EDGAR_USER_AGENT, "
                        "throttled); raw primary documents, gzipped, unmodified")
    man_path.write_text(json.dumps(manifest, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
