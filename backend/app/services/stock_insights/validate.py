"""Point-by-point validation of the model's output (fail closed per point).

A point survives only if it is well-formed, cites ids that were in the input,
every figure in it matches a cited metric (or, for risks, the cited excerpt),
and it contains no advice, price prediction, guarantee or prompt leakage.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from app.services.copilot.models import Fact
from app.services.copilot.postcheck import LEAK_MARKERS, advice_flags, ground_numbers
from app.services.copilot.registry import FactRegistry
from app.services.stock_insights.inputs import InsightInputs
from app.services.stock_insights.schema import (AI_SECTIONS, MAX_POINT_CHARS, MAX_POINTS, MAX_SUMMARY_CHARS,
                                                point)

_WS = re.compile(r"\s+")
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)
_MARKUP = re.compile(r"[#*_`<>\[\]]")
_WORD = re.compile(r"[a-z][a-z'-]{3,}")
_STOP = set("""this that with from were have been their there which about into than they them these those
over under also more most such other only very will would could should company companies business our
including include includes may might result results significant significantly adversely affect affected
affects operations financial condition future each period year years quarter""".split())
_URLISH = re.compile(r"://|\bwww\.|@", re.I)
_LABEL = re.compile(r"\b(?:Q([1-4])\s?)?FY\s?'?(\d{4})\b", re.I)
_ISO = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
# a figure for another period is fine when the text says it is a comparison
_RELATIVE = re.compile(r"\b(?:year\s+(?:earlier|ago)|a\s+year\s+before|prior[- ](?:year|quarter|period)|previous\s+"
                       r"(?:year|quarter|period)|last\s+(?:year|quarter)|versus|vs\.?|compared\s+(?:with|to)|from)\b", re.I)
_UP = re.compile(r"\b(?:up|rose|rise|rises|rising|grew|grow|grows|growth|increas\w*|higher|climb\w*|widen\w*|"
                 r"expand\w*|gain\w*|improv\w*|jump\w*|surg\w*)\b", re.I)
_DOWN = re.compile(r"\b(?:down|fell|fall|falls|falling|declin\w*|lower|decreas\w*|drop\w*|shr[au]nk|shrink\w*|"
                   r"contract\w*|narrow\w*|slipp?\w*|reduc\w*)\b", re.I)
_LOSS = re.compile(r"\b(?:loss|losses|deficit|negative|unprofitable|net\s+loss)\b", re.I)
_PROFIT = re.compile(r"\b(?:profit|profits|profitable|earned|positive)\b", re.I)
_INCOMEISH = ("net_income", "operating_income", "free_cash_flow", "operating_cash_flow", "eps_diluted")
_WATCH_OK = re.compile(r"^(?:whether|how|if|the\s+(?:direction|level|pace|size|trend|change|change\s+in)\s+of)\b", re.I)
LEAK_EXTRA = ("<insights_data>", "</insights_data>", "OUTPUT FORMAT", "You write the filing-based")


def parse_json(raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    s = _FENCE.sub("", raw.strip())
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(s[start:end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _metric_registry(inp: InsightInputs, ids: List[str]) -> FactRegistry:
    """Only the numbers of the cited metrics (no labels / dates, whose digits
    would otherwise let an invented figure pass)."""
    reg = FactRegistry()
    by = inp.by_id()
    vals = []
    for i in ids:
        m = by.get(i)
        if m is not None:
            vals.append(m.value)
            if m.unit == "usd_per_share" or m.unit == "usd":
                vals.append(abs(m.value))
    reg.extra_numbers = vals
    return reg


def _excerpt_registry(text: str) -> FactRegistry:
    reg = FactRegistry()
    reg.add(Fact(id="x:excerpt", kind="excerpt", source=text))   # source string is walked for numbers
    return reg


def _content_overlap(text: str, excerpt: str) -> float:
    words = [w for w in _WORD.findall(text.lower()) if w not in _STOP]
    if not words:
        return 0.0
    ex = excerpt.lower()
    return sum(1 for w in words if w in ex or w.rstrip("s") in ex) / len(words)


def _labels(*texts: Optional[str]) -> set:
    out = set()
    for t in texts:
        for m in _LABEL.finditer(t or ""):
            out.add(f"Q{m.group(1)} FY{m.group(2)}" if m.group(1) else f"FY{m.group(2)}")
        out.update(_ISO.findall(t or ""))
    return out


def _semantic_error(text: str, metrics: List[Any], inp: InsightInputs) -> Optional[str]:
    """Direction, loss/profit and period checks against the cited metrics."""
    signed = [m.value for m in metrics if m.unit in ("pct_change", "pp") and m.value != 0]
    up, down = bool(_UP.search(text)), bool(_DOWN.search(text))
    if signed and all(v > 0 for v in signed) and down and not up:
        return "direction contradicts a cited increase"
    if signed and all(v < 0 for v in signed) and up and not down:
        return "direction contradicts a cited decrease"
    inc = [m.value for m in metrics if m.id.split(":")[0] in _INCOMEISH and m.unit in ("usd", "usd_per_share")]
    if inc and all(v > 0 for v in inc) and _LOSS.search(text):
        return "loss stated for a positive value"
    if inc and all(v < 0 for v in inc) and _PROFIT.search(text) and not _LOSS.search(text):
        return "profit stated for a negative value"
    text_labels = _labels(text)
    if not text_labels:
        return None
    if not metrics:
        return "period named without metric ids"
    per_metric = {m.id: _labels(m.period, m.basis, m.period_end) for m in metrics}
    allowed = set().union(*per_metric.values())
    stray = sorted(text_labels - allowed)
    if stray:
        return f"period {stray[0]} is not a period of the cited metrics"
    if _RELATIVE.search(text):
        return None
    figs = set(ground_numbers(text, _metric_registry(inp, []), strict=True)[2])
    for f in figs:
        hit = [m for m in metrics if f not in ground_numbers(text, _metric_registry(inp, [m.id]), strict=True)[2]]
        if hit and not any(per_metric[m.id] & text_labels for m in hit):
            return f"figure {f} belongs to a different period than the one named"
    return None


def check_point(sid: str, item: Any, inp: InsightInputs) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(item, dict) or not isinstance(item.get("text"), str):
        return None, "malformed"
    text = _WS.sub(" ", item["text"]).strip()
    if not text:
        return None, "empty"
    limit = MAX_SUMMARY_CHARS if sid == "summary" else MAX_POINT_CHARS
    if len(text) > limit:
        return None, f"too long ({len(text)})"
    if _MARKUP.search(text):
        return None, "markup or citation brackets"
    if any(mk.lower() in text.lower() for mk in (*LEAK_MARKERS, *LEAK_EXTRA)):
        return None, "prompt leakage"
    if _URLISH.search(text):
        return None, "link or address in text"
    flags = advice_flags(text, risk=(sid == "risks"))
    if flags:
        return None, f"advice language ({flags[0]})"
    if sid == "risks":
        eid = item.get("excerpt_id")
        ex = next((e for e in inp.excerpts if e.id == eid), None)
        if ex is None:
            return None, "risk without a valid excerpt id"
        _, _, bad = ground_numbers(text, _excerpt_registry(ex.text), strict=True)
        if bad:
            return None, f"figure not in excerpt ({bad[0]})"
        if _content_overlap(text, ex.text + " " + (ex.heading or "")) < 0.5:
            return None, "risk not drawn from the excerpt"
        return point(text, [], [ex.source_id], origin="ai"), None
    raw_ids = item.get("metric_ids") or []
    if not isinstance(raw_ids, list):
        return None, "metric_ids not a list"
    ids = list(dict.fromkeys(str(i).strip() for i in raw_ids if isinstance(i, str) and i.strip()))
    if sid == "watch" and not _WATCH_OK.match(text):
        return None, "watch item is not phrased as something to observe"
    by = inp.by_id()
    unknown = [i for i in ids if i not in by]
    if unknown:
        return None, f"unknown metric id {unknown[0]}"
    _, checked, bad = ground_numbers(text, _metric_registry(inp, ids), strict=True)
    if checked and not ids:
        return None, "figures without metric ids"
    if bad:
        return None, f"ungrounded figure {bad[0]}"
    sem = _semantic_error(text, [by[i] for i in ids], inp)
    if sem:
        return None, sem
    return point(text, ids, [by[i].source_id for i in ids], origin="ai"), None


def validate_output(raw: Any, inp: InsightInputs) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Any]]:
    """Returns (section id -> surviving points, report). An unparseable output
    returns ({}, {"error": ...})."""
    data = parse_json(raw)
    report: Dict[str, Any] = {"dropped": []}
    if data is None:
        return {}, {"error": "output is not a JSON object"}
    secs = data.get("sections") if isinstance(data.get("sections"), dict) else data
    out: Dict[str, List[Dict[str, Any]]] = {}
    for sid in AI_SECTIONS:
        items = secs.get(sid)
        if not isinstance(items, list):
            continue
        kept: List[Dict[str, Any]] = []
        for item in items[:MAX_POINTS]:
            p, err = check_point(sid, item, inp)
            if p is not None:
                kept.append(p)
            else:
                report["dropped"].append({"section": sid, "reason": err})
        if sid == "summary":
            kept = kept[:1]
        if kept:
            out[sid] = kept
    report["kept"] = {k: len(v) for k, v in out.items()}
    return out, report
