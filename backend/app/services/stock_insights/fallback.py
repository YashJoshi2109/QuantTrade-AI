"""Deterministic insights: every section built from the structured inputs with
fixed sentences, no model. Used when the visitor is signed out and nothing is
cached, when the model is unavailable / over budget / returns garbage, and to
fill any section the model's output lost in validation."""
from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional

from app.services.stock_insights.inputs import InsightInputs, Metric, excerpt_source
from app.services.stock_insights.schema import point, section


def _pct_words(m: Metric, up: str = "up", down: str = "down") -> str:
    word = up if m.value >= 0 else down
    return f"{word} {abs(m.value):.1f}%"


def _pp_words(m: Metric) -> str:
    word = "up" if m.value >= 0 else "down"
    return f"{word} {abs(m.value):.1f} pp"


def _income_phrase(m: Metric) -> str:
    if m.value < 0:
        return f"a net loss of {m.display.lstrip('-')}"
    return f"net income of {m.display}"


def _ids(*ms: Optional[Metric]) -> List[str]:
    return [m.id for m in ms if m is not None]


def _srcs(*ms: Optional[Metric]) -> List[str]:
    return list(dict.fromkeys(m.source_id for m in ms if m is not None))


class _M:
    """Metric lookup by key + period role (q, q_yoy, q_prev, fy, fy_prev, bs)."""

    def __init__(self, inp: InsightInputs):
        self.by = inp.by_id()
        self.lab = inp.labels

    def __call__(self, key: str, role: str) -> Optional[Metric]:
        per = self.lab.get(f"{role}_period")
        return self.by.get(f"{key}:{per}") if per else None


def summary_points(inp: InsightInputs) -> List[Dict[str, Any]]:
    m = _M(inp)
    lab = inp.labels
    pts: List[Dict[str, Any]] = []
    rev_q, yoy_q, ni_q = m("revenue", "q"), m("revenue_yoy", "q"), m("net_income", "q")
    if rev_q:
        s = f"{inp.company_name} reported revenue of {rev_q.display} for {lab['q']}"
        if yoy_q:
            s += f", {_pct_words(yoy_q)} from {lab['q_yoy']}"
        s += f", and {_income_phrase(ni_q)}." if ni_q else "."
        pts.append(point(s, _ids(rev_q, yoy_q, ni_q), _srcs(rev_q, yoy_q, ni_q)))
    rev_fy, yoy_fy, fcf_fy = m("revenue", "fy"), m("revenue_yoy", "fy"), m("free_cash_flow", "fy")
    if rev_fy:
        s = f"For {lab['fy']}, revenue was {rev_fy.display}"
        if yoy_fy:
            s += f" ({_pct_words(yoy_fy)} from {lab['fy_prev']})"
        s += f" and free cash flow was {fcf_fy.display}." if fcf_fy else "."
        pts.append(point(s, _ids(rev_fy, yoy_fy, fcf_fy), _srcs(rev_fy, yoy_fy, fcf_fy)))
    if not pts and inp.metrics:
        first = inp.metrics[0]
        pts.append(point(f"{inp.company_name}: {first.label.lower()} was {first.display} for {first.period}.",
                         [first.id], [first.source_id]))
    if pts and inp.as_of:
        pts[-1]["text"] += f" Figures are from SEC filings through {inp.as_of}."
    # one summary point, two or three sentences
    if len(pts) > 1:
        merged = point(" ".join(p["text"] for p in pts), sum((p["metric_ids"] for p in pts), []),
                       sum((p["source_ids"] for p in pts), []))
        return [merged]
    return pts


def changes_points(inp: InsightInputs) -> List[Dict[str, Any]]:
    m = _M(inp)
    lab = inp.labels
    pts = []
    rev, rev_prior, yoy = m("revenue", "q"), m("revenue", "q_yoy"), m("revenue_yoy", "q")
    if rev and yoy and rev_prior:
        pts.append(point(f"Revenue for {lab['q']} was {rev.display}, {_pct_words(yoy)} from {rev_prior.display} "
                         f"in {lab['q_yoy']}.", _ids(rev, yoy, rev_prior), _srcs(rev, rev_prior)))
    qoq = m("revenue_qoq", "q")
    if qoq:
        pts.append(point(f"Against the prior quarter ({lab['q_prev']}), revenue was {_pct_words(qoq)}.",
                         _ids(qoq), _srcs(qoq)))
    om, om_chg, om_prior = m("operating_margin", "q"), m("operating_margin_change", "q"), m("operating_margin", "q_yoy")
    if om and om_chg and om_prior:
        pts.append(point(f"Operating margin was {om.display} in {lab['q']}, {_pp_words(om_chg)} from "
                         f"{om_prior.display} a year earlier.", _ids(om, om_chg, om_prior), _srcs(om, om_prior)))
    ni, ni_prior, ni_yoy = m("net_income", "q"), m("net_income", "q_yoy"), m("net_income_yoy", "q")
    if ni and ni_prior:
        if ni_yoy:
            s = f"Net income was {ni.display}, {_pct_words(ni_yoy)} from {ni_prior.display}."
        else:   # change on a loss base is not meaningful as a percent
            s = f"Net income was {ni.display}, compared with {ni_prior.display} in {lab['q_yoy']}."
        pts.append(point(s, _ids(ni, ni_prior, ni_yoy), _srcs(ni, ni_prior)))
    return pts[:4]


def growth_points(inp: InsightInputs) -> List[Dict[str, Any]]:
    m = _M(inp)
    lab = inp.labels
    pts = []
    for role in ("fy", "q"):
        rev, prior, yoy = m("revenue", role), m("revenue", f"{role}_yoy" if role == "q" else "fy_prev"), \
            m("revenue_yoy", role)
        if rev and yoy and prior:
            pts.append(point(f"{lab[role]} revenue was {rev.display}, {_pct_words(yoy)} from {prior.display}.",
                             _ids(rev, yoy, prior), _srcs(rev, prior)))
    for key, label in (("operating_income_yoy", "Operating income"), ("eps_yoy", "Diluted EPS")):
        for role in ("fy", "q"):
            g = m(key, role)
            if g:
                pts.append(point(f"{label} for {lab[role]} was {_pct_words(g)} year over year.", _ids(g), _srcs(g)))
                break
    if not pts:
        rev = m("revenue", "q") or m("revenue", "fy")
        if rev:
            pts.append(point(f"Revenue was {rev.display} for {rev.period}. A comparable prior period is not "
                             f"available, so no growth rate is shown.", _ids(rev), _srcs(rev)))
    return pts[:4]


def margins_points(inp: InsightInputs) -> List[Dict[str, Any]]:
    m = _M(inp)
    lab = inp.labels
    pts = []
    for role in ("q", "fy"):
        g, o, n = m("gross_margin", role), m("operating_margin", role), m("net_margin", role)
        parts = [f"{x.label.lower()} {x.display}" for x in (g, o, n) if x]
        if parts:
            pts.append(point(f"{lab[role]}: " + ", ".join(parts) + ".", _ids(g, o, n), _srcs(g, o, n)))
    for key in ("gross_margin_change", "net_margin_change"):
        c = m(key, "q")
        if c:
            pts.append(point(f"{c.label.replace(', year over year', '')} was {_pp_words(c)} year over year "
                             f"({c.basis}).", _ids(c), _srcs(c)))
    return pts[:4]


def cash_flow_points(inp: InsightInputs) -> List[Dict[str, Any]]:
    m = _M(inp)
    lab = inp.labels
    pts = []
    role = "fy" if m("operating_cash_flow", "fy") else "q"
    ocf, capex, fcf = m("operating_cash_flow", role), m("capital_expenditures", role), m("free_cash_flow", role)
    if ocf:
        s = f"{lab[role]} operating cash flow was {ocf.display}"
        if capex:
            s += f" and capital expenditures were {capex.display}"
        s += f", leaving free cash flow of {fcf.display}." if fcf else "."
        pts.append(point(s, _ids(ocf, capex, fcf), _srcs(ocf, capex, fcf)))
    fm = m("fcf_margin", role)
    if fm:
        pts.append(point(f"Free cash flow was {fm.display} of revenue in {lab[role]}.", _ids(fm), _srcs(fm)))
    fy_yoy = m("free_cash_flow_yoy", "fy")
    prior = m("free_cash_flow", "fy_prev")
    if fy_yoy and prior:
        pts.append(point(f"Free cash flow was {_pct_words(fy_yoy)} from {prior.display} in {lab['fy_prev']}.",
                         _ids(fy_yoy, prior), _srcs(fy_yoy, prior)))
    return pts[:4]


def balance_points(inp: InsightInputs) -> List[Dict[str, Any]]:
    m = _M(inp)
    pts = []
    cash, debt, eq = m("cash", "bs"), m("long_term_debt", "bs"), m("equity", "bs")
    at = (cash or debt or eq).period if (cash or debt or eq) else None
    parts = []
    if cash:
        parts.append(f"cash and equivalents of {cash.display}")
    if debt:
        parts.append(f"long-term debt of {debt.display}")
    if parts:
        pts.append(point(f"{at[0].upper() + at[1:]}, the company reported " + " and ".join(parts) + ".",
                         _ids(cash, debt), _srcs(cash, debt)))
    if eq:
        if eq.value < 0:
            pts.append(point(f"Shareholders' equity was negative at {eq.display}, so debt to equity is not "
                             f"meaningful.", _ids(eq), _srcs(eq)))
        else:
            de = m("debt_to_equity", "bs")
            s = f"Shareholders' equity was {eq.display}"
            s += f"; long-term debt to equity was {de.display}." if de else "."
            pts.append(point(s, _ids(eq, de), _srcs(eq, de)))
    cr = m("current_ratio", "bs")
    if cr:
        pts.append(point(f"The current ratio was {cr.display}.", _ids(cr), _srcs(cr)))
    prior_role = "q_yoy" if inp.labels.get("q_period") else "fy_prev"
    prior_debt = m("long_term_debt", prior_role)
    if debt and prior_debt:
        pts.append(point(f"Long-term debt was {debt.display} compared with {prior_debt.display} "
                         f"{prior_debt.period}.", _ids(debt, prior_debt), _srcs(debt, prior_debt)))
    return pts[:4]


RISKS_MISSING = ("Risk factor text was not available from the filing index right now. Item 1A of the latest "
                 "10-K lists the company's own risk factors.")


def risk_points(inp: InsightInputs) -> List[Dict[str, Any]]:
    pts = []
    for e in inp.excerpts[:3]:
        if e.heading:
            text = e.heading
        else:
            first = e.text.split(". ")[0].strip()
            text = first if len(first) <= 240 else first[:237].rsplit(" ", 1)[0] + " ..."
        text = text.rstrip(". ") + "."
        pts.append(point(f"The {e.form} lists this risk: “{text[:-1]}”", [], [e.source_id]))
    return pts


def watch_points(inp: InsightInputs, events: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    m = _M(inp)
    lab = inp.labels
    pts = []
    yoy = m("revenue_yoy", "q") or m("revenue_yoy", "fy")
    if yoy:
        pts.append(point(f"Whether the revenue trend continues: {yoy.display} year over year in {yoy.basis}.",
                         _ids(yoy), _srcs(yoy)))
    om_chg = m("operating_margin_change", "q") or m("operating_margin_change", "fy")
    if om_chg:
        pts.append(point(f"The direction of operating margin, which moved {om_chg.display} ({om_chg.basis}).",
                         _ids(om_chg), _srcs(om_chg)))
    debt, prior = m("long_term_debt", "bs"), m("long_term_debt", "q_yoy" if lab.get("q_period") else "fy_prev")
    if debt and prior and prior.value > 0 and abs(debt.value / prior.value - 1) >= 0.1:
        pts.append(point(f"How borrowing develops: long-term debt is {debt.display} against {prior.display} a year earlier.",
                         _ids(debt, prior), _srcs(debt, prior)))
    for ev in events or []:
        if ev.get("kind") == "earnings":
            pts.append(point(f"The next earnings report, listed for {ev['label_date']}, which comes with the next "
                             f"10-Q or 10-K.", [], [ev["source_id"]]))
            break
    return pts[:4]


# ── events (deterministic, never model-written) ────────────────────────────────

def _fmt_date(d: str) -> str:
    try:
        x = date.fromisoformat(d[:10])
    except ValueError:
        return d
    return x.strftime("%a, %b %-d, %Y")


def event_points(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    pts = []
    for ev in events:
        if ev.get("kind") == "earnings":
            hour = f" ({ev['hour_label'].lower()})" if ev.get("hour_label") else ""
            pts.append(point(f"Next earnings report: {ev['label_date']}{hour}. Date as listed by the earnings "
                             f"calendar; companies sometimes move it.", [], [ev["source_id"]]))
        elif ev.get("kind") == "ex_dividend":
            pts.append(point(f"Next ex-dividend date: {ev['label_date']}. Shares bought on or after this date do "
                             f"not receive the upcoming dividend.", [], [ev["source_id"]]))
    return pts


EVENTS_EMPTY = "No upcoming earnings or ex-dividend date is listed in the calendars we use."


def build_sections(inp: InsightInputs, events: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Dict[str, Any]]:
    """All sections, deterministic. ``events`` None means not loaded (signed out)."""
    risks = risk_points(inp)
    out = {
        "summary": section("summary", summary_points(inp)),
        "changes": section("changes", changes_points(inp),
                           note=None if changes_points(inp) else "A comparable prior period is not available yet."),
        "growth": section("growth", growth_points(inp)),
        "margins": section("margins", margins_points(inp),
                           note=None if margins_points(inp) else "Margins need positive revenue and the matching "
                                                                  "profit lines, which this filing does not report."),
        "cash_flow": section("cash_flow", cash_flow_points(inp)),
        "balance_sheet": section("balance_sheet", balance_points(inp)),
        "risks": section("risks", risks, note=None if risks else RISKS_MISSING),
        "events": section("events", event_points(events or []),
                          note=None if events else EVENTS_EMPTY),
        "watch": section("watch", watch_points(inp, events)),
    }
    return out


def excerpt_sources(inp: InsightInputs) -> Dict[str, Dict[str, Any]]:
    return {e.source_id: excerpt_source(e) for e in inp.excerpts}
