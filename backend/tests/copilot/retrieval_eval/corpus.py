"""Offline corpus for the retrieval eval: recorded real SEC filings.

``fixtures/manifest.json`` lists the filings recorded once from EDGAR by
``scripts/record_retrieval_fixtures.py`` (raw primary documents, gzipped).
``FixtureEdgar`` serves them through the filings_rag provider protocol, so the
corpus is parsed, sectioned and chunked by exactly the production code
(``FilingsService.load``).  No network.
"""
from __future__ import annotations

import gzip
import json
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional

from app.services.copilot.filings_rag.edgar import FilingRef

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
CASES = HERE / "cases.jsonl"


def manifest() -> List[Dict]:
    return json.loads((FIXTURES / "manifest.json").read_text())["filings"]


def ref_of(f: Dict) -> FilingRef:
    return FilingRef(ticker=f["ticker"], cik=f["cik"], company=f["company"], form=f["form"],
                     filing_date=f["filing_date"], report_date=f["report_date"], accession=f["accession"],
                     primary_doc=f["primary_doc"])


class FixtureEdgar:
    """filings_rag EdgarProvider over the recorded fixtures (documents only)."""

    def __init__(self):
        self.by_acc = {f["accession"]: f for f in manifest()}

    def cik(self, ticker: str) -> Optional[str]:
        return next((f["cik"] for f in self.by_acc.values() if f["ticker"] == ticker.upper()), None)

    def submissions(self, cik: str):
        rows = [f for f in self.by_acc.values() if f["cik"] == str(cik).zfill(10)]
        rows.sort(key=lambda f: f["filing_date"], reverse=True)
        return {"name": rows[0]["company"] if rows else "", "filings": {"recent": {
            "accessionNumber": [f["accession"] for f in rows], "form": [f["form"] for f in rows],
            "filingDate": [f["filing_date"] for f in rows], "reportDate": [f["report_date"] for f in rows],
            "primaryDocument": [f["primary_doc"] for f in rows], "items": ["" for _ in rows]}}}

    def company_facts(self, cik: str):
        return None

    def filing_index(self, cik: str, accession: str):
        return []

    def document(self, cik: str, accession: str, name: str) -> bytes:
        f = self.by_acc[accession]
        return gzip.decompress((FIXTURES / f["file"]).read_bytes())


@lru_cache(maxsize=1)
def service():
    from app.services.copilot.filings_rag.store import FilingsService
    svc = FilingsService(FixtureEdgar())
    import app.services.copilot.filings_rag.store as store
    store.MEM_DOCS = max(store.MEM_DOCS, 64)
    return svc


def load_all():
    """LoadedDoc per recorded filing (parsed by the production pipeline)."""
    svc = service()
    return [svc.load(ref_of(f)) for f in manifest()]


def load(accession: str):
    f = FixtureEdgar().by_acc[accession]
    return service().load(ref_of(f))


def cases() -> List[Dict]:
    return [json.loads(ln) for ln in CASES.read_text().splitlines() if ln.strip()]


def gold_spans(ld, case: Dict) -> List[List[int]]:
    """Gold char spans of a case, recomputed from its verbatim ``anchor``.

    kind "text":  the anchor is a sub-heading line (risk factor title, MD&A
                  topic ...); gold = that line up to the next sub-heading of
                  the same section (the sub-heading block).
    kind "table": the anchor is the start of a table row; gold = every table
                  of the section holding such a row."""
    from app.services.copilot.filings_rag.index import _is_heading
    d = ld.doc
    sec = next(s for s in ld.sections if s.key == case["section"])
    lines = range(sec.start_line, sec.end_line)
    if case["kind"] == "table":
        out = []
        for t0, t1 in d.tables:
            if t0 >= sec.start_line and t1 <= sec.end_line and any(
                    d.line(i).startswith(case["anchor"]) for i in range(t0, t1)):
                out.append([d.line_starts[t0], d.line_end(t1 - 1)])
        return out
    i = next((i for i in lines if d.line(i) == case["anchor"]), None)
    if i is None:
        return []
    j = next((k for k in range(i + 1, sec.end_line) if _is_heading(d, k)), sec.end_line)
    return [[d.line_starts[i], d.line_end(j - 1)]]


def relabel() -> int:
    """Recompute every case's gold spans from its anchor (after a parser change)."""
    rows = cases()
    changed = 0
    for c in rows:
        g = gold_spans(load(c["accession"]), c)
        if not g:
            raise SystemExit(f"{c['id']}: anchor {c['anchor']!r} no longer found")
        changed += g != c["gold"]
        c["gold"] = g
    CASES.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in rows))
    return changed


if __name__ == "__main__":       # cd backend && PYTHONPATH=. python tests/copilot/retrieval_eval/corpus.py
    print(f"{relabel()} case(s) relabeled")
