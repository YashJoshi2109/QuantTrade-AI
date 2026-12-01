"""Amazon Bedrock Runtime adapter: one shared client, Converse request
building, response / stream parsing and error classification.

boto3 / botocore are imported lazily (first call), never at module import:
the backend runs on a memory-constrained host and most processes never call
a model.  Clients are thread-safe and reused (connection pooling); one client
is kept per read-timeout bucket so a call never waits longer than the time
left before its deadline.

Retries are NOT done by botocore (``max_attempts=1``): the service layer
retries with jittered backoff inside the request deadline and the circuit
breaker spaces out calls to a throttled model.  botocore's ``adaptive`` mode
was not used because its client-side rate limiter can block the calling
thread for an unbounded time after throttles, which would break the deadline.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

# Read-timeout buckets (seconds).  A call uses the largest bucket that fits in
# both the configured read timeout and the time left before its deadline.
TIMEOUT_BUCKETS: Tuple[float, ...] = (2.0, 5.0, 10.0, 20.0, 30.0, 60.0, 120.0, 300.0)

GEO_PREFIXES = ("us.", "eu.", "apac.", "au.", "jp.", "ca.", "us-gov.")

_lock = threading.Lock()
_clients: Dict[Tuple[str, float], Any] = {}
_control_clients: Dict[str, Any] = {}
_creds: Dict[str, Any] = {"ok": None, "at": 0.0}
_CREDS_TTL_S = 300.0


# ── credentials / clients ───────────────────────────────────────────────────

def credentials_available() -> bool:
    """True when the default AWS credential chain resolves (env, profile,
    instance role).  Cached for 5 minutes; never logs or returns the keys."""
    now = time.monotonic()
    if _creds["ok"] is not None and now - _creds["at"] < _CREDS_TTL_S:
        return bool(_creds["ok"])
    ok = False
    try:
        import boto3
        creds = boto3.Session().get_credentials()
        ok = creds is not None and creds.get_frozen_credentials() is not None
    except Exception:  # noqa: BLE001
        ok = False
    _creds.update(ok=ok, at=now)
    return ok


def timeout_bucket(read_timeout_s: float, remaining_s: float) -> Optional[float]:
    """Largest bucket <= min(configured read timeout, remaining).  None when
    not even the smallest bucket fits."""
    cap = min(read_timeout_s, remaining_s)
    fit = [b for b in TIMEOUT_BUCKETS if b <= cap]
    return fit[-1] if fit else None


def _config(read_timeout_s: float, settings) -> Any:
    from botocore.config import Config
    return Config(
        region_name=settings.region,
        connect_timeout=settings.connect_timeout_s,
        read_timeout=read_timeout_s,
        retries={"max_attempts": 1, "mode": "standard"},
        max_pool_connections=settings.max_pool_connections,
        tcp_keepalive=True,
        user_agent_extra="quanttrade-llm",
    )


def runtime_client(read_timeout_s: float, settings=None) -> Any:
    """Shared bedrock-runtime client for one read-timeout bucket."""
    if settings is None:
        from app.config import llm_settings
        settings = llm_settings()
    key = (settings.region, float(read_timeout_s))
    client = _clients.get(key)
    if client is not None:
        return client
    with _lock:
        client = _clients.get(key)
        if client is None:
            import boto3
            client = boto3.Session().client("bedrock-runtime", config=_config(read_timeout_s, settings))
            _clients[key] = client
    return client


def control_client(settings=None) -> Any:
    """Shared bedrock (control plane) client.  Only handed to LangChain so it
    does not build one per chat model; this layer never calls it."""
    if settings is None:
        from app.config import llm_settings
        settings = llm_settings()
    client = _control_clients.get(settings.region)
    if client is not None:
        return client
    with _lock:
        client = _control_clients.get(settings.region)
        if client is None:
            import boto3
            client = boto3.Session().client("bedrock", config=_config(10.0, settings))
            _control_clients[settings.region] = client
    return client


def reset_clients() -> None:
    with _lock:
        _clients.clear()
        _control_clients.clear()
    _creds.update(ok=None, at=0.0)


# ── model ids ───────────────────────────────────────────────────────────────

def base_model(model_id: str) -> str:
    """``us.anthropic.claude-x`` -> ``anthropic.claude-x``."""
    for p in GEO_PREFIXES + ("global.",):
        if model_id.startswith(p):
            return model_id[len(p):]
    return model_id


def global_variant(model_id: str) -> Optional[str]:
    """Global cross-Region profile for a geographic profile id (None if n/a)."""
    if model_id.startswith(GEO_PREFIXES):
        return "global." + base_model(model_id)
    return None


def is_claude(model_id: str) -> bool:
    return "anthropic.claude" in model_id or model_id.startswith("claude")


_EFFORT_FAMILY = ("sonnet-5", "opus-5", "haiku-5-5", "fable-5", "mythos")
_THINKING_DEFAULT_ON = ("sonnet-5", "opus-5", "haiku-5-5", "fable-5", "mythos")


def supports_effort(model_id: str) -> bool:
    m = model_id.lower()
    return any(x in m for x in _EFFORT_FAMILY)


def thinking_on_by_default(model_id: str) -> bool:
    """Models that think unless told otherwise: thinking tokens are billed as
    output and count against maxTokens, so these get output headroom."""
    m = model_id.lower()
    return any(x in m for x in _THINKING_DEFAULT_ON)


_NO_SAMPLING = ("sonnet-5", "opus-5", "haiku-5", "fable-5", "mythos", "opus-4-7", "opus-4-8")


def accepts_sampling(model_id: str) -> bool:
    """False for models that reject temperature / top_p (same list as bedrock_client)."""
    m = model_id.lower()
    return not any(x in m for x in _NO_SAMPLING)


def effective_max_tokens(model_id: str, max_tokens: int, thinking_min_tokens: int) -> int:
    if thinking_on_by_default(model_id):
        return max(int(max_tokens), int(thinking_min_tokens))
    return int(max_tokens)


# ── request building ────────────────────────────────────────────────────────

def to_converse_messages(messages: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for m in messages:
        role = "assistant" if m.get("role") == "assistant" else "user"
        content = m.get("content")
        if isinstance(content, str):
            blocks = [{"text": content}]
        else:
            blocks = list(content or [])
        out.append({"role": role, "content": blocks})
    return out


def build_request(
    model_id: str,
    *,
    messages: Sequence[Dict[str, Any]],
    max_tokens: int,
    system: Optional[str] = None,
    effort: Optional[str] = None,
    output_format: Optional[Dict[str, Any]] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
    cache_system: bool = True,
    cache_prefix: bool = False,
    temperature: Optional[float] = None,
    settings=None,
) -> Dict[str, Any]:
    """Converse request.  maxTokens is always explicit (an unset value reserves
    the model maximum against the tokens-per-minute quota).  No sampling
    parameters are sent: the 5.x models reject them.

    Prompt caching (Claude only, LLM_PROMPT_CACHE): a cachePoint after the
    system prompt and after the tool list when the prefix is at least
    LLM_CACHE_MIN_CHARS characters (below the model's minimum it is ignored
    anyway), and with ``cache_prefix`` after the first block of the first user
    message (e.g. a long filing passed as stable context)."""
    if settings is None:
        from app.config import llm_settings
        settings = llm_settings()
    caching = settings.prompt_cache and is_claude(model_id)
    req: Dict[str, Any] = {
        "modelId": model_id,
        "messages": to_converse_messages(messages),
        "inferenceConfig": {"maxTokens": effective_max_tokens(model_id, max_tokens, settings.thinking_min_tokens)},
    }
    if temperature is not None and accepts_sampling(model_id):
        req["inferenceConfig"]["temperature"] = float(temperature)
    if system:
        sys_blocks: List[Dict[str, Any]] = [{"text": system}]
        if caching and cache_system and len(system) >= settings.cache_min_chars:
            sys_blocks.append({"cachePoint": {"type": "default"}})
        req["system"] = sys_blocks
    if tools:
        tool_list = [{"toolSpec": t} if "toolSpec" not in t else t for t in tools]
        if caching and len(repr(tool_list)) >= settings.cache_min_chars:
            tool_list.append({"cachePoint": {"type": "default"}})
        req["toolConfig"] = {"tools": tool_list}
    if caching and cache_prefix and req["messages"]:
        first = req["messages"][0]
        if first["role"] == "user" and first["content"]:
            text = first["content"][0].get("text", "")
            if len(text) >= settings.cache_min_chars:
                first["content"] = [first["content"][0], {"cachePoint": {"type": "default"}}] + first["content"][1:]
    output_config: Dict[str, Any] = {}
    if effort and supports_effort(model_id):
        output_config["effort"] = effort
    if output_format:
        output_config["format"] = output_format
    if output_config:
        req["additionalModelRequestFields"] = {"output_config": output_config}
    return req


def strip_cache_points(req: Dict[str, Any]) -> Dict[str, Any]:
    """Same request without cachePoint blocks (retry when a model rejects them)."""
    def clean(blocks):
        return [b for b in blocks if "cachePoint" not in b]
    out = dict(req)
    if "system" in out:
        out["system"] = clean(out["system"])
    if "toolConfig" in out:
        out["toolConfig"] = {**out["toolConfig"], "tools": clean(out["toolConfig"]["tools"])}
    out["messages"] = [{**m, "content": clean(m["content"])} for m in out["messages"]]
    return out


# ── responses ───────────────────────────────────────────────────────────────

@dataclass
class Usage:
    input_tokens: int = 0          # uncached input
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @classmethod
    def from_converse(cls, u: Optional[Dict[str, Any]]) -> "Usage":
        u = u or {}
        # Bedrock's inputTokens EXCLUDES cache reads / writes (totalTokens includes them).
        return cls(int(u.get("inputTokens") or 0), int(u.get("outputTokens") or 0),
                   int(u.get("cacheReadInputTokens") or 0), int(u.get("cacheWriteInputTokens") or 0))

    def as_dict(self) -> Dict[str, int]:
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "cache_read_tokens": self.cache_read_tokens, "cache_write_tokens": self.cache_write_tokens}

    def __bool__(self) -> bool:
        return bool(self.input_tokens or self.output_tokens or self.cache_read_tokens or self.cache_write_tokens)


@dataclass
class Parsed:
    text: str
    stop_reason: str
    usage: Usage
    latency_ms: Optional[int] = None
    tool_uses: List[Dict[str, Any]] = field(default_factory=list)


def parse_response(resp: Dict[str, Any]) -> Parsed:
    blocks = ((resp.get("output") or {}).get("message") or {}).get("content") or []
    text = "".join(b.get("text", "") for b in blocks if "text" in b)   # reasoningContent blocks are skipped
    tools = [b["toolUse"] for b in blocks if "toolUse" in b]
    return Parsed(text=text, stop_reason=str(resp.get("stopReason") or ""),
                  usage=Usage.from_converse(resp.get("usage")),
                  latency_ms=(resp.get("metrics") or {}).get("latencyMs"), tool_uses=tools)


_STREAM_ERRORS = ("internalServerException", "modelStreamErrorException", "throttlingException",
                  "validationException", "serviceUnavailableException")


class StreamEventError(Exception):
    """An error event inside a ConverseStream response."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def iter_stream(events: Iterator[Dict[str, Any]], state: Dict[str, Any]) -> Iterator[str]:
    """Yield text deltas; fills ``state`` with stop_reason / usage.  Raises
    StreamEventError for an error event."""
    for ev in events:
        for code in _STREAM_ERRORS:
            if code in ev:
                raise StreamEventError(code[0].upper() + code[1:])
        if "contentBlockDelta" in ev:
            delta = ev["contentBlockDelta"].get("delta") or {}
            t = delta.get("text")
            if t:
                yield t
        elif "messageStop" in ev:
            state["stop_reason"] = ev["messageStop"].get("stopReason") or ""
        elif "metadata" in ev:
            state["usage"] = Usage.from_converse(ev["metadata"].get("usage"))
            state["latency_ms"] = (ev["metadata"].get("metrics") or {}).get("latencyMs")


# ── errors ──────────────────────────────────────────────────────────────────
# kind: throttled | quota_day | timeout | unavailable | not_enabled | bad_request | cache_rejected | other

_NOT_ENABLED_MARKERS = (
    "not available for this account", "use case details", "model access", "not authorized",
    "don't have access", "do not have access", "on-demand throughput", "model identifier is invalid",
    "invalid model identifier", "inference profile", "unrecognizedclient", "security token",
    "expiredtoken", "not subscribed", "subscription",
)


def error_code(exc: BaseException) -> str:
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        return str((resp.get("Error") or {}).get("Code") or "")
    return str(getattr(exc, "code", "") or "")


def classify(exc: BaseException) -> str:
    code = error_code(exc)
    name = type(exc).__name__
    msg = str(exc).lower()
    text = f"{name} {code} {msg}".lower()
    if "cachepoint" in text or "prompt cach" in text or "cache point" in text:
        return "cache_rejected"
    if "throttl" in text or "toomanyrequests" in text or "too many" in text or "rate exceeded" in text:
        return "quota_day" if "per day" in msg else "throttled"
    if code in ("AccessDeniedException", "ResourceNotFoundException", "UnrecognizedClientException",
                "ExpiredTokenException") or any(m in text for m in _NOT_ENABLED_MARKERS):
        return "not_enabled"
    if code == "ValidationException" or name == "ParamValidationError":
        return "bad_request"
    if code in ("ModelTimeoutException",) or "timeout" in text or "timed out" in text:
        return "timeout"
    if code in ("ServiceUnavailableException", "InternalServerException", "ModelNotReadyException",
                "ModelStreamErrorException", "ModelErrorException") or "connection" in text \
            or "endpointconnection" in text:
        return "unavailable"
    if isinstance(exc, (TimeoutError,)):
        return "timeout"
    if isinstance(exc, (ConnectionError,)):
        return "unavailable"
    return "other"


RETRYABLE = ("throttled", "timeout", "unavailable")


def safe_error(exc: BaseException) -> str:
    """Exception class + service error code only: no message text (which can
    echo request content) and never credentials."""
    code = error_code(exc)
    return f"{type(exc).__name__}:{code}" if code else type(exc).__name__
