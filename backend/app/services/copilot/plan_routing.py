"""Plan-aware answer-model selection for the Copilot chat.

Product decision: free (and signed-out) users get a cheaper model, paid users
keep the best one.  Everything is OFF unless COPILOT_FREE_MODEL is set AND the
rollout is above 0, and with it off the chain is exactly router.tier_candidates.

Settings (read at call time, blank = unset):

  COPILOT_FREE_MODEL          direct-Anthropic model id for free / signed-out users
                              (intended: claude-haiku-5-5).  Unset = feature off.
  COPILOT_FREE_MODEL_ROLLOUT  0-100, share of free users who get it.  Default 0, so
                              setting the model alone changes nothing.  Assignment
                              is a hash of a stable id (user id, or the anonymous
                              visitor / session id; never an IP address): a user
                              never flips between models, and raising the rollout
                              only ever adds users.
  COPILOT_FREE_FALLBACK       paid (default): when the free model fails, the normal
                              chain answers.  none: only the free model is tried.
  COPILOT_FREE_MODEL_DEEP     1 (default) / 0: free users who can reach the deep
                              tier (not the default, see COPILOT_DEEP_MODEL_TIERS)
                              get the free model there too.

Who is "paid": the Copilot's own GuardContext.tier from api.ai_quota.resolve_tier
(admin > admin plan override > Stripe entitlement).  Only the tiers "free" and
"anon" are ever routed to the free model; "pro", "admin", "eval", "system" and
an unknown tier keep today's chain.

Bucket (recorded per answer): paid | free_model | free_control (a free user on
the normal chain: out of the rollout, braked, or no usable free model).
"""
from __future__ import annotations

import hashlib
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Optional

from app.services.copilot import free_brake

logger = logging.getLogger(__name__)

PAID = "paid"
FREE_MODEL = "free_model"
PAID_CHAIN_FREE_USER = "free_control"
BUCKETS = (PAID, FREE_MODEL, PAID_CHAIN_FREE_USER)
FREE_TIERS = frozenset({"free", "anon"})
PAID_TIERS = frozenset({"pro", "admin"})
_warned_rollout = False
_SALT = "copilot-free-model:v1"
# a typical answer, used only to compare list prices (3 calls: ~12K in, ~0.9K out)
_TYPICAL_IN, _TYPICAL_OUT = 12_000, 900


# ── settings ────────────────────────────────────────────────────────────────
def free_model() -> str:
    return os.getenv("COPILOT_FREE_MODEL", "").strip()


def rollout_pct() -> int:
    global _warned_rollout
    raw = os.getenv("COPILOT_FREE_MODEL_ROLLOUT", "").strip()
    try:
        return max(0, min(100, int(float(raw))))
    except Exception:  # noqa: BLE001 - ValueError, OverflowError (1e999) ... : treated as 0
        if raw and not _warned_rollout:
            _warned_rollout = True
            logger.warning("COPILOT_FREE_MODEL_ROLLOUT=%r is not a number 0-100; treating it as 0", raw[:40])
        return 0


def fallback_mode() -> str:
    return "none" if os.getenv("COPILOT_FREE_FALLBACK", "").strip().lower() == "none" else "paid"


def deep_uses_free_model() -> bool:
    return os.getenv("COPILOT_FREE_MODEL_DEEP", "").strip().lower() not in ("0", "false", "no", "off")


def feature_on() -> bool:
    return bool(free_model()) and rollout_pct() > 0


# ── assignment ──────────────────────────────────────────────────────────────
def assignment_key(user_id: Optional[int], anon_id: Optional[str]) -> Optional[str]:
    """Stable id to hash: the user id, else the anonymous session / visitor id.
    Never an IP address (shared, and it changes)."""
    if user_id is not None:
        return f"user:{user_id}"
    a = (anon_id or "").strip()
    return f"anon:{a[:128]}" if a else None


def in_rollout(key: Optional[str], pct: int) -> bool:
    if pct <= 0:
        return False
    if pct >= 100:
        return True
    if not key:
        return False
    h = int.from_bytes(hashlib.sha256(f"{_SALT}|{key}".encode()).digest()[:8], "big")
    return (h % 10_000) < pct * 100


def chain_cost(model: str) -> float:
    """List-price cost of a typical answer on ``model`` (USD)."""
    from app.services import ai_guard
    return ai_guard.estimate_cost(model, _TYPICAL_IN, _TYPICAL_OUT)


# ── decision ────────────────────────────────────────────────────────────────
@dataclass
class ChainDecision:
    candidates: list
    bucket: Optional[str] = None          # paid | free_model | free_control | None (eval / system / unknown tier)
    free_model: Optional[str] = None      # the model put first, when bucket == free_model
    braked: bool = False
    reason: str = ""
    fallback: str = "paid"
    detail: dict = field(default_factory=dict)


_last_brake_warning = 0.0


def _braked() -> bool:
    """True = do not use the free model.  If the brake cannot answer, fail safe: today's chain (one WARNING a minute)."""
    global _last_brake_warning
    try:
        return bool(free_brake.is_open())
    except Exception as exc:  # noqa: BLE001 - the brake never blocks a request
        now = time.monotonic()
        if now - _last_brake_warning >= 60.0:
            _last_brake_warning = now
            logger.warning("free-model brake check failed (%s); free users stay on the normal chain", type(exc).__name__)
        return True


def decide(model_tier: Optional[str], *, user_tier: Optional[str], user_id: Optional[int] = None,
           anon_id: Optional[str] = None, is_eval: bool = False) -> ChainDecision:
    """The answer-model chain for one request from (plan, user id, tier requested)."""
    from app.services.agentic import bedrock_client as bc
    from app.services.copilot import router as copilot_router

    base = copilot_router.tier_candidates(model_tier, user_tier=user_tier, is_eval=is_eval)
    if is_eval or user_tier not in FREE_TIERS:
        return ChainDecision(base, PAID if user_tier in PAID_TIERS and not is_eval else None, reason="not a free plan")

    def control(reason: str, braked: bool = False) -> ChainDecision:
        return ChainDecision(base, PAID_CHAIN_FREE_USER, braked=braked, reason=reason)

    model = free_model()
    pct = rollout_pct()
    if not model:
        return control("feature off")
    if pct <= 0:
        return control("rollout 0")
    if model_tier == "deep" and not deep_uses_free_model():
        return control("COPILOT_FREE_MODEL_DEEP=0")
    if not in_rollout(assignment_key(user_id, anon_id), pct):
        return control("outside the rollout")
    if not bc.anthropic_configured():
        return control("no direct Anthropic API key")
    if base:
        try:
            if chain_cost(model) > chain_cost(base[0].model) + 1e-12:
                return control(f"free model {model} is dearer than the tier's {base[0].model}")
        except Exception:  # noqa: BLE001
            pass
    if _braked():
        return control("brake open", braked=True)
    first = bc.LLMCandidate("anthropic", model)
    mode = fallback_mode()
    cands = [first] + ([c for c in base if c != first] if mode == "paid" else [])
    return ChainDecision(cands, FREE_MODEL, free_model=model, reason="free model first", fallback=mode)
