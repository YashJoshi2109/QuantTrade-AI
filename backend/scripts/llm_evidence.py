"""Real-call evidence for the LLM provider layer (NOT run in CI).

    cd backend && AWS_PROFILE=quanttrade AWS_REGION=us-east-2 python scripts/llm_evidence.py

For each tier it (1) makes one normal call through app.services.llm (full
fallback chain, shows which model finally answered) and (2) probes every
configured model on its own (no fallback) so a model that is denied or
throttled shows its outcome instead of being hidden by the chain.  Prompts are
tiny and contain no user data; expect a few cents at most.  Prints model,
latency, tokens and estimated cost.  Never prints credentials.
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

PROMPT = "Reply with exactly: ready"
SYSTEM = "You are a terse assistant."


def row(label: str, r) -> None:
    u = r.usage or {}
    print(f"{label:<10} ok={str(r.ok):<5} model={r.model or '-':<46} "
          f"ms={r.latency_ms:<6} in={u.get('input_tokens', 0):<5} out={u.get('output_tokens', 0):<5} "
          f"cache_r={u.get('cache_read_tokens', 0):<5} cost=${r.cost_usd:.6f} "
          f"{'' if r.ok else 'kind=' + str(r.error_kind)} attempts={[(m.split('anthropic.')[-1], o) for m, o in r.attempts]}")


def main() -> int:
    from app.config import llm_settings
    from app.services import llm
    from app.services.llm import bedrock

    s = llm_settings()
    print(f"region={s.region} credentials={'yes' if bedrock.credentials_available() else 'NO'} "
          f"anthropic_fallback={'yes' if llm.available() and any(c.provider == 'anthropic' for c in llm.plan('fast')) else 'no'}")
    print("\n== full chain per tier ==")
    for tier in llm.TIERS:
        row(tier, llm.complete(feature="evidence", tier=tier, system=SYSTEM, prompt=PROMPT, max_tokens=32,
                               deadline_s=60))
    print("\n== each model alone (no fallback) ==")
    seen = []
    for tier, models in s.tier_models.items():
        for m in models:
            for mid in (m, bedrock.global_variant(m)):
                if mid and mid not in seen:
                    seen.append(mid)
    for mid in seen:
        os.environ.update(LLM_FAST_MODELS=mid, LLM_TIER_FALLBACK="0", LLM_BEDROCK_GLOBAL_FALLBACK="0",
                          LLM_ANTHROPIC_FALLBACK="0", LLM_MAX_RETRIES="0")
        from app.services.llm.breaker import breaker
        breaker.reset()
        t0 = time.time()
        row(mid.replace("anthropic.claude-", "")[:10] or "m",
            llm.complete(feature="evidence", tier="fast", system=SYSTEM, prompt=PROMPT, max_tokens=32,
                         deadline_s=30))
        print(f"           ^ {mid} ({time.time() - t0:.1f}s wall)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
