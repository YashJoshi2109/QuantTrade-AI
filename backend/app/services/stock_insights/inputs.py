"""Structured inputs for one symbol's insights: metrics with period + source.

Everything here is deterministic and computed server-side, so neither the model
nor the fallback ever does arithmetic. Growth is only like-for-like (a quarter
vs the same fiscal quarter a year earlier, or vs the previous quarter; a fiscal
year vs the prior fiscal year). Rates on a zero or negative base, margins on
non-positive revenue and leverage on non-positive equity are "not meaningful"
and simply left out.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence

from app.services.copilot.models import StatementPeriod
from app.services.copilot.sources import _parse_json_val, statement_periods
from app.services.stock_insights.schema import PROMPT_VERSION, SCHEMA_VERSION


# ── formatting (display strings are what the model copies and the UI shows) ──

def money(v: float) -> str:
    a = abs(v)
    if a >= 1e12:
        s = f"${a / 1e12:.2f}T"
    elif a >= 1e9:
        s = f"${a / 1e9:.2f}B"
    elif a >= 1e6:
        s = f"${a / 1e6:.1f}M"
    elif a >= 1e3:
        s = f"${a / 1e3:.1f}K"
    else:
        s = f"${a:,.0f}"
    return f"-{s}" if v < 0 else s


def fmt(value: float, unit: str) -> str:
    if unit == "usd":
        return money(value)
    if unit == "usd_per_share":
        return f"-${abs(value):.2f}" if value < 0 else f"${value:.2f}"
    if unit == "pct":
        return f"{value:.1f}%"
    if unit == "pct_change":
        return f"{value:+.1f}%"
    if unit == "pp":
        return f"{value:+.1f} pp"
    if unit == "ratio":
        return f"{value:.2f}x"
    return f"{value:g}"


def _finite(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def growth_pct(cur: Optional[float], prev: Optional[float]) -> Optional[float]:
    """Percent change; None when the base is missing, zero or negative."""
    if cur is None or prev is None or prev <= 0:
        return None
    return round((cur / prev - 1) * 100, 2)


def margin_pct(num: Optional[float], revenue: Optional[float]) -> Optional[float]:
    if num is None or revenue is None or revenue <= 0:
        return None
    return round(num / revenue * 100, 2)


# ── data classes ──────────────────────────────────────────────────────────────

@dataclass
class Metric:
    id: str
    group: str          # growth | margins | cash_flow | balance_sheet
    label: str
    value: float
    unit: str           # usd | usd_per_share | pct | pct_change | pp | ratio
    display: str
    period: str         # "Q3 FY2026" / "FY2026" / "as of 2026-06-28"
    period_end: Optional[str]
    source_id: str
    basis: Optional[str] = None     # "Q3 FY2026 vs Q3 FY2025"

    def public(self) -> Dict[str, Any]:
        d = asdict(self)
        return d


@dataclass
class Excerpt:
    id: str
    text: str
    heading: Optional[str]
    form: str
    filed: Optional[str]
    url: Optional[str]
    source_id: str


@dataclass
class InsightInputs:
    symbol: str
    company_name: str
    filer_type: str
    sic_description: Optional[str]
    cik: Optional[str]
    metrics: List[Metric]
    sources: Dict[str, Dict[str, Any]]
    as_of: Optional[str]
    fingerprint: str
    labels: Dict[str, Optional[str]] = field(default_factory=dict)   # q, q_yoy, q_prev, fy, fy_prev
    excerpts: List[Excerpt] = field(default_factory=list)
    risk_status: str = "not_loaded"   # not_loaded | ok | none | failed

    def metric(self, mid: str) -> Optional[Metric]:
        return next((m for m in self.metrics if m.id == mid), None)

    def by_id(self) -> Dict[str, Metric]:
        return {m.id: m for m in self.metrics}

    def has_data(self) -> bool:
        return bool(self.metrics)


# ── sources ───────────────────────────────────────────────────────────────────

def edgar_url(cik: Optional[str], form: Optional[str]) -> Optional[str]:
    if not cik:
        return None
    try:
        c = int(str(cik))
    except ValueError:
        return None
    f = (form or "").replace("/A", "")
    return (f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={c:010d}"
            f"&type={f}&dateb=&owner=include&count=40")


def _filing_source(sp: StatementPeriod, cik: Optional[str]) -> Dict[str, Any]:
    form = sp.form or ("10-K" if sp.fiscal_quarter is None else "10-Q")
    sid = f"sec:{form}:{sp.filed or sp.period_end or sp.period}"
    label = f"{form} filed {sp.filed}" if sp.filed else f"{form} for period ended {sp.period_end}"
    return {"id": sid, "kind": "filing", "label": label, "form": form, "filed": sp.filed,
            "period_end": sp.period_end, "url": edgar_url(cik, form), "provider": "SEC EDGAR (XBRL)"}


# ── build ─────────────────────────────────────────────────────────────────────

def _row_value(rows: Sequence[Dict[str, Any]], period: str, field_name: str) -> Optional[float]:
    for r in rows:
        if r.get("period") == period:
            return _parse_json_val(r.get(field_name))
    return None


def fingerprint(symbol: str, rows: Iterable[Dict[str, Any]], company_name: str) -> str:
    sig = sorted((str(r.get("period")), str(r.get("form")), str(r.get("filed_date")),
                  str(r.get("period_end_date")), _pv(r)) for r in rows)
    raw = json.dumps({"s": SCHEMA_VERSION, "p": PROMPT_VERSION, "sym": symbol, "co": company_name, "rows": sig},
                     sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def _pv(r: Dict[str, Any]) -> str:
    for k in ("revenue", "net_income", "total_assets", "operating_cash_flow"):
        raw = r.get(k)
        if raw:
            try:
                return str(json.loads(raw).get("pv", 0))
            except Exception:  # noqa: BLE001
                return "0"
    return "0"


def build_inputs(symbol: str, rows: Sequence[Dict[str, Any]], company: Optional[Dict[str, Any]] = None,
                 filer_type: str = "domestic") -> InsightInputs:
    """rows: FinancialStatement rows as dicts (raw JSON value strings), any order."""
    company = company or {}
    name = (company.get("company_name") or symbol).strip() or symbol
    cik = company.get("cik")
    rows = [r for r in rows or [] if r.get("fiscal_year") is not None]
    periods = statement_periods(symbol, rows, n_quarters=8, n_annual=3)
    quarters = [p for p in periods if p.fiscal_quarter]
    annuals = [p for p in periods if not p.fiscal_quarter]

    def find(fy: Optional[int], fq: Optional[int]) -> Optional[StatementPeriod]:
        if fy is None:
            return None
        pool = quarters if fq else annuals
        return next((p for p in pool if p.fiscal_year == fy and (p.fiscal_quarter or None) == fq), None)

    q = quarters[0] if quarters else None
    q_yoy = find(q.fiscal_year - 1, q.fiscal_quarter) if q and q.fiscal_year else None
    q_prev = None
    if q and q.fiscal_year and q.fiscal_quarter:
        pq, py = (q.fiscal_quarter - 1, q.fiscal_year) if q.fiscal_quarter > 1 else (4, q.fiscal_year - 1)
        q_prev = find(py, pq)
    fy = annuals[0] if annuals else None
    fy_prev = find(fy.fiscal_year - 1, None) if fy and fy.fiscal_year else None

    sources: Dict[str, Dict[str, Any]] = {}
    metrics: List[Metric] = []

    def src(sp: StatementPeriod) -> str:
        s = _filing_source(sp, cik)
        sources.setdefault(s["id"], s)
        return s["id"]

    def add(group: str, key: str, label: str, value: Optional[float], unit: str, sp: StatementPeriod,
            basis: Optional[str] = None, period_text: Optional[str] = None) -> None:
        v = _finite(value)
        if v is None:
            return
        mid = f"{key}:{sp.period}"
        if any(m.id == mid for m in metrics):
            return
        lab = period_text or sp.period_label
        if sp.derived and not period_text:
            lab = f"{sp.period_label} (derived: FY minus Q1-Q3)"
        metrics.append(Metric(id=mid, group=group, label=label, value=round(v, 4), unit=unit,
                              display=fmt(v, unit), period=lab, period_end=sp.period_end,
                              source_id=src(sp), basis=basis))

    def vs(a: StatementPeriod, b: StatementPeriod) -> str:
        return f"{a.period_label} vs {b.period_label}"

    # growth: latest quarter and fiscal year, with like-for-like comparisons
    for sp, prior, qoq in ((q, q_yoy, q_prev), (fy, fy_prev, None)):
        if sp is None:
            continue
        add("growth", "revenue", "Revenue", sp.revenue, "usd", sp)
        add("growth", "operating_income", "Operating income", sp.operating_income, "usd", sp)
        add("growth", "net_income", "Net income", sp.net_income, "usd", sp)
        if not sp.derived:
            add("growth", "eps_diluted", "Diluted EPS", sp.eps_diluted, "usd_per_share", sp)
        if prior is not None:
            add("growth", "revenue", "Revenue", prior.revenue, "usd", prior)
            add("growth", "net_income", "Net income", prior.net_income, "usd", prior)
            add("growth", "revenue_yoy", "Revenue change, year over year",
                growth_pct(sp.revenue, prior.revenue), "pct_change", sp, basis=vs(sp, prior))
            add("growth", "net_income_yoy", "Net income change, year over year",
                growth_pct(sp.net_income, prior.net_income), "pct_change", sp, basis=vs(sp, prior))
            add("growth", "operating_income_yoy", "Operating income change, year over year",
                growth_pct(sp.operating_income, prior.operating_income), "pct_change", sp, basis=vs(sp, prior))
            if not sp.derived and not prior.derived:
                add("growth", "eps_yoy", "Diluted EPS change, year over year",
                    growth_pct(sp.eps_diluted, prior.eps_diluted), "pct_change", sp, basis=vs(sp, prior))
        if qoq is not None:
            add("growth", "revenue_qoq", "Revenue change vs prior quarter",
                growth_pct(sp.revenue, qoq.revenue), "pct_change", sp, basis=vs(sp, qoq))

    # margins
    for sp, prior in ((q, q_yoy), (fy, fy_prev)):
        if sp is None:
            continue
        cur = {k: margin_pct(getattr(sp, f), sp.revenue) for k, f in
               (("gross_margin", "gross_profit"), ("operating_margin", "operating_income"), ("net_margin", "net_income"))}
        old = {k: margin_pct(getattr(prior, f), prior.revenue) for k, f in
               (("gross_margin", "gross_profit"), ("operating_margin", "operating_income"),
                ("net_margin", "net_income"))} if prior else {}
        names = {"gross_margin": "Gross margin", "operating_margin": "Operating margin", "net_margin": "Net margin"}
        for k, label in names.items():
            add("margins", k, label, cur[k], "pct", sp)
            if prior is not None and old.get(k) is not None and cur[k] is not None:
                add("margins", k, label, old[k], "pct", prior)
                add("margins", f"{k}_change", f"{label} change, year over year",
                    round(cur[k] - old[k], 2), "pp", sp, basis=vs(sp, prior))

    # cash flow (fiscal year first: quarterly cash flow is often YTD-derived)
    for sp, prior in ((fy, fy_prev), (q, None)):
        if sp is None:
            continue
        add("cash_flow", "operating_cash_flow", "Operating cash flow", sp.operating_cash_flow, "usd", sp)
        capex = sp.capital_expenditures
        add("cash_flow", "capital_expenditures", "Capital expenditures",
            abs(capex) if capex is not None else None, "usd", sp)
        add("cash_flow", "free_cash_flow", "Free cash flow", sp.free_cash_flow, "usd", sp)
        add("cash_flow", "fcf_margin", "Free cash flow margin", margin_pct(sp.free_cash_flow, sp.revenue), "pct", sp)
        if prior is not None:
            add("cash_flow", "free_cash_flow", "Free cash flow", prior.free_cash_flow, "usd", prior)
            add("cash_flow", "free_cash_flow_yoy", "Free cash flow change, year over year",
                growth_pct(sp.free_cash_flow, prior.free_cash_flow), "pct_change", sp, basis=vs(sp, prior))

    # balance sheet at the latest period end
    bs = q or fy
    if bs is not None:
        at = f"as of {bs.period_end}" if bs.period_end else bs.period_label
        add("balance_sheet", "cash", "Cash and equivalents", bs.cash_and_equivalents, "usd", bs, period_text=at)
        add("balance_sheet", "long_term_debt", "Long-term debt", bs.long_term_debt, "usd", bs, period_text=at)
        add("balance_sheet", "total_liabilities", "Total liabilities", bs.total_liabilities, "usd", bs, period_text=at)
        add("balance_sheet", "equity", "Shareholders' equity", bs.stockholders_equity, "usd", bs, period_text=at)
        raw_period = bs.period if not bs.derived else f"{bs.fiscal_year}-FY"
        ca = _row_value(rows, raw_period, "current_assets")
        cl = _row_value(rows, raw_period, "current_liabilities")
        if ca is not None and cl and cl > 0:
            add("balance_sheet", "current_ratio", "Current ratio (current assets / current liabilities)",
                round(ca / cl, 2), "ratio", bs, period_text=at)
        eq = bs.stockholders_equity
        if bs.long_term_debt is not None and eq is not None and eq > 0:
            add("balance_sheet", "debt_to_equity", "Long-term debt to equity",
                round(bs.long_term_debt / eq, 2), "ratio", bs, period_text=at)
        prior_bs = q_yoy if q is not None else fy_prev
        if prior_bs is not None and prior_bs.long_term_debt is not None and bs.long_term_debt is not None:
            pat = f"as of {prior_bs.period_end}" if prior_bs.period_end else prior_bs.period_label
            add("balance_sheet", "long_term_debt", "Long-term debt", prior_bs.long_term_debt, "usd", prior_bs,
                period_text=pat)

    newest = max((p for p in periods if p.filed), key=lambda p: p.filed or "", default=None)
    labels = {"q": q.period_label if q else None, "q_yoy": q_yoy.period_label if q_yoy else None,
              "q_prev": q_prev.period_label if q_prev else None, "fy": fy.period_label if fy else None,
              "fy_prev": fy_prev.period_label if fy_prev else None,
              "q_period": q.period if q else None, "q_yoy_period": q_yoy.period if q_yoy else None,
              "q_prev_period": q_prev.period if q_prev else None, "fy_period": fy.period if fy else None,
              "fy_prev_period": fy_prev.period if fy_prev else None,
              "q_form": (q.form if q else None), "q_filed": (q.filed if q else None),
              "bs_period": bs.period if bs else None}
    return InsightInputs(
        symbol=symbol, company_name=name, filer_type=filer_type,
        sic_description=company.get("sic_description"), cik=cik, metrics=metrics, sources=sources,
        as_of=newest.filed if newest else None,
        fingerprint=fingerprint(symbol, rows, name), labels=labels)


# ── risk excerpts (untrusted filing text) ─────────────────────────────────────

MAX_EXCERPTS = 4
MAX_EXCERPT_WORDS = 160


def excerpts_from_chunks(chunks: Iterable[Any], cik: Optional[str] = None) -> List[Excerpt]:
    """FilingChunkFact-like objects -> Excerpt list. Chunks that look like
    injected instructions or were flagged suspicious are dropped."""
    from app.services.copilot.sources import looks_injected
    out: List[Excerpt] = []
    seen = set()
    for c in chunks or []:
        text = " ".join(str(getattr(c, "text", "") or "").split())
        if not text or getattr(c, "suspicious", False) or looks_injected(text, getattr(c, "subheading", None)):
            continue
        words = text.split()
        if len(words) > MAX_EXCERPT_WORDS:
            text = " ".join(words[:MAX_EXCERPT_WORDS]) + " ..."
        key = text[:120]
        if key in seen:
            continue
        seen.add(key)
        form = str(getattr(c, "filing_type", "") or "10-K")
        filed = getattr(c, "filed_date", None)
        url = getattr(c, "url", None)
        url = url if isinstance(url, str) and url.startswith("https://") else edgar_url(cik, form)
        i = len(out) + 1
        heading = getattr(c, "subheading", None)
        heading = " ".join(str(heading).split())[:200] if heading else None
        out.append(Excerpt(id=f"risk:{i}", text=text, heading=heading, form=form, filed=filed, url=url,
                           source_id=f"excerpt:{form}:{filed or 'latest'}:risk"))
        if len(out) >= MAX_EXCERPTS:
            break
    return out


def excerpt_source(e: Excerpt) -> Dict[str, Any]:
    label = f"{e.form} Item 1A, Risk Factors" + (f", filed {e.filed}" if e.filed else "")
    return {"id": e.source_id, "kind": "excerpt", "label": label, "form": e.form, "filed": e.filed,
            "url": e.url, "provider": "SEC EDGAR (filing text)"}
