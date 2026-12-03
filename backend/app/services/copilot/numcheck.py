"""Independent number check for the model-comparison harness.

It does NOT use the production matcher in postcheck.py (any-fact matching, x100 candidates, dropped signs,
derived permutations: see docs/postcheck-weaknesses.md).  Rules:

  * every figure in the final answer is bound to the facts the answer CITES in the same sentence (else the same
    line); facts come from the request's fact registry
  * the fact must be numerically equal to the figure within display rounding only (half a unit of the last
    digit written; no relative tolerance)
  * sign is respected: "12.3%" does not match a fact of -12.3.  A direction word just before the figure ("down",
    "fell", "declined", "loss", "deficit", "outflow" ...) or accounting parentheses around a currency figure
    ("($1.2B)") make it negative, for percentages, currency and plain figures alike, so "net loss of $1.2B" matches
    -1.2e9.  A level reached ("fell to $5", "down 5% to $114B") keeps its sign.
  * unit class is respected: "%" figures match percent fields (name contains pct / percent / margin / yield /
    growth / rate / return / weight / prob) or a percent written in a fact's text; currency and plain figures
    match the other numeric fields.  A field is scaled by 100 only if it is a DECLARED ratio (RATIO_FIELDS).
  * currency scales (T, B, M, K, trillion, billion, million, thousand) multiply the figure, nothing else does
  * no derived values: a figure produced by a calculation must come from a calculation tool's fact
  * numbers that appear in the user's question are allowed (an echo is not a claim)

Three findings, reported separately: "uncited" (the line carries no citation, so there is nothing to bind to),
"not_in_cited_fact" (matches no cited fact) and "different_entity" (it matches a fact of another ticker that was
not cited).  Exemptions, listed in the report: small whole numbers (12 or less)
without unit, currency or decimals; years 1990-2100; dates, identifiers, period labels and citations
(masked with the production masker, which only hides non-claims).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

EXEMPTIONS = (
    "whole numbers of 12 or less with no unit, currency symbol or decimals (counts, horizons)",
    "years from 1990 to 2100",
    "dates, timestamps, accession numbers, CIK / CUSIP / ISIN, period labels (Q3, FY2026) and [citations]",
    "numbers that also appear in the user's question (an echo is not a claim)",
)
RATIO_FIELDS = frozenset({"operating_margin", "profit_margin", "gross_margin", "dividend_yield", "roe", "roa",
                          "return_on_equity", "return_on_assets", "payout_ratio", "prob_up", "hit_rate_80",
                          "hit_rate_95", "directional_accuracy"})
_PERCENT_FIELD = re.compile(r"(pct|percent|margin|yield|growth|rate|return|weight|prob)", re.I)
_MULT = {"trillion": 1e12, "t": 1e12, "billion": 1e9, "bn": 1e9, "b": 1e9, "million": 1e6, "mn": 1e6, "m": 1e6,
         "thousand": 1e3, "k": 1e3}
_NUM = re.compile(
    r"(?<![\w.])(?P<sign>[-−+])?(?P<cur>\$)?(?P<int>\d{1,3}(?:,\d{3})+|\d+)(?P<dec>\.\d+)?"
    r"(?:\s?(?P<unit>%|percent\b|pp\b|trillion\b|billion\b|million\b|thousand\b|bn\b|mn\b|[TBMK]\b))?(?!\w)")
_DOWN = re.compile(r"\b(down|fell|fall|falls|falling|drop|dropped|declin\w*|decreas\w*|lower|loss|losses|lost|negative|"
                   r"below|slid|sank|shrank|contract\w*|deficit|outflows?|outflow|net loss|burn|shortfall)\b"
                   r"(?P<gap>(?:\W+[A-Za-z]+){0,3}\W*)$", re.I)
_FILLER = {"of", "by", "about", "roughly", "approximately", "approx", "around", "nearly", "almost", "a", "an", "the",
           "net", "total", "some", "over", "under", "more", "less", "than", "was", "were", "is", "are", "with"}
_CITE = re.compile(r"\[((?:[a-z]+:[^\[\]\s,;]+)(?:\s*[,;]\s*[a-z]+:[^\[\]\s,;]+)*)\]")
_UNVERIFIED = re.compile(r"\s*\(unverified\)")


@dataclass
class Figure:
    text: str
    value: float                 # signed, scaled
    decimals: int
    scale: float
    percent: bool
    currency: bool
    plain: bool
    start: int
    end: int


@dataclass
class Finding:
    figure: str
    kind: str                    # not_in_cited_fact | different_entity
    cited: List[str] = field(default_factory=list)
    sentence: str = ""


@dataclass
class NumCheckResult:
    checked: int = 0
    findings: List[Finding] = field(default_factory=list)
    exempt: Dict[str, int] = field(default_factory=dict)

    @property
    def figures(self) -> List[str]:
        """Figures that are NOT grounded in a cited fact (uncited ones are a separate bucket)."""
        return [f.figure for f in self.findings if f.kind != "uncited"]

    @property
    def uncited(self) -> List[str]:
        return [f.figure for f in self.findings if f.kind == "uncited"]


_LOSS_LEVEL = re.compile(r"\b(?:loss|losses|deficit|outflows?|burn|shortfall)\b(?:\W+[A-Za-z]+){0,6}?\W+to(?:\W+(?:about|roughly|approximately|around|nearly|almost|just|only|some))*\W*$", re.I)


def _implied_negative(masked: str, m: "re.Match", percent: bool, currency: bool, scaled: bool) -> bool:
    """Prose and accounting conventions that write a negative figure without a minus sign:
    "net loss of $1.2B", "down 2.16%", "a deficit of 3M", "($1.2B)" (currency in parentheses on its own).
    A level reached ("fell to $5", "down 5% to $114B") is not a change: a figure after "to" / "at" / "from" or
    after another figure keeps its sign."""
    before = masked[max(0, m.start() - 48):m.start()]
    after = masked[m.end():m.end() + 2]
    if currency and before.rstrip().endswith("(") and after.lstrip().startswith(")"):
        return True
    clause = re.split(r"[.;:!?\n]", before)[-1]
    if _LOSS_LEVEL.search(clause):          # "loss narrowed to $0.3B", "the deficit widened to 2B": a negative LEVEL
        return True
    d = _DOWN.search(before)
    if not d:
        return False
    gap_words = {w.lower() for w in re.findall(r"[A-Za-z]+", d.group("gap") or "")}
    # only filler words may sit between the direction word and the figure ("loss of about $1.2B"); a level word
    # ("to", "at", "from") or any other word means the figure is not the size of the move
    return gap_words <= _FILLER and not re.search(r"\d", d.group("gap") or "")


def _figures(text: str, masked: str) -> List[Figure]:
    out: List[Figure] = []
    for m in _NUM.finditer(masked):
        raw = m.group("int").replace(",", "")
        dec = m.group("dec") or ""
        unit = (m.group("unit") or "").lower()
        percent = unit in ("%", "percent", "pp")
        scale = 1.0 if percent else _MULT.get(unit, 1.0)
        v = float(raw + dec) * scale
        neg = m.group("sign") in ("-", "−")
        if not neg and not m.group("sign"):
            neg = _implied_negative(masked, m, percent, bool(m.group("cur")), bool(unit))
        out.append(Figure(text=text[m.start():m.end()].strip(), value=-v if neg else v, decimals=len(dec) - 1 if dec else 0,
                          scale=scale, percent=percent, currency=bool(m.group("cur")),
                          plain=not (percent or m.group("cur") or unit), start=m.start(), end=m.end()))
    return out


def _fact_values(fact: Any) -> List[Tuple[str, float, bool]]:
    """(field name, signed value, is_percent_class) for every number a fact carries, including numbers
    written inside its text fields."""
    out: List[Tuple[str, float, bool]] = []
    unit_pct = False

    def walk(name: str, x: Any) -> None:
        if isinstance(x, bool) or x is None:
            return
        if isinstance(x, (int, float)):
            pct = (bool(_PERCENT_FIELD.search(name)) and name not in RATIO_FIELDS) or (name == "value" and unit_pct)
            out.append((name, float(x), pct))
            if name in RATIO_FIELDS:                   # a declared ratio is also written as a percentage
                out.append((name + "*100", float(x) * 100, True))
        elif isinstance(x, dict):
            for k, v in x.items():
                walk(str(k), v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(name, v)
        elif isinstance(x, str):
            for f in _figures(x, x):
                out.append((name + ":text", f.value, f.percent))

    try:
        d = fact.model_dump()
    except Exception:  # noqa: BLE001
        d = dict(fact) if isinstance(fact, dict) else {}
    unit_pct = str(d.get("unit") or "").strip().lower() in ("%", "percent", "pp")    # e.g. a macro series in percent
    for k, v in d.items():
        if k in ("id", "source", "as_of"):
            continue
        walk(k, v)
    return out


def _equal(f: Figure, x: float) -> bool:
    tol = 0.5 * 10 ** (-f.decimals) * f.scale + 1e-9
    return abs(f.value - x) <= tol


def _matches_fact(f: Figure, vals: Iterable[Tuple[str, float, bool]]) -> bool:
    for _name, x, pct in vals:
        if f.percent and not pct:
            continue
        if (f.currency or (not f.plain and not f.percent)) and pct:
            continue
        if _equal(f, x):
            return True
    return False


def _tickers(facts: Iterable[Any]) -> Set[str]:
    return {t for t in (getattr(x, "ticker", None) for x in facts) if t}


def check_answer(text: str, registry: Any, question: str = "") -> NumCheckResult:
    """Bind every figure of ``text`` to the facts it cites and report what does not match."""
    from app.services.copilot.postcheck import mask_identifiers
    res = NumCheckResult()
    clean = text
    masked = mask_identifiers(clean)
    q_figs = [(f.value, f) for f in _figures(question, question)]
    paragraphs = [(m.start(), m.end()) for m in re.finditer(r"[^\n]+", clean)]
    facts_by_id: Dict[str, Any] = getattr(registry, "facts", {}) or {}
    cache: Dict[str, List[Tuple[str, float, bool]]] = {}

    def vals(fid: str) -> List[Tuple[str, float, bool]]:
        if fid not in cache:
            cache[fid] = _fact_values(facts_by_id[fid]) if fid in facts_by_id else []
        return cache[fid]

    for f in _figures(clean, masked):
        if f.plain and f.decimals == 0 and abs(f.value) <= 12 and f.text.lstrip("-−+").isdigit():
            res.exempt["small_whole_number"] = res.exempt.get("small_whole_number", 0) + 1
            continue
        if f.plain and f.decimals == 0 and 1990 <= abs(f.value) <= 2100:
            res.exempt["year"] = res.exempt.get("year", 0) + 1
            continue
        if any(abs(qf.value - f.value) <= 1e-9 + 0.5 * 10 ** (-f.decimals) * f.scale for _v, qf in q_figs):
            res.exempt["in_question"] = res.exempt.get("in_question", 0) + 1
            continue
        if _UNVERIFIED.match(text[f.end:f.end + 16]):        # production already marked this one
            res.exempt["marked_unverified_by_postcheck"] = res.exempt.get("marked_unverified_by_postcheck", 0) + 1
            continue
        res.checked += 1
        # sentence (up to . ! ? or line end) and paragraph around the figure
        ls = max(clean.rfind("\n", 0, f.start) + 1, 0)
        le = clean.find("\n", f.end)
        le = len(clean) if le < 0 else le
        line = clean[ls:le]
        rel = f.start - ls
        left = max(line.rfind(". ", 0, rel), line.rfind("! ", 0, rel), line.rfind("? ", 0, rel))
        right = [i for i in (line.find(". ", rel), line.find("! ", rel), line.find("? ", rel)) if i >= 0]
        sentence = line[left + 2 if left >= 0 else 0:(min(right) + 1) if right else len(line)]
        cited = [i.strip() for m in _CITE.finditer(sentence) for i in re.split(r"[,;]", m.group(1)) if i.strip()]
        if not cited:
            cited = [i.strip() for m in _CITE.finditer(line) for i in re.split(r"[,;]", m.group(1)) if i.strip()]
        cited_ids = [i for i in dict.fromkeys(cited) if i in facts_by_id]
        if not cited_ids:                                  # no citation in the sentence or its line: its own bucket
            res.findings.append(Finding(figure=f.text, kind="uncited", cited=[], sentence=sentence.strip()[:160]))
            continue
        if any(_matches_fact(f, vals(i)) for i in cited_ids):
            continue
        cited_tickers = _tickers(facts_by_id[i] for i in cited_ids)
        other = [fid for fid, fx in facts_by_id.items() if fid not in cited_ids and _matches_fact(f, vals(fid))]
        other_tickers = _tickers(facts_by_id[i] for i in other)
        kind = "different_entity" if other_tickers and not (other_tickers & cited_tickers) and cited_tickers else "not_in_cited_fact"
        res.findings.append(Finding(figure=f.text, kind=kind, cited=cited_ids, sentence=sentence.strip()[:160]))
    return res
