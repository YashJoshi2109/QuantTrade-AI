"""LLM provider layer: the one place model calls are built, routed, retried,
budgeted and measured.  Design, model choices and fallback order:
docs/llm-provider.md.

Importing this package is cheap: boto3 / botocore / anthropic are imported on
the first call, not here.
"""
from app.services.llm.service import (  # noqa: F401
    TIERS,
    UNAVAILABLE_MESSAGE,
    Candidate,
    LLMResult,
    LLMStream,
    LLMUnavailable,
    acomplete,
    complete,
    plan,
    stream,
)


def health_snapshot():
    """Health snapshot (no model call).  Named so it does not shadow the
    ``health`` submodule."""
    from app.services.llm import health as _h
    return _h.snapshot()


def available(tier: str = "fast") -> bool:
    """True when at least one provider is configured for ``tier`` (credentials
    resolve / API key set).  Does not call a model; ignores breaker state."""
    return bool(plan(tier))
