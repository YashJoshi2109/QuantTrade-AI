"""The LLM provider layer's public calls: complete / acomplete / stream.

    from app.services import llm
    r = llm.complete(feature="news_notes", tier="fast", system=SYSTEM, prompt=text, max_tokens=300)
    if r.ok: use(r.text)            # r.usage, r.cost_usd, r.model, r.provider, r.latency_ms
    else:    show(llm.UNAVAILABLE_MESSAGE)

Fallback order for one call (each step skipped while its circuit breaker is open):
  0. Bedrock is used only with LLM_BEDROCK_ENABLED=1 (default off: each feature
     keeps the provider path it had before this layer);
  1. the tier's Bedrock models in order, each as its geographic profile
     (``us.``) and then, with LLM_BEDROCK_GLOBAL_FALLBACK on, the same model's
     ``global.`` profile;
  2. with LLM_TIER_FALLBACK on, the next smaller tier's Bedrock models
     (deep -> standard -> fast);
  3. with an ANTHROPIC_API_KEY and LLM_ANTHROPIC_FALLBACK on, the direct
     Anthropic API (the tier's LLM_ANTHROPIC_<TIER>_MODEL);
  4. an ``ok=False`` result carrying UNAVAILABLE_MESSAGE (or LLMUnavailable
     when ``raise_on_unavailable``).

Retries: only throttling / 5xx (a timeout moves on: the slow call may still bill), at most LLM_MAX_RETRIES per model,
full-jitter exponential backoff, never past the call's deadline
(LLM_DEADLINE_S, or ``deadline_s``).  A request with an invalid shape is not
retried on other Bedrock models (it would fail the same way).

Every attempt is reserved and reconciled through ai_guard (global, provider,
system / user and per-feature budgets; real input / output / cache tokens)
and logged as one structured line without prompt text or user data.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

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
    """Record a failure.  A denied / out-of-quota base model also opens its sibling
    us. / global. profiles (the account-level cause is the same for all of them).

    Direct Anthropic had no breaker before this layer: with Bedrock off it gets none;
    with Bedrock on it only gets a short cooldown after consecutive failures."""
    if cand.provider == "anthropic":
        if s.bedrock_enabled and kind not in ("bad_request", "cache_rejected"):
            breaker.record_failure(cand.model, "transient", threshold=3, cooldown_s=60.0,
                                   not_enabled_s=60.0, escalate=False)
        return
    if kind in ("not_enabled", "quota_day"):
        models = [cand.model]
        if cand.provider == "bedrock":
            base = bedrock.base_model(cand.model)
            models += [p + base for p in ("us.", "global.") if p + base != cand.model]
        for m in models:
            breaker.record_failure(m, "not_enabled", threshold=s.breaker_failures,
                                   cooldown_s=s.breaker_cooldown_s, not_enabled_s=s.breaker_not_enabled_s)
    elif kind in bedrock.RETRYABLE or kind == "timeout":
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

# Default per-call deadlines (seconds) for user-facing features: a hung provider must not
# hold a request thread for the global 45 s.  LLM_DEADLINE_S still caps them from above.
FEATURE_DEADLINES = {"moderation": 10.0, "nl_screener": 10.0, "copilot_router": 10.0,
                     "sec_insights": 30.0, "news_notes": 30.0}
_PAIR = "bad_request:"


# Direct-Anthropic read timeouts that equal what each feature used before this layer
# (screener: 20 s client timeout; everything else: ai_guard.io_caps()["timeout_s"], 60 s).
FEATURE_ANTHROPIC_READ = {"nl_screener": 20.0}


def _anthropic_read_timeout(feature: str, override: Optional[float]) -> float:
    if override is not None:
        return float(override)
    if feature.lower() in FEATURE_ANTHROPIC_READ:
        return FEATURE_ANTHROPIC_READ[feature.lower()]
    try:
        from app.services import ai_guard
        return float(ai_guard.io_caps()["timeout_s"])
    except Exception:  # noqa: BLE001
        return 60.0


def _deadline_for(feature: str, deadline_s: Optional[float], s, read_timeout: Optional[float] = None) -> float:
    if deadline_s is not None:
        return float(deadline_s)
    if not s.bedrock_enabled:
        # Bedrock off: same waiting budget as before (one read timeout, one retry).
        return 2.0 * _anthropic_read_timeout(feature, read_timeout) + 2.0
    return min(FEATURE_DEADLINES.get(feature.lower(), s.deadline_s), s.deadline_s)


def complete(
    *,
    feature: str,
    tier: str = "fast",
    prompt: Optional[str] = None,
    messages: Optional[Sequence[Dict[str, Any]]] = None,
    system: Optional[str] = None,
    max_tokens: int = 512,
    effort: Optional[str] = None,
    temperature: Optional[float] = None,
    output_format: Optional[Dict[str, Any]] = None,
    anthropic_model: Optional[str] = None,
    read_timeout_s: Optional[float] = None,
    cache_system: bool = True,
    cache_prefix: bool = False,
    deadline_s: Optional[float] = None,
    ctx=None,
    raise_on_unavailable: bool = False,
    _sleep: Callable[[float], None] = time.sleep,
    _clock: Callable[[], float] = time.monotonic,
) -> LLMResult:
    """One non-streaming completion with fallbacks (see module docstring).

    ``temperature`` is sent only to models that accept sampling.  ``anthropic_model``
    overrides the direct-Anthropic model id (a feature that already pinned one).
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
    total = _deadline_for(feature, deadline_s, s, read_timeout_s)
    deadline = start + total
    cands = plan(tier, s)
    if anthropic_model:
        cands = [Candidate(c.provider, anthropic_model, c.tier) if c.provider == "anthropic" else c for c in cands]
    # When a direct-Anthropic fallback follows, Bedrock attempts may use only the
    # first (1 - floor) of the deadline so the fallback always keeps its share.
    has_fallback = any(c.provider == "anthropic" for c in cands)
    bedrock_deadline = start + total * (1.0 - s.anthropic_floor) if has_fallback else deadline
    gctx = _guard_ctx(feature, ctx)
    est_in = _estimate_in(system, msgs)
    attempts: List[Tuple[str, str]] = []
    last_kind = "no_provider"
    skip_bedrock = False
    denied: set = set()   # base models the account cannot use or has no quota for
    for cand in cands:
        is_bedrock = cand.provider == "bedrock"
        limit = bedrock_deadline if is_bedrock else deadline
        if is_bedrock and (skip_bedrock or bedrock.base_model(cand.model) in denied):
            continue
        pair = f"{_PAIR}{feature}:{bedrock.base_model(cand.model)}"
        if is_bedrock and not breaker.allow(pair):
            attempts.append((cand.model, "skipped_open"))
            continue
        if (is_bedrock or s.bedrock_enabled) and not breaker.allow(cand.model):
            attempts.append((cand.model, "skipped_open"))
            continue
        if is_bedrock:
            read_timeout = s.fast_read_timeout_s if cand.tier == "fast" else s.read_timeout_s
        else:
            read_timeout = _anthropic_read_timeout(feature, read_timeout_s)
        strip_cache = False
        for attempt in range(s.max_retries + 2):   # +1: one extra try without cache points
            if attempt and (is_bedrock or s.bedrock_enabled) and not breaker.allow(cand.model):
                break   # opened by the failure we just recorded
            remaining = limit - _clock()
            if is_bedrock:
                bucket = bedrock.timeout_bucket(read_timeout, remaining)
            else:   # direct Anthropic: the configured timeout exactly
                bucket = (read_timeout if remaining >= read_timeout - 1.0 else remaining) if remaining >= 0.5 else None
            if bucket is None:
                attempts.append((cand.model, "deadline"))
                last_kind = "deadline"
                break
            out_cap = bedrock.effective_max_tokens(cand.model, max_tokens, s.thinking_min_tokens)
            res = _reserve(feature, cand, est_in, out_cap, gctx, s)
            t0 = _clock()
            try:
                parsed = _call(cand, msgs, system, max_tokens, effort, output_format, temperature,
                               cache_system and not strip_cache, cache_prefix and not strip_cache, bucket, s)
            except Exception as exc:  # noqa: BLE001
                res.release()
                kind = (bedrock.classify(exc) if is_bedrock else anthropic_direct.classify(exc))
                ms = int((_clock() - t0) * 1000)
                _log(feature, cand, attempt, kind, ms, error=bedrock.safe_error(exc))
                attempts.append((cand.model, kind))
                last_kind = kind
                if kind == "cache_rejected" and not strip_cache:
                    strip_cache = True
                    continue
                _breaker_update(cand, kind, s)
                if kind in ("not_enabled", "quota_day") and is_bedrock:
                    denied.add(bedrock.base_model(cand.model))
                if kind == "bad_request" and is_bedrock:
                    breaker.record_failure(pair, "transient", threshold=2, cooldown_s=600.0, not_enabled_s=600.0)
                    skip_bedrock = True
                    break
                if kind == "timeout" and is_bedrock:
                    skip_bedrock = True   # the slow call may still bill: do not stack more Bedrock calls
                    break
                if kind in bedrock.RETRYABLE and (kind != "timeout" or not is_bedrock) and attempt - int(strip_cache) < s.max_retries \
                        and _backoff(attempt, s, limit - _clock(), _sleep):
                    continue
                break
            ms = int((_clock() - t0) * 1000)
            u = parsed.usage
            if u:
                cost = res.commit(u.input_tokens, u.output_tokens, cache_read_tokens=u.cache_read_tokens,
                                  cache_write_tokens=u.cache_write_tokens)
            else:   # no usage reported: charge the estimate (never under-count)
                cost = res.commit(est_in, ai_guard.estimate_tokens(parsed.text) or 1)
            if is_bedrock or s.bedrock_enabled:
                breaker.record_success(cand.model)
            if is_bedrock:
                breaker.record_success(pair)
            _log(feature, cand, attempt, "ok", ms, usage=u, cost=cost)
            attempts.append((cand.model, "ok"))
            return LLMResult(ok=True, text=parsed.text, provider=cand.provider, model=cand.model, tier=cand.tier,
                             stop_reason=parsed.stop_reason, usage=u.as_dict(), cost_usd=cost,
                             latency_ms=int((_clock() - start) * 1000), attempts=attempts)
    return _unavailable(last_kind, attempts, raise_on_unavailable, tier)


def _call(cand: Candidate, msgs, system, max_tokens, effort, output_format, temperature, cache_system,
          cache_prefix, bucket: float, s) -> bedrock.Parsed:
    if cand.provider == "bedrock":
        req = bedrock.build_request(cand.model, messages=msgs, max_tokens=max_tokens, system=system,
                                    effort=effort, output_format=output_format, cache_system=cache_system,
                                    cache_prefix=cache_prefix, temperature=temperature, settings=s)
        return bedrock.parse_response(bedrock.runtime_client(bucket, s).converse(**req))
    params = anthropic_direct.build_params(cand.model, messages=msgs, max_tokens=max_tokens, system=system,
                                           effort=effort, output_format=output_format,
                                           cache_system=cache_system, settings=s, temperature=temperature)
    return anthropic_direct.call(params, bucket, s.connect_timeout_s)


def _unavailable(kind: str, attempts, raise_: bool, tier: str) -> LLMResult:
    if raise_:
        raise LLMUnavailable(kind)
    return LLMResult(ok=False, tier=tier, attempts=list(attempts), error_kind=kind, message=UNAVAILABLE_MESSAGE)


# Dedicated bounded pool (8 workers) for LLM calls: the event loop's default executor also serves
# DNS lookups for every httpx call (see app/main.py), so model calls must not use it.
_POOL_WORKERS = 8
_GRACE_S = 2.0   # extra wait past the call deadline before acomplete gives up
_pool: Optional[ThreadPoolExecutor] = None
_pool_lock = threading.Lock()


def _executor() -> ThreadPoolExecutor:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = ThreadPoolExecutor(max_workers=_POOL_WORKERS, thread_name_prefix="llm")
    return _pool


async def acomplete(**kwargs: Any) -> LLMResult:
    """Async wrapper: runs complete() on the dedicated LLM pool and never waits
    past its deadline (+2 s grace).  A result that arrives later is discarded (the
    worker already reconciled its own spend once; nothing is billed twice).  The
    worker is bounded by the client timeouts, so an abandoned call cannot hang."""
    from app.config import llm_settings
    s = llm_settings()
    dl = _deadline_for(kwargs.get("feature", ""), kwargs.get("deadline_s"), s, kwargs.get("read_timeout_s"))
    raise_ = kwargs.get("raise_on_unavailable", False)
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    fut = loop.run_in_executor(_executor(), lambda: ctx.run(lambda: complete(**kwargs)))
    try:
        return await asyncio.wait_for(fut, timeout=dl + _GRACE_S)
    except asyncio.TimeoutError:
        return _unavailable("deadline", [], raise_, kwargs.get("tier", "fast"))
