"""The LLM provider layer's public calls: complete / acomplete / stream.

    from app.services import llm
    r = llm.complete(feature="news_notes", tier="fast", system=SYSTEM, prompt=text, max_tokens=300)
    if r.ok: use(r.text)            # r.usage, r.cost_usd, r.model, r.provider, r.latency_ms
    else:    show(llm.UNAVAILABLE_MESSAGE)

Fallback order for one call (each step skipped while its circuit breaker is open):
  1. the tier's Bedrock models in order, each as its geographic profile
     (``us.``) and then, with LLM_BEDROCK_GLOBAL_FALLBACK on, the same model's
     ``global.`` profile;
  2. with LLM_TIER_FALLBACK on, the next smaller tier's Bedrock models
     (deep -> standard -> fast);
  3. with an ANTHROPIC_API_KEY and LLM_ANTHROPIC_FALLBACK on, the direct
     Anthropic API (the tier's LLM_ANTHROPIC_<TIER>_MODEL);
  4. an ``ok=False`` result carrying UNAVAILABLE_MESSAGE (or LLMUnavailable
     when ``raise_on_unavailable``).

Retries: only throttling / timeouts / 5xx, at most LLM_MAX_RETRIES per model,
full-jitter exponential backoff, never past the call's deadline
(LLM_DEADLINE_S, or ``deadline_s``).  A request with an invalid shape is not
retried on other Bedrock models (it would fail the same way).

Every attempt is reserved and reconciled through ai_guard (global, provider,
system / user and per-feature budgets; real input / output / cache tokens)
and logged as one structured line without prompt text or user data.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from app.services.llm import anthropic_direct, bedrock, budget, health
from app.services.llm.breaker import breaker

logger = logging.getLogger("llm")

UNAVAILABLE_MESSAGE = "AI is temporarily unavailable. Please try again in a few minutes."
TIERS = ("fast", "standard", "deep")
_SMALLER = {"deep": "standard", "standard": "fast", "fast": None}


class LLMUnavailable(RuntimeError):
    """No provider could answer (raised only with raise_on_unavailable=True)."""

    def __init__(self, kind: str) -> None:
        super().__init__(UNAVAILABLE_MESSAGE)
        self.kind = kind


@dataclass(frozen=True)
class Candidate:
    provider: str   # bedrock | anthropic
    model: str
    tier: str


@dataclass
class LLMResult:
    ok: bool
    text: str = ""
    provider: Optional[str] = None
    model: Optional[str] = None
    tier: Optional[str] = None
    stop_reason: str = ""
    usage: Dict[str, int] = field(default_factory=dict)
    cost_usd: float = 0.0
    latency_ms: int = 0
    attempts: List[Tuple[str, str]] = field(default_factory=list)   # (model, outcome)
    error_kind: Optional[str] = None
    message: str = ""

    @property
    def degraded(self) -> bool:
        """Served, but not by the tier's first choice."""
        return self.ok and len(self.attempts) > 1

    @property
    def refused(self) -> bool:
        return self.stop_reason in ("refusal", "content_filtered", "guardrail_intervened")


# ── planning ────────────────────────────────────────────────────────────────

def plan(tier: str, settings=None) -> List[Candidate]:
    """Ordered candidates for ``tier`` under the current settings and credentials."""
    from app.config import llm_settings
    s = settings or llm_settings()
    tier = tier if tier in TIERS else "fast"
    out: List[Candidate] = []
    if s.bedrock_enabled and bedrock.credentials_available():
        t: Optional[str] = tier
        while t:
            for mid in s.tier_models.get(t, ()):
                out.append(Candidate("bedrock", mid, t))
                g = bedrock.global_variant(mid) if s.global_fallback else None
                if g:
                    out.append(Candidate("bedrock", g, t))
            t = _SMALLER[t] if s.tier_fallback else None
    if s.anthropic_fallback and anthropic_direct.configured():
        out.append(Candidate("anthropic", s.anthropic_models.get(tier) or s.anthropic_models["fast"], tier))
    seen, uniq = set(), []
    for c in out:
        if (c.provider, c.model) not in seen:
            seen.add((c.provider, c.model))
            uniq.append(c)
    return uniq


# ── guard / logging ─────────────────────────────────────────────────────────

def _guard_ctx(feature: str, ctx):
    from app.services import ai_guard
    base = ctx or ai_guard.current_context()
    if base is None:
        return ai_guard.GuardContext(feature=feature, system=True, tier="system")
    c = base.snapshot()
    c.feature = feature
    return c



class _Spend:
    """ai_guard reservation + the feature's own daily budget hold, settled together."""

    def __init__(self, res, hold) -> None:
        self.res, self.hold = res, hold

    def commit(self, *args: Any, **kwargs: Any) -> float:
        cost = self.res.commit(*args, **kwargs)
        if self.hold:
            self.hold.settle(cost)
        return cost

    def release(self) -> None:
        self.res.release()
        if self.hold:
            self.hold.refund()


def _reserve(feature: str, cand: "Candidate", est_in: int, out_cap: int, gctx, s) -> _Spend:
    """Raises ai_guard.AIQuotaError when any budget or limit refuses the call."""
    from app.services import ai_guard
    hold = budget.hold(feature, ai_guard.estimate_cost(cand.model, est_in, out_cap), s)
    try:
        res = ai_guard.reserve(cand.provider, cand.model, est_input_tokens=est_in,
                               est_output_tokens=out_cap, ctx=gctx)
    except Exception:
        if hold:
            hold.refund()
        raise
    return _Spend(res, hold)


def _estimate_in(system: Optional[str], messages: Sequence[Dict[str, Any]]) -> int:
    from app.services import ai_guard
    chars = len(system or "")
    for m in messages:
        c = m.get("content")
        chars += len(c) if isinstance(c, str) else len(json.dumps(c, default=str))
    return ai_guard.estimate_tokens(chars)


def _log(feature: str, cand: Candidate, attempt: int, outcome: str, latency_ms: int,
         usage: Optional[bedrock.Usage] = None, cost: float = 0.0, error: Optional[str] = None,
         streamed: bool = False) -> None:
    rec = {"event": "llm_call", "feature": feature, "tier": cand.tier, "provider": cand.provider,
           "model": cand.model, "attempt": attempt, "outcome": outcome, "latency_ms": latency_ms,
           "stream": streamed}
    if usage is not None:
        rec.update(usage.as_dict())
    if cost:
        rec["cost_usd"] = round(cost, 6)
    if error:
        rec["error"] = error
    (logger.info if outcome == "ok" else logger.warning)(json.dumps(rec, sort_keys=True))
    health.record(cand.provider, cand.model, outcome, latency_ms)


def _breaker_update(cand: Candidate, kind: str, s) -> None:
    if kind in ("not_enabled", "quota_day"):
        breaker.record_failure(cand.model, "not_enabled", threshold=s.breaker_failures,
                               cooldown_s=s.breaker_cooldown_s, not_enabled_s=s.breaker_not_enabled_s)
    elif kind in bedrock.RETRYABLE:
        breaker.record_failure(cand.model, "transient", threshold=s.breaker_failures,
                               cooldown_s=s.breaker_cooldown_s, not_enabled_s=s.breaker_not_enabled_s)


def _backoff(attempt: int, s, remaining: float, sleep: Callable[[float], None]) -> bool:
    """Full-jitter exponential backoff; False when it would pass the deadline."""
    delay = random.uniform(0, min(s.backoff_max_s, s.backoff_base_s * (2 ** attempt)))
    if delay >= remaining - 1.0:
        return False
    if delay > 0:
        sleep(delay)
    return True


def _disabled(feature: str, s) -> bool:
    return feature.lower() in s.disabled_features or "*" in s.disabled_features


def _messages(prompt: Optional[str], messages: Optional[Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    if messages:
        return list(messages)
    return [{"role": "user", "content": prompt or ""}]


# ── complete ────────────────────────────────────────────────────────────────

def complete(
    *,
    feature: str,
    tier: str = "fast",
    prompt: Optional[str] = None,
    messages: Optional[Sequence[Dict[str, Any]]] = None,
    system: Optional[str] = None,
    max_tokens: int = 512,
    effort: Optional[str] = None,
    output_format: Optional[Dict[str, Any]] = None,
    cache_system: bool = True,
    cache_prefix: bool = False,
    deadline_s: Optional[float] = None,
    ctx=None,
    raise_on_unavailable: bool = False,
    _sleep: Callable[[float], None] = time.sleep,
    _clock: Callable[[], float] = time.monotonic,
) -> LLMResult:
    """One non-streaming completion with fallbacks (see module docstring).

    Raises ai_guard.AIQuotaError when a budget / user limit refuses the call
    (callers already handle it: 429 / 503), LLMUnavailable only with
    ``raise_on_unavailable``.  Never raises a raw provider error."""
    from app.config import llm_settings
    from app.services import ai_guard
    s = llm_settings()
    msgs = _messages(prompt, messages)
    if _disabled(feature, s):
        return _unavailable("disabled", [], raise_on_unavailable, tier)
    start = _clock()
    deadline = start + (deadline_s if deadline_s is not None else s.deadline_s)
    gctx = _guard_ctx(feature, ctx)
    est_in = _estimate_in(system, msgs)
    attempts: List[Tuple[str, str]] = []
    last_kind = "no_provider"
    skip_bedrock = False
    denied: set = set()   # base models the account cannot use: their other profiles fail the same way
    for cand in plan(tier, s):
        if cand.provider == "bedrock" and (skip_bedrock or bedrock.base_model(cand.model) in denied):
            continue
        if not breaker.allow(cand.model):
            attempts.append((cand.model, "skipped_open"))
            continue
        strip_cache = False
        for attempt in range(s.max_retries + 2):   # +1: one extra try without cache points
            remaining = deadline - _clock()
            bucket = bedrock.timeout_bucket(s.read_timeout_s, remaining)
            if bucket is None:
                attempts.append((cand.model, "deadline"))
                return _unavailable("deadline", attempts, raise_on_unavailable, tier)
            out_cap = bedrock.effective_max_tokens(cand.model, max_tokens, s.thinking_min_tokens)
            res = _reserve(feature, cand, est_in, out_cap, gctx, s)
            t0 = _clock()
            try:
                parsed = _call(cand, msgs, system, max_tokens, effort, output_format,
                               cache_system and not strip_cache, cache_prefix and not strip_cache, bucket, s)
            except Exception as exc:  # noqa: BLE001
                res.release()
                kind = (bedrock.classify(exc) if cand.provider == "bedrock" else anthropic_direct.classify(exc))
                ms = int((_clock() - t0) * 1000)
                _log(feature, cand, attempt, kind, ms, error=bedrock.safe_error(exc))
                attempts.append((cand.model, kind))
                last_kind = kind
                if kind == "cache_rejected" and not strip_cache:
                    strip_cache = True
                    continue
                _breaker_update(cand, kind, s)
                if kind == "not_enabled" and cand.provider == "bedrock":
                    denied.add(bedrock.base_model(cand.model))
                if kind == "bad_request" and cand.provider == "bedrock":
                    skip_bedrock = True
                    break
                if kind in bedrock.RETRYABLE and attempt - int(strip_cache) < s.max_retries \
                        and _backoff(attempt, s, deadline - _clock(), _sleep):
                    continue
                break
            ms = int((_clock() - t0) * 1000)
            u = parsed.usage
            if u:
                cost = res.commit(u.input_tokens, u.output_tokens, cache_read_tokens=u.cache_read_tokens,
                                  cache_write_tokens=u.cache_write_tokens)
            else:   # no usage reported: charge the estimate (never under-count)
                cost = res.commit(est_in, ai_guard.estimate_tokens(parsed.text) or 1)
            breaker.record_success(cand.model)
            _log(feature, cand, attempt, "ok", ms, usage=u, cost=cost)
            attempts.append((cand.model, "ok"))
            return LLMResult(ok=True, text=parsed.text, provider=cand.provider, model=cand.model, tier=cand.tier,
                             stop_reason=parsed.stop_reason, usage=u.as_dict(), cost_usd=cost,
                             latency_ms=int((_clock() - start) * 1000), attempts=attempts)
    return _unavailable(last_kind, attempts, raise_on_unavailable, tier)


def _call(cand: Candidate, msgs, system, max_tokens, effort, output_format, cache_system, cache_prefix,
          bucket: float, s) -> bedrock.Parsed:
    if cand.provider == "bedrock":
        req = bedrock.build_request(cand.model, messages=msgs, max_tokens=max_tokens, system=system,
                                    effort=effort, output_format=output_format, cache_system=cache_system,
                                    cache_prefix=cache_prefix, settings=s)
        return bedrock.parse_response(bedrock.runtime_client(bucket, s).converse(**req))
    params = anthropic_direct.build_params(cand.model, messages=msgs, max_tokens=max_tokens, system=system,
                                           effort=effort, output_format=output_format,
                                           cache_system=cache_system, settings=s)
    return anthropic_direct.call(params, bucket, s.connect_timeout_s)


def _unavailable(kind: str, attempts, raise_: bool, tier: str) -> LLMResult:
    if raise_:
        raise LLMUnavailable(kind)
    return LLMResult(ok=False, tier=tier, attempts=list(attempts), error_kind=kind, message=UNAVAILABLE_MESSAGE)


async def acomplete(**kwargs: Any) -> LLMResult:
    """Async wrapper: runs complete() in a worker thread and never waits past
    its deadline (+2 s grace).  The worker itself is bounded by the client
    timeouts, so an abandoned call cannot hang forever."""
    from app.config import llm_settings
    dl = kwargs.get("deadline_s") or llm_settings().deadline_s
    raise_ = kwargs.get("raise_on_unavailable", False)
    try:
        return await asyncio.wait_for(asyncio.to_thread(complete, **kwargs), timeout=dl + 2.0)
    except asyncio.TimeoutError:
        return _unavailable("deadline", [], raise_, kwargs.get("tier", "fast"))


# ── stream ──────────────────────────────────────────────────────────────────

class LLMStream:
    """Iterate for text deltas; ``.result`` (LLMResult) is set when iteration
    ends.  Falls back to the next candidate only before the first delta;
    after that a failure ends the stream with result.ok=False and
    error_kind set (the caller already showed partial text)."""

    def __init__(self, gen_factory: Callable[["LLMStream"], Iterator[str]]) -> None:
        self.result: Optional[LLMResult] = None
        self._gen = gen_factory(self)

    def __iter__(self) -> Iterator[str]:
        return self._gen


def stream(
    *,
    feature: str,
    tier: str = "standard",
    prompt: Optional[str] = None,
    messages: Optional[Sequence[Dict[str, Any]]] = None,
    system: Optional[str] = None,
    max_tokens: int = 1024,
    effort: Optional[str] = None,
    cache_system: bool = True,
    deadline_s: Optional[float] = None,
    ctx=None,
    _clock: Callable[[], float] = time.monotonic,
) -> LLMStream:
    """Streaming completion over ConverseStream (Bedrock candidates only; the
    direct-Anthropic fallback answers non-streamed and is yielded as one chunk)."""
    from app.config import llm_settings
    from app.services import ai_guard
    s = llm_settings()
    msgs = _messages(prompt, messages)

    def gen(holder: LLMStream) -> Iterator[str]:
        if _disabled(feature, s):
            holder.result = _unavailable("disabled", [], False, tier)
            return
        start = _clock()
        deadline = start + (deadline_s if deadline_s is not None else s.deadline_s)
        gctx = _guard_ctx(feature, ctx)
        est_in = _estimate_in(system, msgs)
        attempts: List[Tuple[str, str]] = []
        last_kind = "no_provider"
        denied: set = set()
        for cand in plan(tier, s):
            if cand.provider == "bedrock" and bedrock.base_model(cand.model) in denied:
                continue
            if not breaker.allow(cand.model):
                attempts.append((cand.model, "skipped_open"))
                continue
            if cand.provider == "anthropic":
                r = complete(feature=feature, tier=tier, messages=msgs, system=system, max_tokens=max_tokens,
                             effort=effort, cache_system=cache_system,
                             deadline_s=max(0.0, deadline - _clock()), ctx=ctx, _clock=_clock)
                if r.ok and r.provider == "anthropic":
                    if r.text:
                        yield r.text
                    r.attempts = attempts + r.attempts
                    holder.result = r
                    return
                attempts += r.attempts
                last_kind = r.error_kind or last_kind
                continue
            bucket = bedrock.timeout_bucket(s.read_timeout_s, deadline - _clock())
            if bucket is None:
                last_kind = "deadline"
                break
            out_cap = bedrock.effective_max_tokens(cand.model, max_tokens, s.thinking_min_tokens)
            res = _reserve(feature, cand, est_in, out_cap, gctx, s)
            t0 = _clock()
            chars = 0
            state: Dict[str, Any] = {}
            try:
                req = bedrock.build_request(cand.model, messages=msgs, max_tokens=max_tokens, system=system,
                                            effort=effort, cache_system=cache_system, settings=s)
                resp = bedrock.runtime_client(bucket, s).converse_stream(**req)
                events = resp["stream"]
                try:
                    for delta in bedrock.iter_stream(iter(events), state):
                        chars += len(delta)
                        yield delta
                        if _clock() > deadline:
                            state["stop_reason"] = "deadline"
                            break
                finally:
                    close = getattr(events, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception:  # noqa: BLE001
                            pass
            except GeneratorExit:
                # consumer stopped early (client disconnect): bill what was streamed
                res.commit(est_in, ai_guard.estimate_tokens(chars) or 1, status_="partial")
                raise
            except Exception as exc:  # noqa: BLE001
                kind = bedrock.classify(exc) if not isinstance(exc, bedrock.StreamEventError) else \
                    bedrock.classify(type("E", (Exception,), {})(exc.code))
                ms = int((_clock() - t0) * 1000)
                _log(feature, cand, 0, kind, ms, error=bedrock.safe_error(exc), streamed=True)
                attempts.append((cand.model, kind))
                last_kind = kind
                _breaker_update(cand, kind, s)
                if kind == "not_enabled":
                    denied.add(bedrock.base_model(cand.model))
                if chars:   # partial answer already shown: bill it, stop here
                    res.commit(est_in, ai_guard.estimate_tokens(chars), status_="partial")
                    holder.result = LLMResult(ok=False, provider="bedrock", model=cand.model, tier=cand.tier,
                                              attempts=attempts, error_kind=kind, message=UNAVAILABLE_MESSAGE,
                                              latency_ms=int((_clock() - start) * 1000))
                    return
                res.release()
                continue
            ms = int((_clock() - t0) * 1000)
            u = state.get("usage") or bedrock.Usage()
            if u:
                cost = res.commit(u.input_tokens, u.output_tokens, cache_read_tokens=u.cache_read_tokens,
                                  cache_write_tokens=u.cache_write_tokens)
            else:
                cost = res.commit(est_in, ai_guard.estimate_tokens(chars) or 1,
                                  status_="partial" if state.get("stop_reason") == "deadline" else "ok")
            breaker.record_success(cand.model)
            _log(feature, cand, 0, "ok", ms, usage=u, cost=cost, streamed=True)
            attempts.append((cand.model, "ok"))
            holder.result = LLMResult(ok=True, provider="bedrock", model=cand.model, tier=cand.tier,
                                      stop_reason=str(state.get("stop_reason") or ""), usage=u.as_dict(),
                                      cost_usd=cost, latency_ms=int((_clock() - start) * 1000), attempts=attempts)
            return
        holder.result = _unavailable(last_kind, attempts, False, tier)

    return LLMStream(gen)
