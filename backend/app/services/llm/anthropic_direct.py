"""Direct Anthropic API: the last model fallback, used only when
ANTHROPIC_API_KEY is configured and LLM_ANTHROPIC_FALLBACK is on.

Budget: llm/service.py reserves and commits every call through ai_guard
before and after ``call``; this module only builds the client.

The SDK is imported lazily and the client is built once.  SDK retries are
off (the service layer retries inside the request deadline).
"""
from __future__ import annotations

import os
import threading
from typing import Any, Dict, List, Optional, Sequence

from app.services.llm.bedrock import Parsed, Usage

_lock = threading.Lock()
_client: Dict[str, Any] = {}


def configured() -> bool:
    try:
        from app.config import settings
        key = settings.ANTHROPIC_API_KEY
    except Exception:  # noqa: BLE001
        key = None
    return bool(key or os.getenv("ANTHROPIC_API_KEY"))


def client(connect_timeout_s: float) -> Any:
    k = f"{connect_timeout_s}"
    c = _client.get(k)
    if c is not None:
        return c
    with _lock:
        c = _client.get(k)
        if c is None:
            import anthropic
            import httpx
            from app.config import settings
            c = anthropic.Anthropic(
                api_key=settings.ANTHROPIC_API_KEY or os.getenv("ANTHROPIC_API_KEY", ""),
                max_retries=0,
                timeout=httpx.Timeout(60.0, connect=connect_timeout_s),
            )
            _client[k] = c
    return c


def reset() -> None:
    with _lock:
        _client.clear()


def build_params(model: str, *, messages: Sequence[Dict[str, Any]], max_tokens: int, system: Optional[str],
                 effort: Optional[str], output_format: Optional[Dict[str, Any]], cache_system: bool,
                 settings, temperature: Optional[float] = None) -> Dict[str, Any]:
    from app.services.llm.bedrock import accepts_sampling, effective_max_tokens, supports_effort
    msgs: List[Dict[str, Any]] = []
    for m in messages:
        content = m.get("content")
        if not isinstance(content, str):
            content = "".join(b.get("text", "") for b in (content or []) if isinstance(b, dict))
        msgs.append({"role": "assistant" if m.get("role") == "assistant" else "user", "content": content})
    params: Dict[str, Any] = {"model": model, "messages": msgs,
                              "max_tokens": effective_max_tokens(model, max_tokens, settings.thinking_min_tokens)}
    if system:
        block: Dict[str, Any] = {"type": "text", "text": system}
        if settings.prompt_cache and cache_system and len(system) >= settings.cache_min_chars:
            block["cache_control"] = {"type": "ephemeral"}
        params["system"] = [block]
    if temperature is not None and accepts_sampling(model):
        params["temperature"] = float(temperature)
    oc: Dict[str, Any] = {}
    if effort and supports_effort(model):
        oc["effort"] = effort
    if output_format:
        oc["format"] = output_format
    if oc:
        params["output_config"] = oc
    return params


def call(params: Dict[str, Any], read_timeout_s: float, connect_timeout_s: float) -> Parsed:
    import httpx
    # the read timeout is per call and exact (it is the feature's own value, e.g. 60 s / 20 s)
    msg = client(connect_timeout_s).messages.create(
        timeout=httpx.Timeout(read_timeout_s, connect=connect_timeout_s), **params)
    u = getattr(msg, "usage", None)
    g = (lambda k: int(getattr(u, k, 0) or 0)) if u is not None else (lambda k: 0)
    usage = Usage(g("input_tokens"), g("output_tokens"), g("cache_read_input_tokens"),
                  g("cache_creation_input_tokens"))
    text = "".join(getattr(b, "text", "") for b in (msg.content or []) if getattr(b, "type", None) == "text")
    return Parsed(text=text, stop_reason=str(getattr(msg, "stop_reason", "") or ""), usage=usage)


def classify(exc: BaseException) -> str:
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    if status == 429 or name == "RateLimitError":
        return "throttled"
    if status in (401, 403, 404) or name in ("AuthenticationError", "PermissionDeniedError", "NotFoundError"):
        return "not_enabled"
    if status in (400, 413, 422) or name in ("BadRequestError", "UnprocessableEntityError"):
        return "bad_request"
    if name in ("APITimeoutError",) or isinstance(exc, TimeoutError):
        return "timeout"
    if (isinstance(status, int) and status >= 500) or name in ("APIConnectionError", "InternalServerError",
                                                                "OverloadedError", "ServiceUnavailableError"):
        return "unavailable"
    return "other"
