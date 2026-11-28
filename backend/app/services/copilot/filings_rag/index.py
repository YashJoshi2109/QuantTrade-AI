"""Section-bounded chunks and an in-memory Okapi BM25 index over them.

Chunks never cross a section boundary and are contiguous spans of
``ParsedDoc.text``: ``excerpt == doc.text[start:end]`` by construction.  Each
chunk carries its section, nearest sub-heading (emphasized line, e.g. the risk
factor title or "Note 12 - Leases"), printed/physical page and HTML anchor.

Scoring is textbook Okapi BM25 (Robertson & Zaragoza 2009):

    idf(t)    = ln(1 + (N - df(t) + 0.5) / (df(t) + 0.5))
    score(D)  = sum_t idf(t) * tf(t,D) * (k1 + 1) / (tf(t,D) + k1 * (1 - b + b * |D| / avgdl))

with k1 = 1.2, b = 0.75 and the copilot's shared tokenizer (``bm25.tokenize``).
When the Qdrant filing index is configured, its hybrid hits for the same
accessions are mapped back onto these chunks and fused with reciprocal-rank
fusion (k = 60); the excerpt is still the local verbatim span.
"""
from __future__ import annotations

import bisect
import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from app.services.copilot import bm25
from app.services.copilot.filings_rag.parse import ParsedDoc, Section, sentence_spans

K1 = 1.2
B = 0.75
CHUNK_WORDS = 220
SUBHEADING_MAX_WORDS = 40


TABLE_ROWS = 20                 # markdown rows per table chunk (header repeated in each)
# sections whose tables are financial data (10-K Items 5/7/7A/8/15, 10-Q Part I Items 1-3, Part II Item 2)
TABLE_SECTIONS = {"10-K": {("II", "5"), ("II", "7"), ("II", "7A"), ("II", "8"), ("IV", "15")},
                  "10-Q": {("I", "1"), ("I", "2"), ("I", "3"), ("II", "2")}}
_DIGIT = re.compile(r"\d")
_ALPHA = re.compile(r"[A-Za-z]")
# column headers: "2026", "FY2025", "June 30, 2026", "September 26,2026", "Jan 25, 2026"
_PERIOD = re.compile(r"(?:[A-Za-z]{3,9}\.?\s*\d{1,2},\s*)?(?:FY\s*|Fiscal\s*)?(?:19|20)\d{2}", re.I)


def _is_value(cell: str) -> bool:
    """A table value (has a digit and is not a period / year column header)."""
    return bool(_DIGIT.search(cell)) and not _PERIOD.fullmatch(cell.strip())


@dataclass
class Chunk:
    start: int
    end: int
    section: Section
    subheading: Optional[str] = None
    page: Optional[int] = None
    page_label: Optional[str] = None
    anchor: Optional[str] = None
    kind: str = "text"                   # text | table
    block: int = 0                       # sub-heading block id (text chunks between two sub-headings)
    table_md: Optional[str] = None       # table chunks: markdown rows (header repeated)


def _is_heading(doc: ParsedDoc, i: int) -> bool:
    """An emphasized short line that is not a table row (bold column headers are not sub-headings)."""
    return doc.line_emph[i] and not doc.in_table(i) and len(doc.line(i).split()) <= SUBHEADING_MAX_WORDS


def _subheading(doc: ParsedDoc, section: Section, line: int) -> Optional[str]:
    """Closest emphasized short line at or above ``line`` inside the section."""
    for i in range(line, section.start_line, -1):
        if _is_heading(doc, i):
            return doc.line(i)
    return None


def chunk_section(doc: ParsedDoc, section: Section, max_words: int = CHUNK_WORDS) -> List[Chunk]:
    """Pack whole lines into chunks of <= max_words; an over-long line is cut at
    sentence boundaries.  A sub-heading line starts a new chunk."""
    spans: List[Tuple[int, int, int]] = []          # (start, end, first line)
    cur_s = cur_e = None
    cur_line = 0
    words = 0
    block_starts: List[int] = [section.start_line]

    def flush():
        nonlocal cur_s, cur_e, words
        if cur_s is not None and cur_e > cur_s:
            spans.append((cur_s, cur_e, cur_line))
        cur_s = cur_e = None
        words = 0

    for i in range(section.start_line, section.end_line):
        if doc.is_furniture(i):
            flush()                                  # page number / running header: never inside a chunk
            continue
        a, b = doc.line_starts[i], doc.line_end(i)
        w = len(doc.text[a:b].split())
        if _is_heading(doc, i):
            if cur_s is not None and words > 30:
                flush()
            block_starts.append(i)
        if w > max_words:
            flush()
            sa = sb = None
            sw = 0
            for x, y in sentence_spans(doc.text, a, b):
                n = len(doc.text[x:y].split())
                if sa is not None and sw + n > max_words:
                    spans.append((sa, sb, i))
                    sa, sw = None, 0
                if sa is None:
                    sa = x
                sb, sw = y, sw + n
            if sa is not None:
                spans.append((sa, sb, i))
            continue
        if cur_s is not None and words + w > max_words:
            flush()
        if cur_s is None:
            cur_s, cur_line = a, i
        cur_e = b
        words += w
    flush()

    out = []
    for s, e, ln in spans:
        page, label = doc.page_at(s)
        block = bisect.bisect_right(block_starts, ln) - 1
        out.append(Chunk(s, e, section, _subheading(doc, section, ln), page, label,
                         doc.anchor_near(s) or section.anchor, block=section.start_line * 10_000 + block))
    return out


def _md_row(cells: Sequence[str], n: int) -> str:
    cells = [c.replace("|", "/") for c in cells] + [""] * (n - len(cells))
    return "| " + " | ".join(cells[:n]) + " |"


def table_chunks(doc: ParsedDoc, section: Section, form: str) -> List[Chunk]:
    """Financial tables of a 10-K / 10-Q section as row-wise markdown chunks.

    ``start``/``end`` cover the table's rows in ``doc.text`` (the verbatim,
    space-joined rendering, used for citations); ``table_md`` holds the same
    rows as markdown with the column header repeated in every chunk (used for
    embedding, BM25 and the model's context)."""
    from app.services.copilot.filings_rag.parse import form_family
    if (section.part, section.item) not in TABLE_SECTIONS.get(form_family(form), set()):
        return []
    out: List[Chunk] = []
    for t0, t1 in doc.tables:
        if t0 < section.start_line or t1 > section.end_line:
            continue
        rows = [i for i in range(t0, t1) if not doc.is_furniture(i)]
        data = [i for i in rows if len(doc.line_cells.get(i) or []) >= 2
                and _ALPHA.search(doc.line_cells[i][0]) and any(_is_value(c) for c in doc.line_cells[i][1:])]
        if len(data) < 2:
            continue
        ncols = max(len(doc.line_cells[i]) for i in data)
        first = data[0]
        header = [i for i in rows if i < first and doc.line_cells.get(i)]
        head_md = []
        for i in header[-2:]:
            cells = doc.line_cells[i]
            head_md.append(_md_row(([""] * (ncols - len(cells))) + cells if len(cells) < ncols else cells, ncols))
        if not head_md:
            head_md.append(_md_row([""] * ncols, ncols))
        head_md.insert(1, "|" + "---|" * ncols)
        body = [i for i in rows if i >= first]
        cap = None
        for j in range(t0 - 1, max(section.start_line, t0 - 3) - 1, -1):
            if not doc.is_furniture(j) and not doc.in_table(j):
                ln = doc.line(j)
                if len(ln) <= 300 and (ln.endswith(":") or "table" in ln.lower() or _is_heading(doc, j)):
                    cap = ln
                break
        for k in range(0, len(body), TABLE_ROWS):
            part = body[k:k + TABLE_ROWS]
            md_rows = [_md_row(doc.line_cells[i], ncols) if doc.line_cells.get(i)
                       else _md_row(["**" + doc.line(i)[:200] + "**"], ncols) for i in part]
            md = "\n".join(([cap] if cap else []) + head_md + md_rows)
            a, b = doc.line_starts[part[0]], doc.line_end(part[-1])
            page, label = doc.page_at(a)
            out.append(Chunk(a, b, section, _subheading(doc, section, part[0]), page, label,
                             doc.anchor_near(a) or section.anchor, kind="table", block=-1, table_md=md))
    return out


def document_chunks(doc: ParsedDoc, sections: Sequence[Section], form: str,
                    tables: bool = True) -> List[Chunk]:
    """All chunks of a filing document: section-bounded text chunks in document
    order, then the markdown table chunks of its financial sections."""
    out = [c for s in sections for c in chunk_section(doc, s)]
    if tables:
        out += [c for s in sections for c in table_chunks(doc, s, form)]
    return out


def context_header(company: Optional[str], form: Optional[str], fiscal_year: Optional[int],
                   section: Optional[str], subheading: Optional[str]) -> str:
    """Retrieval-only context prepended to a chunk before embedding and BM25
    (never shown to users): "{company} {form} FY{fy} · {section} · {subheading}"."""
    head = " ".join(x for x in (company or "", form or "", f"FY{fiscal_year}" if fiscal_year else "") if x)
    return " · ".join(x for x in (head, section or "", subheading or "") if x)


def chunk_body(doc: ParsedDoc, c: Chunk) -> str:
    """What a chunk says: its verbatim text, or the markdown rows of a table chunk."""
    return c.table_md if c.table_md else doc.text[c.start:c.end]


def neighbours(chunks: Sequence[Chunk], i: int) -> Tuple[Optional[int], Optional[int]]:
    """Indices of the previous / next text chunk inside the same sub-heading block
    (expansion never crosses a sub-heading or section boundary)."""
    c = chunks[i]
    if c.kind != "text":
        return None, None
    prev = i - 1 if i > 0 and chunks[i - 1].kind == "text" and chunks[i - 1].block == c.block else None
    nxt = i + 1 if i + 1 < len(chunks) and chunks[i + 1].kind == "text" and chunks[i + 1].block == c.block else None
    return prev, nxt


def expand_span(chunks: Sequence[Chunk], i: int, max_words: int, doc: ParsedDoc) -> Tuple[int, int]:
    """(first, last) chunk indices around hit ``i``, grown one neighbour at a time
    (next first: the text after a hit usually completes it) inside the hit's
    sub-heading block, while the stitched text stays under ``max_words``."""
    lo = hi = i
    words = len(doc.text[chunks[i].start:chunks[i].end].split())
    grew = True
    while grew:
        grew = False
        for side in ("next", "prev"):
            p, n = neighbours(chunks, hi if side == "next" else lo)
            j = n if side == "next" else p
            if j is None:
                continue
            w = len(doc.text[chunks[j].start:chunks[j].end].split())
            if words + w > max_words:
                continue
            words += w
            if side == "next":
                hi = j
            else:
                lo = j
            grew = True
    return lo, hi


class BM25Index:
    def __init__(self, docs: Sequence[Sequence[str]], k1: float = K1, b: float = B):
        self.k1, self.b = k1, b
        self.tf = [Counter(d) for d in docs]
        self.len = [len(d) for d in docs]
        self.N = len(docs)
        self.avgdl = (sum(self.len) / self.N) if self.N else 0.0
        df: Counter = Counter()
        for c in self.tf:
            df.update(c.keys())
        self.df = df

    def idf(self, term: str) -> float:
        n = self.df.get(term, 0)
        return math.log(1 + (self.N - n + 0.5) / (n + 0.5))

    def score(self, query: Sequence[str], i: int) -> float:
        tf, dl = self.tf[i], self.len[i]
        if not dl or not self.avgdl:
            return 0.0
        s = 0.0
        for t in set(query):
            f = tf.get(t, 0)
            if f:
                s += self.idf(t) * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * dl / self.avgdl))
        return s

    def search(self, query: Sequence[str], top: int = 10, allowed: Optional[set] = None) -> List[Tuple[int, float]]:
        res = [(i, self.score(query, i)) for i in range(self.N) if allowed is None or i in allowed]
        res = [r for r in res if r[1] > 0]
        res.sort(key=lambda r: (-r[1], r[0]))
        return res[:top]


def chunk_tokens(doc: ParsedDoc, c: Chunk, header: Optional[str] = None) -> List[str]:
    # the contextual header (default: section title + sub-heading) counts for ranking only
    ctx = header if header is not None else " ".join(x for x in (c.section.title, c.subheading) if x)
    return bm25.tokenize(ctx + " " + chunk_body(doc, c))


def rrf(rankings: Sequence[Sequence[int]], k: int = 60) -> List[Tuple[int, float]]:
    score: Dict[int, float] = {}
    for lst in rankings:
        for rank, i in enumerate(lst):
            score[i] = score.get(i, 0.0) + 1.0 / (k + rank + 1)
    return sorted(score.items(), key=lambda x: (-x[1], x[0]))


_NORM = re.compile(r"\s+")


def locate(doc_text: str, snippet: str, min_chars: int = 60) -> int:
    """Offset of a (whitespace-insensitive) snippet in the document, or -1."""
    probe = _NORM.sub(" ", snippet or "").strip()[:min_chars]
    if len(probe) < 20:
        return -1
    return doc_text.find(probe)
