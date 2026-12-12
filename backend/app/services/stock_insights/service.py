"""Stock insights orchestration: cache, single-flight generation, fallback,
events, signed-out preview.

Read paths:
  research endpoint   get_insights(..., signed_in=user is not None, before_llm=...)
  brief endpoint      preview_from_db(db, symbol): DB only, never syncs, never
                      calls the model, never touches the network.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import time
import uuid
from datetime import date, datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from app.services import ai_guard
from app.services.stock_insights import fallback as fb
from app.services.stock_insights.inputs import Excerpt, InsightInputs, build_inputs, excerpt_source, \
    excerpts_from_chunks
from app.services.stock_insights.prompt import MAX_OUTPUT_TOKENS, messages_for_langchain
from app.services.stock_insights.schema import (AI_SECTIONS, DISCLAIMER, LOCKED_MESSAGE, PREVIEW_SECTIONS,
                                                PROMPT_VERSION, SCHEMA_VERSION, SECTION_IDS, SECTION_TITLES,
                                                UNAVAILABLE_TEXT, section)
from app.services.stock_insights.validate import validate_output

logger = logging.getLogger("stock_insights")

FEATURE = "sec_insights"
CACHE_TTL_S = 120 * 86400          # until a new filing changes the key; long TTL is only a backstop
SHORT_TTL_S = 3 * 86400            # risk excerpts missing for good ("none"): try again in a few days
RISK_FAILED_TTL_S = 3600           # risk index was down: pick the excerpts up within the hour
# Failed generations are remembered per filing fingerprint and persisted, so a
# symbol that always fails cannot cost a paid call every few minutes.
MODEL_ERROR_BACKOFF_S = (15 * 60, 15 * 60, 6 * 3600)    # after the 1st, 2nd, 3rd+ failure
INVALID_OUTPUT_BACKOFF_S = 24 * 3600
MAX_INVALID_ATTEMPTS = 3           # then stop until the fingerprint (a new filing) changes
FAIL_RECORD_TTL_S = 30 * 86400
LEASE_TTL_S = 120                  # cross-worker single flight
LEASE_WAIT_S = 90.0
RISK_TTL_S = 7 * 86400
MODEL_TIMEOUT_S = 60.0
RISK_TIMEOUT_S = 8.0
EVENT_TIMEOUT_S = 5.0
RISK_QUERY = "principal risk factors and uncertainties"

# key -> [lock, users]; an entry lives while anyone holds or waits for it.
_flights: Dict[str, List[Any]] = {}


@contextlib.asynccontextmanager
async def _flight(key: str):
    ent = _flights.get(key)
    if ent is None:
        ent = _flights[key] = [asyncio.Lock(), 0]
    ent[1] += 1
    try:
        async with ent[0]:
            yield
    finally:
        ent[1] -= 1
        if ent[1] == 0 and _flights.get(key) is ent:
            del _flights[key]


def _lease_acquire(key: str) -> Optional[str]:
    """Redis SET NX EX lease. Token when acquired or when Redis is not in use
    (the in-process lock then is the only guard); None when another worker holds it."""
    try:
        cli = ai_guard._redis_client()
        if cli is None:
            return "local"
        token = uuid.uuid4().hex
        return token if cli.set(ai_guard._k("lease", key), token, nx=True, ex=LEASE_TTL_S) else None
    except Exception:  # noqa: BLE001
        return "local"


def _lease_release(key: str, token: str) -> None:
    if token == "local":
        return
    try:
        cli = ai_guard._redis_client()
        name = ai_guard._k("lease", key)
        if cli is not None and cli.get(name) in (token, token.encode()):
            cli.delete(name)
    except Exception:  # noqa: BLE001
        pass


def _fail_state(key: str) -> Dict[str, Any]:
    raw = ai_guard.cache_get(f"{key}:fail", persistent=True)
    try:
        d = json.loads(raw) if raw else {}
    except ValueError:
        d = {}
    return d if isinstance(d, dict) else {}


def _blocked_reason(st: Dict[str, Any], now: float) -> Optional[str]:
    """Why a new model call must not happen yet (None = allowed)."""
    if int(st.get("invalid", 0)) >= MAX_INVALID_ATTEMPTS:
        return "invalid_output"
    if now < float(st.get("retry_after", 0)):
        return "invalid_output" if st.get("last") == "invalid_output" else "model_error"
    return None


def _record_failure(key: str, st: Dict[str, Any], reason: str, now: float) -> None:
    st = dict(st)
    if reason == "invalid_output":
        st["invalid"] = int(st.get("invalid", 0)) + 1
        delay = INVALID_OUTPUT_BACKOFF_S
    else:
        st["error"] = n = int(st.get("error", 0)) + 1
        delay = MODEL_ERROR_BACKOFF_S[min(n, len(MODEL_ERROR_BACKOFF_S)) - 1]
    st["last"], st["retry_after"] = reason, now + delay
    ai_guard.cache_set(f"{key}:fail", json.dumps(st), FAIL_RECORD_TTL_S, persistent=True)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def cache_key(inp: InsightInputs) -> str:
    return f"stock_insights:v{SCHEMA_VERSION}:{PROMPT_VERSION}:{inp.symbol}:{inp.fingerprint}"


# ── documents ────────────────────────────────────────────────────────────────

def _generator(kind: str, model: Optional[str] = None, reason: Optional[str] = None) -> Dict[str, Any]:
    return {"kind": kind, "model": model, "prompt_version": PROMPT_VERSION if kind == "ai" else None,
            "generated_at": _now_iso(), "fallback_reason": reason}


def unavailable_doc(symbol: str, reason: str, company_name: Optional[str] = None,
                    filer_type: Optional[str] = None, signed_in: bool = False) -> Dict[str, Any]:
    note = UNAVAILABLE_TEXT[reason]
    return {
        "schema_version": SCHEMA_VERSION, "symbol": symbol, "company_name": company_name or symbol,
        "filer_type": filer_type, "status": "unavailable", "unavailable_reason": reason,
        "message": note, "as_of": None,
        "generator": _generator("data", reason=None),
        "access": {"level": "full" if signed_in else "preview", "locked_sections": [], "message": None},
        "sections": [section(s, [], note=note if s == "summary" else None) for s in SECTION_IDS],
        "metrics": [], "sources": [], "disclaimer": DISCLAIMER,
    }


def assemble(inp: InsightInputs, sections: Dict[str, Dict[str, Any]], generator: Dict[str, Any]) -> Dict[str, Any]:
    sources = dict(inp.sources)
    sources.update({e.source_id: excerpt_source(e) for e in inp.excerpts})
    return {
        "schema_version": SCHEMA_VERSION, "symbol": inp.symbol, "company_name": inp.company_name,
        "filer_type": inp.filer_type, "status": "ok", "unavailable_reason": None, "message": None,
        "as_of": inp.as_of, "generator": generator,
        "access": {"level": "full", "locked_sections": [], "message": None},
        "sections": [sections[s] for s in SECTION_IDS],
        "metrics": [m.public() for m in inp.metrics],
        "sources": list(sources.values()),
        "disclaimer": DISCLAIMER,
    }


def data_doc(inp: InsightInputs, reason: Optional[str], events: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    return assemble(inp, fb.build_sections(inp, events), _generator("data", reason=reason))


def merge_ai(inp: InsightInputs, ai: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    """Model points where they survived validation, deterministic ones elsewhere."""
    base = fb.build_sections(inp, None)
    out = {}
    for sid in SECTION_IDS:
        if sid in AI_SECTIONS and ai.get(sid):
            out[sid] = section(sid, ai[sid])
        else:
            out[sid] = base[sid]
    return out


def finalize(doc: Dict[str, Any], *, full: bool, events: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    """Per-request view: events section (full only), signed-out locking, and
    only the metrics / sources the visible points use."""
    d = copy.deepcopy(doc)
    if not full:
        d.get("generator", {}).pop("validation", None)      # per-section counts include locked sections
    if d.get("status") != "ok":
        d["access"] = {"level": "full" if full else "preview", "locked_sections": [], "message": None}
        return d
    secs = {s["id"]: s for s in d["sections"]}
    if full:
        evs = events or []
        secs["events"] = section("events", fb.event_points(evs), note=None if evs else fb.EVENTS_EMPTY)
        locked: List[str] = []
    else:
        locked = [s for s in SECTION_IDS if s not in PREVIEW_SECTIONS]
        for sid in locked:
            secs[sid] = {"id": sid, "title": SECTION_TITLES[sid], "status": "locked", "points": [], "note": None}
    d["sections"] = [secs[s] for s in SECTION_IDS]
    used_m = {i for s in d["sections"] for p in s["points"] for i in p.get("metric_ids", [])}
    d["metrics"] = [m for m in d["metrics"] if m["id"] in used_m]
    used_s = {i for s in d["sections"] for p in s["points"] for i in p.get("source_ids", [])}
    used_s |= {m["source_id"] for m in d["metrics"]}
    srcs = {s["id"]: s for s in d["sources"]}
    for ev in (events or []) if full else []:
        srcs.setdefault(ev["source_id"], ev["source"])
    d["sources"] = [s for sid, s in srcs.items() if sid in used_s]
    d["access"] = {"level": "full" if full else "preview", "locked_sections": locked,
                   "message": None if full else LOCKED_MESSAGE}
    return d


# ── loaders (network; injected in tests) ─────────────────────────────────────

async def load_risk_chunks(symbol: str) -> List[Any]:
    from app.services.copilot.sources import LiveSources
    return await LiveSources().filings(symbol, RISK_QUERY, filing_types=["10-K"], section="Risk Factors", limit=4)


async def load_risks(inp: InsightInputs, loader: Optional[Callable[[str], Awaitable[List[Any]]]] = None) -> None:
    """Fill inp.excerpts (cached per symbol + data as-of)."""
    key = f"stock_insights:risk:v1:{inp.symbol}:{inp.as_of}"
    cached = await asyncio.to_thread(ai_guard.cache_get, key, persistent=True)
    if cached:
        try:
            inp.excerpts = [Excerpt(**e) for e in json.loads(cached)]
            inp.risk_status = "ok" if inp.excerpts else "none"
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        chunks = await asyncio.wait_for((loader or load_risk_chunks)(inp.symbol), RISK_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001  (timeout, index down, EDGAR down)
        logger.info("insights risks %s failed: %s", inp.symbol, e)
        inp.risk_status = "failed"
        return
    inp.excerpts = excerpts_from_chunks(chunks, inp.cik)
    inp.risk_status = "ok" if inp.excerpts else "none"
    if inp.excerpts:
        await asyncio.to_thread(ai_guard.cache_set, key, json.dumps([e.__dict__ for e in inp.excerpts]),
                                RISK_TTL_S, persistent=True)


def _fmt_date(d: str) -> str:
    return fb._fmt_date(d)


async def load_events(symbol: str, today: Optional[date] = None) -> List[Dict[str, Any]]:
    """Next earnings date and next ex-dividend date, from the cached calendar
    feeds. Estimates are deliberately not used (they are forecasts)."""
    from app.services import dividend_calendar as dc
    from app.services import earnings_calendar as cal
    today = today or cal.today_et()
    out: List[Dict[str, Any]] = []
    try:
        ev = await asyncio.wait_for(cal.next_earnings(symbol, today=today, horizon_days=120), EVENT_TIMEOUT_S)
        p = cal.event_payload(ev, today)
        if p.get("date") and p["date"][:10] >= today.isoformat():
            out.append({"kind": "earnings", "date": p["date"][:10], "label_date": _fmt_date(p["date"]),
                        "hour_label": p.get("hour_label"), "source_id": "provider:earnings_calendar",
                        "source": {"id": "provider:earnings_calendar", "kind": "provider",
                                   "label": "Earnings calendar (Finnhub, Nasdaq, Yahoo Finance)",
                                   "provider": "Finnhub / Nasdaq / Yahoo Finance", "url": None}})
    except Exception as e:  # noqa: BLE001
        logger.debug("insights earnings %s: %s", symbol, e)
    try:
        hist = await asyncio.wait_for(dc.fetch_histories([symbol]), EVENT_TIMEOUT_S)
        h = (hist or {}).get(symbol.upper()) or {}
        nx = h.get("next_ex_date")
        if nx and nx[:10] >= today.isoformat():
            out.append({"kind": "ex_dividend", "date": nx[:10], "label_date": _fmt_date(nx),
                        "source_id": "provider:dividend_calendar",
                        "source": {"id": "provider:dividend_calendar", "kind": "provider",
                                   "label": "Dividend calendar (Yahoo Finance)", "provider": "Yahoo Finance",
                                   "url": None}})
    except Exception as e:  # noqa: BLE001
        logger.debug("insights dividends %s: %s", symbol, e)
    return out


def default_llm_factory():
    """The existing model path, unchanged (provider routing lives elsewhere)."""
    from app.services.agentic.bedrock_client import get_llm_anthropic
    return get_llm_anthropic(max_tokens=MAX_OUTPUT_TOKENS)


def _text_of(resp: Any) -> str:
    c = getattr(resp, "content", resp)
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(b.get("text", "") if isinstance(b, dict) and b.get("type", "text") == "text"
                       else (b if isinstance(b, str) else "") for b in c)
    return str(c or "")


def _model_name(llm: Any) -> Optional[str]:
    for attr in ("model", "model_id", "model_name"):
        v = getattr(llm, attr, None)
        if isinstance(v, str) and v:
            return v
    return None


# ── generation ───────────────────────────────────────────────────────────────

async def generate_doc(inp: InsightInputs, *, before_llm: Callable[[], bool],
                       llm_factory: Optional[Callable[[], Any]] = None) -> Tuple[Optional[Dict[str, Any]], str]:
    """(document, "") on success, (None, reason) otherwise. ``before_llm`` admits
    the request on the user's AI quota and binds the guard context; it may
    raise ai_guard.AIQuotaError or an HTTPException, which propagate."""
    llm = (llm_factory or default_llm_factory)()   # built once; the guard callback resolves the user's context at call time
    if llm is None:
        return None, "model_unavailable"
    if before_llm() is False:
        return None, "signed_out"
    try:
        resp = await asyncio.wait_for(llm.ainvoke(messages_for_langchain(inp)), MODEL_TIMEOUT_S)
    except ai_guard.AIQuotaError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("insights model call failed for %s: %s", inp.symbol, e)
        return None, "model_error"
    ai, report = validate_output(_text_of(resp), inp)
    if report.get("dropped") or report.get("error"):
        logger.info("insights %s validation: %s", inp.symbol, report)
    if not ai:
        return None, "invalid_output"
    doc = assemble(inp, merge_ai(inp, ai), _generator("ai", model=_model_name(llm)))
    doc["generator"]["validation"] = {"kept": report.get("kept", {}), "dropped": len(report.get("dropped", []))}
    return doc, ""


async def get_insights(symbol: str, rows: List[Dict[str, Any]], company: Dict[str, Any], *,
                       filer_type: str = "domestic", signed_in: bool = False,
                       before_llm: Optional[Callable[[], bool]] = None,
                       llm_factory: Optional[Callable[[], Any]] = None,
                       risk_loader: Optional[Callable[[str], Awaitable[List[Any]]]] = None,
                       events_loader: Optional[Callable[[str], Awaitable[List[Dict[str, Any]]]]] = None,
                       ) -> Dict[str, Any]:
    from fastapi import HTTPException
    # resolved at call time so tests and the provider branch can swap the module functions
    risk_loader = risk_loader or load_risk_chunks
    events_loader = events_loader or load_events

    inp = build_inputs(symbol, rows, company, filer_type)
    if not inp.has_data():
        reason = "foreign_filer" if filer_type == "foreign" else "no_statements"
        return unavailable_doc(symbol, reason, company.get("company_name"), filer_type, signed_in)

    key = cache_key(inp)
    doc: Optional[Dict[str, Any]] = None
    raw = await asyncio.to_thread(ai_guard.cache_get, key, persistent=True)
    if raw:
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = None
    reason: Optional[str] = None if doc else "signed_out"

    if doc is None and signed_in and before_llm is not None:
        async with _flight(key):
            raw = await asyncio.to_thread(ai_guard.cache_get, key, persistent=True)
            if raw:
                doc = json.loads(raw)
            else:
                state = await asyncio.to_thread(_fail_state, key)
                blocked = _blocked_reason(state, time.time())
                token = await asyncio.to_thread(_lease_acquire, key) if blocked is None else None
                if blocked is not None:
                    reason = blocked
                elif token is None:                     # another worker is generating this key
                    deadline = time.monotonic() + LEASE_WAIT_S
                    while doc is None and time.monotonic() < deadline:
                        await asyncio.sleep(1.0)
                        raw = await asyncio.to_thread(ai_guard.cache_get, key, persistent=True)
                        if raw:
                            doc = json.loads(raw)
                        elif await asyncio.to_thread(ai_guard.cache_get, f"{key}:fail", persistent=True):
                            break
                    reason = "model_unavailable"
                else:
                    try:
                        await load_risks(inp, risk_loader)
                        try:
                            doc, reason = await generate_doc(inp, before_llm=before_llm, llm_factory=llm_factory)
                        except ai_guard.AIQuotaError:
                            doc, reason = None, "ai_limit"
                        except HTTPException as e:
                            doc, reason = None, "not_verified" if e.status_code == 403 else "signed_out"
                        if doc is not None:
                            ttl = {"ok": CACHE_TTL_S, "none": SHORT_TTL_S}.get(inp.risk_status, RISK_FAILED_TTL_S)
                            await asyncio.to_thread(ai_guard.cache_set, key, json.dumps(doc), ttl, persistent=True)
                        elif reason in ("model_error", "invalid_output"):
                            await asyncio.to_thread(_record_failure, key, state, reason, time.time())
                    finally:
                        await asyncio.to_thread(_lease_release, key, token)
    elif doc is None and signed_in:
        reason = "model_unavailable"

    events: Optional[List[Dict[str, Any]]] = None
    if signed_in:
        try:
            events = await events_loader(symbol)
        except Exception:  # noqa: BLE001
            events = []
    if doc is None:
        if signed_in and inp.risk_status == "not_loaded":
            await load_risks(inp, risk_loader)
        doc = data_doc(inp, reason, events)
    return finalize(doc, full=signed_in, events=events)


# ── DB helpers (sync; call in a worker thread) ────────────────────────────────

ROW_FIELDS = ("period", "fiscal_year", "fiscal_quarter", "form", "period_end_date", "filed_date",
              "revenue", "gross_profit", "operating_income", "net_income", "eps_diluted", "shares_diluted",
              "operating_cash_flow", "capital_expenditures", "free_cash_flow", "cash_and_equivalents",
              "total_assets", "total_liabilities", "current_assets", "current_liabilities", "long_term_debt",
              "stockholders_equity")


def rows_as_dicts(rows: List[Any]) -> List[Dict[str, Any]]:
    return [{f: getattr(r, f, None) for f in ROW_FIELDS} for r in rows]


def preview_from_db(db, symbol: str) -> Optional[Dict[str, Any]]:
    """Signed-out preview for the stock page / Research header: the cached AI
    document if one exists for the current filings, otherwise the
    deterministic one. DB and cache reads only. None when the symbol is not a
    company we have statements for."""
    from app.models.edgar import CompanyEDGAR, FinancialStatement
    from app.models.symbol import Symbol
    from app.services.ticker_validation import classify_asset_type

    sym = db.query(Symbol).filter(Symbol.symbol == symbol).first()
    if sym is None or classify_asset_type(symbol, sym.asset_type) != "equity":
        return None
    rows = (db.query(FinancialStatement).filter(FinancialStatement.symbol_id == sym.id)
            .order_by(FinancialStatement.period_end_date.desc()).limit(24).all())
    if not rows:
        return None
    edgar = db.query(CompanyEDGAR).filter(CompanyEDGAR.symbol_id == sym.id).first()
    company = {"company_name": (edgar.company_name if edgar else None) or sym.name or symbol,
               "sic_description": edgar.sic_description if edgar else None, "cik": edgar.cik if edgar else None}
    inp = build_inputs(symbol, rows_as_dicts(rows), company, "domestic")
    if not inp.has_data():
        return None
    raw = ai_guard.cache_get(cache_key(inp), persistent=True)
    doc = None
    if raw:
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = None
    if doc is None:
        doc = data_doc(inp, "signed_out")
    return finalize(doc, full=False, events=None)


# ── legacy markdown (old clients read ``insights``) ──────────────────────────

def to_markdown(doc: Dict[str, Any]) -> str:
    if doc.get("status") != "ok":
        return doc.get("message") or "No filing-based insights are available."
    lines = [f"**{doc['symbol']} - {doc.get('company_name') or doc['symbol']}**"]
    for s in doc["sections"]:
        if s["status"] != "ok" or not s["points"]:
            continue
        lines.append(f"\n### {s['title']}")
        lines += [f"- {p['text']}" for p in s["points"]]
    if doc.get("access", {}).get("level") == "preview":
        lines.append("\n_Sign in to see every section._")
    lines.append(f"\n_{doc['disclaimer']}_")
    return "\n".join(lines)
