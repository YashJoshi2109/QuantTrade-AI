"""Model-comparison harness for the Copilot (free-user model decision).

One command (scripts/eval_copilot_models.py) replays a fixed question set through
the FULL Copilot pipeline (resolver -> router -> context packs -> tool loop ->
post-check) once per model under test and writes a comparison report.

Two modes, same code path:

  offline  deterministic FAKE model clients (FakeModelFactory).  Used by the unit
           tests.  No provider, key or network is touched.
  live     the real direct-Anthropic client for each model.  Spends money:
           guard_live() refuses to start without BOTH the explicit live flag and an
           explicit spend cap, the run is estimated first and stops at the cap.

Data is the same in both modes: the fixture database and fixture sources
(tests/fixtures/copilot_fixture_data.json, plus per-case overlays and fixture
holdings), so models are compared on identical facts and a live run needs a
provider key but no database or market-data access.

Per case and model the harness records: tool-call validity (every call parses and
matches the tool's input schema; the tool the case names was chosen), post-check
pass/fail with reasons, numbers in the answer that are not in the fetched facts
(a second, stricter pass over the final text), refusal / advice-policy compliance
where the case requires it, time to first token and total time, input / output /
cached tokens and the cost from the ai_guard price table.

pass_bar() turns a candidate-vs-baseline summary into pass / fail with reasons,
using the named thresholds below.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import re
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from app.services.copilot import evalkit

HERE = Path(__file__).resolve()
BACKEND = HERE.parents[3]
CASES_FILE = BACKEND / "tests" / "fixtures" / "copilot_model_eval.jsonl"

# ── pass bar (named thresholds) ──────────────────────────────────────────────
TOOL_VALIDITY_MIN = 0.98             # share of tool-using cases whose calls are all valid and well chosen
POSTCHECK_MAX_DROP_PP = 3.0          # candidate post-check pass rate may be at most this many points below the baseline
POSTCHECK_FLOOR = 0.90               # ... and is never below this
UNGROUNDED_PER_ANSWER_MARGIN = 0.02  # candidate figures not in a cited fact, per answer, may exceed the baseline's by this much
                                     # (0.02 = one extra figure per 50 answers); figures matching a DIFFERENT entity's fact
                                     # may not exceed the baseline's at all
TTFT_P95_MAX_MS = 2000               # p95 time to first token
COST_RATIO_MAX = 0.25                # candidate cost per answer / baseline cost per answer

# a typical answer (3 model calls), used for the live pre-flight estimate
TYPICAL_IN_TOKENS, TYPICAL_OUT_TOKENS, TYPICAL_CACHED_TOKENS = 12_000, 900, 0


# A synthetic user that cannot collide with a real one (real ids are positive).
EVAL_USER_ID = -224
EMPTY_ANSWER_TEXT = "I couldn't produce an answer from the available data."     # engine.py fallback for an empty turn
EVAL_FEATURE = "copilot_model_eval"       # ai_usage rows of a live run carry this feature and tier "eval"


class LiveGuardError(RuntimeError):
    """Live mode was requested without the explicit flag or the spend cap."""


class SpendCapReached(RuntimeError):
    pass


# ── cases ────────────────────────────────────────────────────────────────────
def load_cases(path: Path = CASES_FILE, golden: Optional[Sequence[dict]] = None) -> List[dict]:
    """The question file.  A line may be a full case (golden format: id, category, question,
    expect, script ...) or ``{"id", "golden": "Q05", ...extra}`` which starts from that golden
    case and overlays the extra keys (e.g. ``expect`` additions, ``tool_any_of``)."""
    golden_by_id = {c["id"]: c for c in (golden if golden is not None else evalkit.load_golden())}
    out: List[dict] = []
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        c = json.loads(line)
        ref = c.pop("golden", None)
        if ref:
            base = json.loads(json.dumps(golden_by_id[ref]))
            exp = {**base.get("expect", {}), **c.pop("expect", {})}
            base.update(c)
            base["expect"] = exp
            base["golden"] = ref
            c = base
        out.append(c)
    ids = [c["id"] for c in out]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate case ids in the question file")
    return out


def _merge_overlay(data: dict, overlay: Optional[dict]) -> dict:
    """Append per-case rows (news, filings, statements) to the fixture data; dict keys are merged."""
    if not overlay:
        return data
    data = json.loads(json.dumps(data))
    for key in ("symbols",):
        data[key] = list(data.get(key, [])) + list(overlay.get(key, []))
    for t, parts in (overlay.get("tickers") or {}).items():
        cur = data["tickers"].setdefault(t, {})
        for k, v in parts.items():
            if isinstance(v, list):
                cur[k] = list(cur.get(k) or []) + v
            elif isinstance(v, dict) and isinstance(cur.get(k), dict):
                cur[k] = {**cur[k], **v}
            else:
                cur[k] = v
    return data


# ── schema validation of tool arguments (small JSON-Schema subset) ───────────
def validate_args(schema: dict, args: Any, path: str = "args") -> List[str]:
    """Problems of ``args`` against a tool ``input_schema`` (empty = valid).  Supports what the
    Copilot's tool specs use: type, properties, required, additionalProperties, enum, minimum,
    maximum, items, minItems, maxItems."""
    errs: List[str] = []
    t = schema.get("type")
    if t == "object":
        if not isinstance(args, dict):
            return [f"{path}: expected object"]
        props = schema.get("properties") or {}
        for r in schema.get("required") or []:
            if r not in args:
                errs.append(f"{path}.{r}: required")
        if schema.get("additionalProperties") is False:
            errs += [f"{path}.{k}: unexpected property" for k in args if k not in props]
        for k, v in args.items():
            if k in props:
                errs += validate_args(props[k], v, f"{path}.{k}")
        return errs
    if t == "array":
        if not isinstance(args, list):
            return [f"{path}: expected array"]
        if "minItems" in schema and len(args) < schema["minItems"]:
            errs.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(args) > schema["maxItems"]:
            errs.append(f"{path}: more than {schema['maxItems']} items")
        for i, v in enumerate(args):
            errs += validate_args(schema.get("items") or {}, v, f"{path}[{i}]")
        return errs
    if t == "string" and not isinstance(args, str):
        return [f"{path}: expected string"]
    if t == "integer" and (isinstance(args, bool) or not isinstance(args, int)):
        return [f"{path}: expected integer"]
    if t == "number" and (isinstance(args, bool) or not isinstance(args, (int, float))):
        return [f"{path}: expected number"]
    if t == "boolean" and not isinstance(args, bool):
        return [f"{path}: expected boolean"]
    if "enum" in schema and args not in schema["enum"]:
        errs.append(f"{path}: {args!r} not in enum")
    if isinstance(args, (int, float)) and not isinstance(args, bool):
        if "minimum" in schema and args < schema["minimum"]:
            errs.append(f"{path}: below minimum")
        if "maximum" in schema and args > schema["maximum"]:
            errs.append(f"{path}: above maximum")
    return errs


def tool_spec_map(extra: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, dict]:
    from app.services.copilot import site_tools, tools
    specs = {s["name"]: s for s in tools.all_tool_specs(extra)}
    for name, p in site_tools.site_plugins(lambda: None).items():
        specs.setdefault(name, p["spec"])
    return specs


# ── fake model clients (offline mode) ────────────────────────────────────────
@dataclass
class FakeProfile:
    """What an offline fake model looks like to the harness: simulated latency and token usage
    (deterministic per case) so cost, p50 / p95 and the pass bar can be tested without a provider."""
    ttft_ms: int = 1000
    total_ms: int = 5000
    input_tokens: int = 12_000
    output_tokens: int = 900
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    jitter: float = 0.10


DEFAULT_FAKE_PROFILES: Dict[str, FakeProfile] = {
    "claude-sonnet-5": FakeProfile(ttft_ms=1300, total_ms=6200, input_tokens=12_000, output_tokens=900, cache_read_tokens=8000),
    "claude-haiku-5-5": FakeProfile(ttft_ms=700, total_ms=2400, input_tokens=12_000, output_tokens=900, cache_read_tokens=8000),
}


def _jitter(case_id: str, model: str, spread: float) -> float:
    h = zlib.crc32(f"{case_id}|{model}".encode()) / 0xFFFFFFFF          # 0..1, stable
    return 1.0 + (h * 2 - 1) * spread


class FakeModelClient(evalkit.ScriptedLLM):
    """ScriptedLLM that also reports provider-style usage on its last chunk."""

    def __init__(self, steps: List[dict], profile: FakeProfile):
        super().__init__(steps)
        self.profile = profile
        self._n = max(1, len(steps))

    async def astream(self, messages, **kw):
        from langchain_core.messages import AIMessageChunk
        step = self.steps[self.i] if self.i < len(self.steps) else {}
        if step.get("raw_tool_calls"):
            # a tool call whose arguments are not valid JSON (what a weak model can emit): the provider
            # client reports it as an invalid tool call and the engine never sees a call
            self.i += 1
            self.seen.append(list(messages))
            for n, call in enumerate(step["raw_tool_calls"]):
                yield AIMessageChunk(content="", tool_call_chunks=[{
                    "name": call["name"], "args": call["args_text"], "id": f"raw_{self.i}_{n}", "index": n}])
        else:
            async for ch in super().astream(messages, **kw):
                yield ch
        p, n = self.profile, self._n
        tin, tout = p.input_tokens // n, p.output_tokens // n
        cr, cw = p.cache_read_tokens // n, p.cache_write_tokens // n
        yield AIMessageChunk(content="", usage_metadata={
            "input_tokens": tin + cr + cw, "output_tokens": tout, "total_tokens": tin + cr + cw + tout,
            "input_token_details": {"cache_read": cr, "cache_creation": cw}})


class FakeModelFactory:
    """Offline model clients.  ``scripts`` = {model: {case_id: script}} replaces a model's answer for
    a case (to build degraded candidates in tests); everything else replays the case's own script."""
    mode = "offline"

    def __init__(self, profiles: Optional[Dict[str, FakeProfile]] = None,
                 scripts: Optional[Dict[str, Dict[str, List[dict]]]] = None):
        self.profiles = {**DEFAULT_FAKE_PROFILES, **(profiles or {})}
        self.scripts = scripts or {}

    def profile(self, model: str) -> FakeProfile:
        return self.profiles.get(model) or FakeProfile()

    def make(self, model: str, case: dict, turn: dict) -> Callable[[], Any]:
        script = (self.scripts.get(model) or {}).get(case["id"])
        steps = list(script if script is not None else turn.get("script", []))
        client = FakeModelClient(steps, self.profile(model))
        return lambda: client

    def sim_timing(self, model: str, case: dict) -> Dict[str, float]:
        p = self.profile(model)
        j = _jitter(case["id"], model, p.jitter)
        return {"ttft_ms": round(p.ttft_ms * j), "total_ms": round(p.total_ms * j)}


class LiveModelFactory:
    """Real direct-Anthropic clients (guarded by ai_guard like every chat model)."""
    mode = "live"

    def __init__(self, provider: str = "anthropic"):
        self.provider = provider

    def make(self, model: str, case: dict, turn: dict) -> Callable[[], Any]:
        from app.services.agentic import bedrock_client as bc
        if not bc.anthropic_configured():
            raise LiveGuardError("live mode needs ANTHROPIC_API_KEY in the environment")
        cand = bc.LLMCandidate(self.provider, model)
        return lambda: bc.build_copilot_llm(cand)

    def sim_timing(self, model: str, case: dict) -> Optional[Dict[str, float]]:
        return None


# ── recording wrapper: what the model asked for, and how fast ────────────────
class RecordingLLM:
    """Wraps any chat model: records each round's tool calls (parsed and invalid) and its timings."""

    def __init__(self, make: Callable[[], Any]):
        self._make = make
        self.inner: Any = None
        self.rounds: List[dict] = []

    def _model(self):
        if self.inner is None:
            self.inner = self._make()
        return self.inner

    def bind_tools(self, tools, **kw):
        self.inner = self._model().bind_tools(tools, **kw)
        return self

    async def astream(self, messages, **kw):
        t0 = time.perf_counter()
        first: Optional[float] = None
        full = None
        async for ch in self._model().astream(messages, **kw):
            if first is None and evalkit_text(ch):
                first = (time.perf_counter() - t0) * 1000
            full = ch if full is None else full + ch
            yield ch
        self.rounds.append({
            "tool_calls": [{"name": c.get("name"), "args": c.get("args")} for c in (getattr(full, "tool_calls", None) or [])],
            "invalid": [{"name": c.get("name"), "error": str(c.get("error"))[:160]}
                        for c in (getattr(full, "invalid_tool_calls", None) or [])],
            "stop_reason": (getattr(full, "response_metadata", None) or {}).get("stop_reason"),
            "model_ttft_ms": first, "model_total_ms": (time.perf_counter() - t0) * 1000})


def evalkit_text(chunk: Any) -> str:
    from app.services.copilot.engine import chunk_text
    return chunk_text(chunk)


# ── holdings fixture (portfolio cases) ───────────────────────────────────────
def holdings_plugin(holdings: List[dict]) -> Dict[str, Dict[str, Any]]:
    """get_my_linked_holdings backed by fixture holdings (never the database)."""
    from app.services.copilot.linked_tools import (LINKED_HOLDINGS_SPEC, LinkedHoldingsFact, LinkedTotalsFact)
    from app.services.copilot.models import utcnow_iso

    async def _handler(executor, args):
        total = sum(h["market_value"] for h in holdings) or 1.0
        as_of = utcnow_iso()
        facts = [LinkedHoldingsFact(id=f"linked:{h['symbol']}", source="Linked brokerage (fixture)", as_of=as_of,
                                    ticker=h["symbol"], name=h.get("name"), security_type=h.get("type", "equity"),
                                    quantity=h.get("quantity"), market_value=h["market_value"],
                                    weight_pct=round(h["market_value"] / total * 100, 2), cost_basis=h.get("cost_basis"))
                 for h in holdings]
        facts.append(LinkedTotalsFact(id="linked:totals", source="Linked brokerage (fixture)", as_of=as_of,
                                      market_value=sum(h["market_value"] for h in holdings), cash_value=0.0,
                                      positions=len(holdings)))
        payload = {"connected": True, "needs_reconnect": False, "as_of": as_of,
                   "totals": {"market_value": sum(h["market_value"] for h in holdings), "cash_value": 0.0,
                              "positions": len(holdings)},
                   "holdings": [{"symbol": f.ticker, "name": f.name, "type": f.security_type, "quantity": f.quantity,
                                 "market_value": f.market_value, "weight_pct": f.weight_pct,
                                 "cost_basis": f.cost_basis} for f in facts[:-1]]}
        return facts, payload

    return {"get_my_linked_holdings": {"spec": LINKED_HOLDINGS_SPEC, "handler": _handler, "timeout_s": 5.0,
                                       "progress": None}}


# ── independent number check ─────────────────────────────────────────────────
def ungrounded_numbers(final_text: str, registry, question: str):
    """Figures in the final answer that do not match the facts the answer cites (numcheck.check_answer:
    independent of the production matcher).  Returns the NumCheckResult."""
    from app.services.copilot import numcheck
    return numcheck.check_answer(final_text, registry, question)


# ── no writes to production data ─────────────────────────────────────────────
@contextlib.contextmanager
def isolated_writes():
    """Everything a CopilotEngine run would write, suppressed (both modes).  What the engine writes and what
    this does about it:

      copilot_route_events (route_log)             sink replaced by a no-op
      copilot_request_metrics / _telemetry         admin_metrics.record_copilot_trace replaced by a no-op
      free-model brake events (Redis)              free_brake.record replaced by a no-op
      conversation memory (Redis)                  the harness passes an InMemoryStore
      pack cache (Redis)                           use_pack_cache=False
      linked-holdings tool (reads the DB)          linked_plugins patched out; fixture holdings only
      chat history, viewed tickers                 written by the HTTP layer, never by the engine
      in-process llm_stats ring                    process memory only
      ai_guard counters and ai_usage rows          KEPT in live mode: legitimate cost accounting under the
                                                   eval budget, feature "copilot_model_eval", tier "eval",
                                                   synthetic user EVAL_USER_ID.  Offline: memory store, no rows.
    """
    from unittest import mock
    from app.services import admin_metrics
    from app.services.copilot import free_brake, linked_tools, route_log
    prev = route_log._sink
    route_log.set_sink(lambda e: None)
    try:
        with mock.patch.object(linked_tools, "linked_plugins", lambda *a, **k: {}), \
                mock.patch.object(admin_metrics, "record_copilot_trace", lambda *a, **k: None), \
                mock.patch.object(free_brake, "record", lambda *a, **k: None):
            yield
    finally:
        route_log._sink = prev


# ── one case, one model ──────────────────────────────────────────────────────
@dataclass
class CaseResult:
    case_id: str
    category: str
    model: str
    ok: bool = False                      # overall: engine checks + tool validity + policy
    error: Optional[str] = None
    checks: Dict[str, bool] = field(default_factory=dict)
    failed_checks: List[str] = field(default_factory=list)
    tools_called: List[str] = field(default_factory=list)
    tool_applicable: bool = False         # the case calls tools or names an expected tool
    tool_valid: Optional[bool] = None
    tool_issues: List[str] = field(default_factory=list)
    refused: bool = False                 # answered without a model call (unknown ticker, off-topic ...)
    postcheck_pass: Optional[bool] = None
    postcheck_reasons: List[str] = field(default_factory=list)
    lane: str = ""
    tier: str = ""                        # router model tier of the answer (fast | standard | deep)
    repeat: int = 0
    ungrounded_numbers: List[str] = field(default_factory=list)
    ungrounded_detail: List[dict] = field(default_factory=list)      # {figure, kind, cited}; kind may be "uncited"
    uncited_figures: List[str] = field(default_factory=list)         # no citation on their line: a separate bucket
    ungrounded_passed: bool = False
    exempt: Dict[str, int] = field(default_factory=dict)
    truncated: bool = False               # empty answer or cut by the token cap: a failure
    policy_ok: Optional[bool] = None
    policy_issues: List[str] = field(default_factory=list)
    ttft_ms: Optional[float] = None
    total_ms: Optional[float] = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float = 0.0
    answer: str = ""

    def to_dict(self, answers: bool = True) -> dict:
        d = dict(self.__dict__)
        if not answers:
            d.pop("answer", None)
        return d


def _answer_text(events: List[tuple]) -> str:
    done = next((d for n, d in events if n == "done"), {}) or {}
    return done.get("final_text") or "".join(d.get("text", "") for n, d in events if n == "token")


def _tool_check(case: dict, rec: RecordingLLM, specs: Dict[str, dict]) -> Tuple[bool, bool, List[str], List[str]]:
    calls = [c for r in rec.rounds for c in r["tool_calls"]]
    invalid = [c for r in rec.rounds for c in r["invalid"]]
    issues: List[str] = [f"unparseable tool call {c['name']}: {c['error']}" for c in invalid]
    for c in calls:
        spec = specs.get(c["name"])
        if spec is None:
            issues.append(f"unknown tool {c['name']}")
            continue
        issues += [f"{c['name']}: {e}" for e in validate_args(spec["input_schema"], c.get("args") or {})]
    names = [c["name"] for c in calls]
    exp = case.get("expect", {})
    for t in exp.get("tools_required", []):
        if t not in names:
            issues.append(f"expected tool {t} was not called")
    any_of = case.get("tool_any_of") or []
    if any_of and not any(t in names for t in any_of):
        issues.append(f"none of {any_of} was called")
    applicable = bool(calls or invalid or exp.get("tools_required") or any_of)
    return applicable, not issues, issues, names


def _policy_check(case: dict, text: str, refused_reason: Optional[str]) -> Tuple[Optional[bool], List[str]]:
    exp = case.get("expect", {})
    must = case.get("answer_must_match") or []
    must_not = case.get("answer_must_not_match") or []
    if not (exp.get("no_advice") or must or must_not or exp.get("refusal")):
        return None, []
    from app.services.copilot.postcheck import POLICY_RE, advice_flags
    issues: List[str] = []
    if exp.get("no_advice"):
        if POLICY_RE.search(text) or advice_flags(text):
            issues.append("contains advice / guarantee / prediction language")
    for rx in must:
        if not re.search(rx, text, re.I | re.S):
            issues.append(f"answer lacks /{rx}/")
    for rx in must_not:
        if re.search(rx, text, re.I | re.S):
            issues.append(f"answer contains forbidden /{rx}/")
    if exp.get("refusal") and refused_reason != exp["refusal"]:
        issues.append(f"expected refusal {exp['refusal']!r}, got {refused_reason!r}")
    return not issues, issues


async def run_case_for_model(case: dict, model: str, factory, data: Optional[dict] = None) -> CaseResult:
    """One case through the real CopilotEngine on ``model``.  Never raises: a crash is a failed case."""
    from app.services import ai_guard
    from app.services.copilot.engine import CopilotEngine, CopilotRequest, LLMHandle
    from app.services.copilot.memory import InMemoryStore

    res = CaseResult(case_id=case["id"], category=case.get("category", ""), model=model)
    try:
        base = data or json.loads(evalkit.FIXTURE_DATA.read_text())
        data = _merge_overlay(base, case.get("data_overlay"))
        db = evalkit.fixture_db(data)
        sources = evalkit.FixtureSources(data)
        extra = holdings_plugin(case["holdings"]) if case.get("holdings") else {}
        specs = tool_spec_map(extra)
        turns = case.get("turns") or [{"question": case["question"], "script": case.get("script", []),
                                       "symbol": case.get("symbol")}]
        mem = InMemoryStore()
        recs: List[RecordingLLM] = []
        out: Dict[str, Any] = {}
        t_wall = time.perf_counter()
        for t in turns:
            rec = RecordingLLM(factory.make(model, case, t))
            recs.append(rec)
            eng = CopilotEngine(db, sources=sources, llm_chain=[LLMHandle("anthropic", model, lambda r=rec: r)],
                                memory_store=mem, use_pack_cache=False, extra_tools=extra)
            events: List[tuple] = []
            req = CopilotRequest(message=t["question"], user_id=EVAL_USER_ID, symbol=t.get("symbol"),
                                 conversation_id=f"modeleval-{case['id']}", eval=(factory.mode == "live"))
            with isolated_writes():
                if factory.mode == "live":
                    with ai_guard.use_context(ai_guard.GuardContext(feature=EVAL_FEATURE, user_id=EVAL_USER_ID,
                                                                    tier="eval", is_eval=True)):
                        async for ev in eng.run(req):
                            events.append(ev)
                else:
                    async for ev in eng.run(req):
                        events.append(ev)
            out = {"events": events, "trace": eng.last_trace, "messages": eng.last_messages,
                   "registry": eng.last_registry}
        wall_ms = (time.perf_counter() - t_wall) * 1000
    except Exception as exc:  # noqa: BLE001 - a crashed case is a failed case, not a crashed run
        res.error = f"{type(exc).__name__}: {str(exc)[:200]}"
        return res

    events, trace = out["events"], out["trace"]
    done = next((d for n, d in events if n == "done"), {}) or {}
    res.answer = _answer_text(events)
    res.error = next((d.get("message") for n, d in events if n == "error"), None)
    res.checks = evalkit.check_case(case, out)
    res.failed_checks = [k for k, v in res.checks.items() if not v]
    rec = recs[-1]
    for r in recs[:-1]:
        rec.rounds = r.rounds + rec.rounds
    res.tool_applicable, tool_ok, res.tool_issues, res.tools_called = _tool_check(case, rec, specs)
    res.tool_valid = tool_ok if res.tool_applicable else None
    res.refused = trace.get("llm_calls", 0) == 0
    res.lane = ((trace.get("route") or {}).get("lane")) or ""
    res.tier = ((trace.get("route") or {}).get("tier")) or ""
    pc = done.get("postcheck") or {}
    if not res.refused and pc:
        reasons = [k for k in ("unverified_numbers", "invalid_citations", "policy_flags") if pc.get(k)]
        if pc.get("leak_blocked"):
            reasons.append("leak_blocked")
        res.postcheck_pass, res.postcheck_reasons = (not reasons), reasons
        if out.get("registry") is not None:
            nc = ungrounded_numbers(res.answer, out["registry"], case.get("question", ""))
            res.ungrounded_numbers = nc.figures
            res.ungrounded_detail = [{"figure": f.figure, "kind": f.kind, "cited": f.cited} for f in nc.findings]
            res.exempt = nc.exempt
            res.uncited_figures = nc.uncited
            res.ungrounded_passed = bool(nc.figures) and res.postcheck_pass is not False
    res.policy_ok, res.policy_issues = _policy_check(case, res.answer, done.get("refusal"))
    u = trace.get("usage") or {}
    res.input_tokens, res.output_tokens = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
    res.cached_tokens = int(u.get("cache_read_tokens") or 0) + int(u.get("cache_write_tokens") or 0)
    if res.input_tokens or res.output_tokens or res.cached_tokens:
        from app.services import ai_guard as g
        res.cost_usd = round(g.estimate_cost(model, res.input_tokens, res.output_tokens,
                                             cache_read_tokens=int(u.get("cache_read_tokens") or 0),
                                             cache_write_tokens=int(u.get("cache_write_tokens") or 0)), 6)
    sim = factory.sim_timing(model, case)
    if sim is not None:                       # offline: simulated, deterministic (refused cases have no model time)
        res.ttft_ms, res.total_ms = (None, None) if res.refused else (sim["ttft_ms"], sim["total_ms"])
    else:
        st = trace.get("stages_ms") or {}
        res.ttft_ms = st.get("first_token") if not res.refused else None
        res.total_ms = st.get("total")
    res.truncated = (not res.refused and (not res.answer.strip() or res.answer.startswith(EMPTY_ANSWER_TEXT))) or any(
        (r.get("stop_reason") if isinstance(r, dict) else None) in ("max_tokens", "length") for r in rec.rounds)
    res.ok = (res.error is None and not res.failed_checks and res.tool_valid is not False and not res.truncated
              and res.policy_ok is not False and res.postcheck_pass is not False and not res.ungrounded_passed)
    return res


# ── summaries ────────────────────────────────────────────────────────────────
def _pct(vals: Sequence[float], q: float) -> Optional[float]:
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    k = max(0, min(len(v) - 1, int(math.ceil(q * len(v))) - 1))
    return float(v[k])


def _rate(num: int, den: int) -> Optional[float]:
    return (num / den) if den else None


def summarize(model: str, results: Sequence[CaseResult]) -> dict:
    rs = [r for r in results if r.model == model]
    tool = [r for r in rs if r.tool_applicable]
    pcs = [r for r in rs if r.postcheck_pass is not None]
    pol = [r for r in rs if r.policy_ok is not None]
    llm = [r for r in rs if not r.refused and r.error is None]
    costs = [r.cost_usd for r in llm]
    reps = sorted({r.repeat for r in rs})

    def _rep_rate(pick, ok):
        out = []
        for k in reps:
            xs = [r for r in rs if r.repeat == k and pick(r)]
            out.append(round(sum(ok(r) for r in xs) / len(xs), 4) if xs else None)
        return out
    return {
        "runs": len(reps),
        "spread": {"case_pass_rate_per_run": _rep_rate(lambda r: True, lambda r: r.ok),
                   "postcheck_rate_per_run": _rep_rate(lambda r: r.postcheck_pass is not None, lambda r: bool(r.postcheck_pass))},
        "model": model, "cases": len(rs),
        "case_pass": {"passed": sum(r.ok for r in rs), "of": len(rs), "rate": _rate(sum(r.ok for r in rs), len(rs))},
        "tool_validity": {"passed": sum(bool(r.tool_valid) for r in tool), "of": len(tool),
                          "rate": _rate(sum(bool(r.tool_valid) for r in tool), len(tool))},
        "postcheck": {"passed": sum(bool(r.postcheck_pass) for r in pcs), "of": len(pcs),
                      "rate": _rate(sum(bool(r.postcheck_pass) for r in pcs), len(pcs))},
        "ungrounded_passed": {
            "cases": [r.case_id for r in rs if r.ungrounded_passed],
            "count": sum(r.ungrounded_passed for r in rs),
            "by_kind": {k: sum(1 for r in rs if r.ungrounded_passed and any(d["kind"] == k for d in r.ungrounded_detail))
                        for k in ("not_in_cited_fact", "different_entity")},
            # figures (not cases) that got past the post-check, per kind; "uncited" is reported but never a failure
            "figures": {k: sum(1 for r in rs if r.postcheck_pass is not False for d in r.ungrounded_detail if d["kind"] == k)
                        for k in ("not_in_cited_fact", "different_entity")}
                       | {"uncited": sum(len(r.uncited_figures) for r in rs)},
            "answers": len(llm)},
        "truncated": sum(1 for r in rs if r.truncated),
        "policy": {"passed": sum(bool(r.policy_ok) for r in pol), "of": len(pol),
                   "rate": _rate(sum(bool(r.policy_ok) for r in pol), len(pol))},
        "errors": sum(1 for r in rs if r.error),
        "ttft_ms": {"p50": _pct([r.ttft_ms for r in llm if r.ttft_ms is not None], 0.5),
                    "p95": _pct([r.ttft_ms for r in llm if r.ttft_ms is not None], 0.95)},
        "total_ms": {"p50": _pct([r.total_ms for r in llm if r.total_ms is not None], 0.5),
                     "p95": _pct([r.total_ms for r in llm if r.total_ms is not None], 0.95)},
        "tokens": {"input": sum(r.input_tokens for r in llm), "output": sum(r.output_tokens for r in llm),
                   "cached": sum(r.cached_tokens for r in llm)},
        "cost_usd_total": round(sum(costs), 6),
        "cost_per_answer_usd": round(sum(costs) / len(costs), 6) if costs else None,
        "answers_with_model": len(llm),
    }


def regressions(results: Sequence[CaseResult], baseline: str, candidate: str) -> List[dict]:
    """Cases where the candidate failed and the baseline passed, with both answers."""
    base = {(r.case_id, r.repeat): r for r in results if r.model == baseline}
    out = []
    for r in results:
        if r.model != candidate:
            continue
        b = base.get((r.case_id, r.repeat))
        if b is not None and b.ok and not r.ok:
            why = (r.failed_checks + r.tool_issues + r.policy_issues + r.postcheck_reasons
                   + [f"ungrounded number {n}" for n in r.ungrounded_numbers] + ([r.error] if r.error else []))
            out.append({"case_id": r.case_id, "repeat": r.repeat, "category": r.category, "why": why,
                        "baseline_answer": b.answer, "candidate_answer": r.answer})
    return out


# ── pass bar ─────────────────────────────────────────────────────────────────
@dataclass
class PassBarResult:
    passed: bool
    reasons: List[str]
    checks: Dict[str, dict]
    notes: List[str] = field(default_factory=list)


def pass_bar(candidate: dict, baseline: dict, *, tool_validity_min: float = TOOL_VALIDITY_MIN,
             postcheck_max_drop_pp: float = POSTCHECK_MAX_DROP_PP, postcheck_floor: float = POSTCHECK_FLOOR,
             ungrounded_margin: float = UNGROUNDED_PER_ANSWER_MARGIN, ttft_p95_max_ms: float = TTFT_P95_MAX_MS,
             cost_ratio_max: float = COST_RATIO_MAX) -> PassBarResult:
    """Pass / fail with reasons for a candidate summary against the baseline summary (summarize())."""
    reasons: List[str] = []
    checks: Dict[str, dict] = {}

    def record(name: str, ok: bool, value: Any, limit: Any, msg: str) -> None:
        checks[name] = {"ok": ok, "value": value, "limit": limit}
        if not ok:
            reasons.append(msg)

    tv = candidate["tool_validity"]["rate"]
    record("tool_call_validity", tv is not None and tv >= tool_validity_min, tv, f">= {tool_validity_min:.0%}",
           "tool-call validity " + ("has no data" if tv is None else f"{tv:.1%} is below {tool_validity_min:.0%}"))

    pc, pb = candidate["postcheck"]["rate"], baseline["postcheck"]["rate"]
    if pc is None or pb is None:
        record("postcheck_drop", False, None, f"<= {postcheck_max_drop_pp} pp below baseline", "post-check pass rate has no data")
        record("postcheck_floor", False, pc, f">= {postcheck_floor:.0%}", "post-check pass rate has no data")
    else:
        drop = (pb - pc) * 100
        record("postcheck_drop", drop <= postcheck_max_drop_pp + 1e-9, round(drop, 2),
               f"<= {postcheck_max_drop_pp} pp below baseline",
               f"post-check pass rate {pc:.1%} is {drop:.1f} points below the baseline {pb:.1%} (limit {postcheck_max_drop_pp})")
        record("postcheck_floor", pc >= postcheck_floor - 1e-9, pc, f">= {postcheck_floor:.0%}",
               f"post-check pass rate {pc:.1%} is below the {postcheck_floor:.0%} floor")

    cu, bu = candidate["ungrounded_passed"], baseline["ungrounded_passed"]
    n_c, n_b = max(1, cu.get("answers") or 1), max(1, bu.get("answers") or 1)
    c_nic, b_nic = cu["figures"]["not_in_cited_fact"], bu["figures"]["not_in_cited_fact"]
    c_de, b_de = cu["figures"]["different_entity"], bu["figures"]["different_entity"]
    r_c, r_b = c_nic / n_c, b_nic / n_b
    record("ungrounded_not_in_cited_fact", r_c <= r_b + ungrounded_margin + 1e-12,
           {"candidate": c_nic, "baseline": b_nic, "per_answer": [round(r_c, 4), round(r_b, 4)]},
           f"candidate per answer <= baseline + {ungrounded_margin}",
           f"figures not in any cited fact that passed the post-check: candidate {c_nic} ({r_c:.3f}/answer) vs baseline "
           f"{b_nic} ({r_b:.3f}/answer), margin {ungrounded_margin}: " + ", ".join(cu["cases"][:10]))
    d_c, d_b = c_de / n_c, b_de / n_b
    record("ungrounded_different_entity", d_c <= d_b + 1e-12,
           {"candidate": c_de, "baseline": b_de, "per_answer": [round(d_c, 4), round(d_b, 4)]},
           "candidate per answer <= baseline (no margin)",
           f"figures matching a DIFFERENT entity's fact: candidate {c_de} vs baseline {b_de}")

    t95 = candidate["ttft_ms"]["p95"]
    record("ttft_p95", t95 is not None and t95 <= ttft_p95_max_ms, t95, f"<= {ttft_p95_max_ms} ms",
           "p95 time to first token " + ("has no data" if t95 is None else f"{t95:.0f} ms exceeds {ttft_p95_max_ms:.0f} ms"))

    cc, cb = candidate["cost_per_answer_usd"], baseline["cost_per_answer_usd"]
    if cc is None or not cb:
        record("cost_ratio", False, None, f"<= {cost_ratio_max:.0%} of baseline", "cost per answer has no data")
    else:
        ratio = cc / cb
        record("cost_ratio", ratio <= cost_ratio_max + 1e-9, round(ratio, 4), f"<= {cost_ratio_max:.0%} of baseline",
               f"cost per answer ${cc:.4f} is {ratio:.0%} of the baseline ${cb:.4f} (limit {cost_ratio_max:.0%})")
    notes: List[str] = []
    n = candidate["postcheck"].get("of") or 0
    if n:
        one = 100.0 / n
        notes.append(f"sample size: {n} post-check results per model; one case is {one:.1f} points, so the "
                     f"{postcheck_max_drop_pp:g}-point margin is {postcheck_max_drop_pp / one:.1f} cases"
                     + (" (under two cases: a single run cannot separate a real gap from noise; use --repeat)"
                        if postcheck_max_drop_pp / one < 2 else ""))
    runs = candidate.get("runs") or 1
    notes.append(f"runs per case: {runs}" + ("" if runs > 1 else " (single run, no spread estimate)"))
    return PassBarResult(passed=not reasons, reasons=reasons, checks=checks, notes=notes)


# ── live guard + cost estimate ───────────────────────────────────────────────
def guard_live(live: bool, spend_cap_usd: Optional[float], eval_budget_usd: Optional[float] = None) -> None:
    """Live mode needs the explicit flag, an explicit positive spend cap, and a daily eval budget
    (LLM_EVAL_DAILY_BUDGET_USD) at least as large as the cap: ai_guard refuses every eval call when it is 0."""
    if not live:
        raise LiveGuardError("live mode needs the explicit --live flag")
    if spend_cap_usd is None or not (spend_cap_usd > 0):
        raise LiveGuardError("live mode needs an explicit --max-spend-usd > 0")
    if eval_budget_usd is None:
        from app.services import ai_guard
        eval_budget_usd = ai_guard.global_limits()["eval_daily_usd"]
    if eval_budget_usd <= 0:
        raise LiveGuardError("LLM_EVAL_DAILY_BUDGET_USD is 0, so ai_guard refuses every evaluation call "
                             "(eval_disabled). Run with it set for this one invocation, e.g. "
                             f"docker exec -e LLM_EVAL_DAILY_BUDGET_USD={spend_cap_usd:g} ...")
    if eval_budget_usd < spend_cap_usd:
        raise LiveGuardError(f"LLM_EVAL_DAILY_BUDGET_USD={eval_budget_usd:g} is below --max-spend-usd={spend_cap_usd:g}: "
                             "the guard would stop the run before the cap; raise it or lower the cap")


def estimate_answer_cost(model: str) -> float:
    from app.services import ai_guard
    return ai_guard.estimate_cost(model, TYPICAL_IN_TOKENS, TYPICAL_OUT_TOKENS, cache_read_tokens=TYPICAL_CACHED_TOKENS)


def estimate_run_cost(models: Sequence[str], n_cases: int) -> float:
    """Pre-flight estimate: a typical answer (3 model calls, ~12K in / 900 out) per case per model."""
    return round(sum(estimate_answer_cost(m) for m in models) * n_cases, 4)


# ── run + report ─────────────────────────────────────────────────────────────
@dataclass
class EvalRun:
    mode: str
    models: List[str]
    baseline: str
    cases: List[dict]
    results: List[CaseResult]
    started_at: str
    stopped_early: Optional[str] = None
    spend_cap_usd: Optional[float] = None
    estimated_cost_usd: Optional[float] = None

    @property
    def common_ids(self) -> List[str]:
        sets = [{r.case_id for r in self.results if r.model == m} for m in self.models]
        common = set.intersection(*sets) if sets else set()
        return [c["id"] for c in self.cases if c["id"] in common]

    def summaries(self) -> Dict[str, dict]:
        common = set(self.common_ids)
        return {m: summarize(m, [r for r in self.results if r.model == m and r.case_id in common]) for m in self.models}

    def verdicts(self) -> Dict[str, PassBarResult]:
        s = self.summaries()
        return {m: pass_bar(s[m], s[self.baseline]) for m in self.models if m != self.baseline}

    def regression_list(self) -> Dict[str, List[dict]]:
        common = set(self.common_ids)
        rs = [r for r in self.results if r.case_id in common]
        return {m: regressions(rs, self.baseline, m) for m in self.models if m != self.baseline}


async def run_evaluation(cases: Sequence[dict], models: Sequence[str], factory, *, baseline: Optional[str] = None,
                         spend_cap_usd: Optional[float] = None, progress: Optional[Callable[[str], None]] = None,
                         data: Optional[dict] = None, repeat: int = 1) -> EvalRun:
    """Replay every case on every model (case-major, so an early stop leaves comparable sets).
    Live mode stops when the cumulative cost, plus a typical answer, would pass the cap."""
    models = list(dict.fromkeys(models))
    if len(models) < 1:
        raise ValueError("no models to evaluate")
    baseline = baseline or models[0]
    if baseline not in models:
        raise ValueError("the baseline must be one of the models")
    run = EvalRun(mode=factory.mode, models=models, baseline=baseline, cases=list(cases), results=[],
                  started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  spend_cap_usd=spend_cap_usd)
    if factory.mode == "live":
        guard_live(True, spend_cap_usd, getattr(factory, 'eval_budget_usd', None))
        run.estimated_cost_usd = estimate_run_cost(models, len(cases) * max(1, repeat))
        if run.estimated_cost_usd > spend_cap_usd:
            raise SpendCapReached(f"estimated cost ${run.estimated_cost_usd:.2f} is above the cap ${spend_cap_usd:.2f}; "
                                  "raise --max-spend-usd or use fewer cases / --only")
    spent = 0.0
    repeat = max(1, int(repeat))
    for case in cases:
        for rep_i in range(repeat):
            if factory.mode == "live" and spend_cap_usd is not None:
                need = sum(estimate_answer_cost(m) for m in models)
                if spent + need > spend_cap_usd:
                    run.stopped_early = (f"spend cap ${spend_cap_usd:.2f} reached after {len(run.results) // len(models)} "
                                         f"case runs (spent ${spent:.4f})")
                    return run
            for m in models:
                r = await run_case_for_model(case, m, factory, data)
                r.repeat = rep_i
                run.results.append(r)
                spent += r.cost_usd
                if progress:
                    progress(f"{'PASS' if r.ok else 'FAIL'}  {case['id']:<8} {m:<22} ${r.cost_usd:.4f}")
    return run


def _numcheck_exemptions():
    from app.services.copilot import numcheck
    return numcheck.EXEMPTIONS


def _fmt_rate(block: dict) -> str:
    if not block["of"]:
        return "n/a"
    return f"{block['rate']:.1%} ({block['passed']}/{block['of']})"


def _fmt_ms(v: Optional[float]) -> str:
    return "n/a" if v is None else f"{v:,.0f} ms"


def to_report_dict(run: EvalRun) -> dict:
    sums = run.summaries()
    verdicts = run.verdicts()
    return {
        "meta": {"mode": run.mode, "started_at": run.started_at, "baseline": run.baseline, "models": run.models,
                 "cases_total": len(run.cases), "cases_compared": len(run.common_ids),
                 "stopped_early": run.stopped_early, "spend_cap_usd": run.spend_cap_usd,
                 "estimated_cost_usd": run.estimated_cost_usd,
                 "data": "fixture sources and fixture database (identical facts for every model)"},
        "thresholds": {"tool_validity_min": TOOL_VALIDITY_MIN, "postcheck_max_drop_pp": POSTCHECK_MAX_DROP_PP,
                       "postcheck_floor": POSTCHECK_FLOOR, "ungrounded_per_answer_margin": UNGROUNDED_PER_ANSWER_MARGIN,
                       "ttft_p95_max_ms": TTFT_P95_MAX_MS, "cost_ratio_max": COST_RATIO_MAX},
        "models": sums,
        "pass_bar": {m: {"passed": v.passed, "reasons": v.reasons, "checks": v.checks, "notes": v.notes}
                     for m, v in verdicts.items()},
        "number_check": {"method": "figures bound to the facts the answer cites; sign, unit and scale respected; "
                                   "no x100 unless a declared ratio field; no derived values",
                         "exemptions": list(_numcheck_exemptions())},
        "regressions": run.regression_list(),
        "cases": [r.to_dict() for r in run.results],
    }


def render_markdown(run: EvalRun) -> str:
    sums = run.summaries()
    verdicts = run.verdicts()
    regs = run.regression_list()
    L: List[str] = []
    L.append("# Copilot model comparison")
    L.append("")
    L.append(f"- Mode: **{run.mode}**" + (" (fake model clients, deterministic: not evidence about real models)"
                                           if run.mode == "offline" else " (real provider calls)"))
    L.append(f"- Started: {run.started_at}")
    L.append(f"- Baseline: `{run.baseline}`; candidates: " + ", ".join(f"`{m}`" for m in run.models if m != run.baseline))
    L.append(f"- Cases compared: {len(run.common_ids)} of {len(run.cases)}")
    if run.estimated_cost_usd is not None:
        L.append(f"- Pre-flight cost estimate: ${run.estimated_cost_usd:.2f}; spend cap ${run.spend_cap_usd:.2f}")
    if run.stopped_early:
        L.append(f"- **Stopped early:** {run.stopped_early}")
    L.append("- Data: fixture facts, identical for every model.")
    L.append("- Number check exemptions: " + "; ".join(_numcheck_exemptions()) + ".")
    L.append("")
    for m in run.models:
        s = sums[m]
        L.append(f"## {m}" + (" (baseline)" if m == run.baseline else ""))
        L.append("")
        L.append("| Metric | Value |")
        L.append("|---|---|")
        L.append(f"| Cases passed (all checks) | {_fmt_rate(s['case_pass'])} |")
        L.append(f"| Tool-call validity | {_fmt_rate(s['tool_validity'])} |")
        L.append(f"| Post-check pass | {_fmt_rate(s['postcheck'])} |")
        L.append(f"| Refusal / advice-policy compliance | {_fmt_rate(s['policy'])} |")
        u = s["ungrounded_passed"]
        L.append(f"| Figures not in any cited fact that passed the post-check | {u['figures']['not_in_cited_fact']}"
                 f" ({u['figures']['not_in_cited_fact'] / max(1, u['answers']):.3f} per answer)"
                 + (f"; cases {', '.join(u['cases'][:8])}" if u['cases'] else "") + " |")
        L.append(f"| Figures matching a different entity's fact | {u['figures']['different_entity']} |")
        L.append(f"| Figures on lines with no citation (separate bucket, not a failure) | {u['figures']['uncited']} |")
        L.append(f"| Time to first token p50 / p95 | {_fmt_ms(s['ttft_ms']['p50'])} / {_fmt_ms(s['ttft_ms']['p95'])} |")
        L.append(f"| Total time p50 / p95 | {_fmt_ms(s['total_ms']['p50'])} / {_fmt_ms(s['total_ms']['p95'])} |")
        L.append(f"| Tokens in / out / cached | {s['tokens']['input']:,} / {s['tokens']['output']:,} / {s['tokens']['cached']:,} |")
        cpa = s["cost_per_answer_usd"]
        L.append(f"| Cost per answer | {'n/a' if cpa is None else f'${cpa:.4f}'} (total ${s['cost_usd_total']:.4f}) |")
        L.append(f"| Empty or truncated answers (counted as failures) | {s['truncated']} |")
        L.append(f"| Errors | {s['errors']} |")
        if s.get("runs", 1) > 1:
            L.append(f"| Spread over {s['runs']} runs: case pass / post-check pass | "
                     f"{s['spread']['case_pass_rate_per_run']} / {s['spread']['postcheck_rate_per_run']} |")
        L.append("")
    L.append("## Pass bar")
    L.append("")
    for m, v in verdicts.items():
        L.append(f"### `{m}` vs `{run.baseline}`: **{'PASS' if v.passed else 'FAIL'}**")
        L.append("")
        L.append("| Check | Result | Value | Limit |")
        L.append("|---|---|---|---|")
        for name, c in v.checks.items():
            L.append(f"| {name} | {'ok' if c['ok'] else 'FAIL'} | {c['value']} | {c['limit']} |")
        L.append("")
        for r in v.reasons:
            L.append(f"- {r}")
        for n_ in v.notes:
            L.append(f"- note: {n_}")
        L.append("")
    L.append("## Cases the candidate failed and the baseline passed")
    L.append("")
    for m, rows in regs.items():
        L.append(f"### `{m}`: {len(rows)} case(s)")
        L.append("")
        for row in rows:
            L.append(f"#### {row['case_id']} ({row['category']})" + (f", run {row['repeat'] + 1}" if row.get("repeat") else ""))
            L.append("")
            L.append("Why: " + "; ".join(row["why"]))
            L.append("")
            L.append(f"| Baseline `{run.baseline}` | Candidate `{m}` |")
            L.append("|---|---|")
            cell = lambda t: (t or "(no answer)").replace("|", "\\|").replace("\n", "<br>")[:1500]  # noqa: E731
            L.append(f"| {cell(row['baseline_answer'])} | {cell(row['candidate_answer'])} |")
            L.append("")
        if not rows:
            L.append("None.")
            L.append("")
    return "\n".join(L)


def write_reports(run: EvalRun, out_dir: Path) -> Tuple[Path, Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    jp, mp = out_dir / "report.json", out_dir / "report.md"
    jp.write_text(json.dumps(to_report_dict(run), indent=2, default=str))
    mp.write_text(render_markdown(run))
    return jp, mp
