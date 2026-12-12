"""Adapters that let code written against a LangChain-style chat model use the
LLM provider layer.

``LayerChatModel`` is a drop-in for what ``get_llm_anthropic(max_tokens=...)``
returns where the caller only does ``await model.ainvoke([system, human])`` and
reads ``.content`` / ``.usage_metadata``.  The AI-insights feature
(``stock_insights.service.default_llm_factory``) can switch to it by replacing the body of
that function (the follow-up, not part of this change) with:

    from app.services.llm.adapters import layer_chat_model
    return layer_chat_model(max_tokens=MAX_OUTPUT_TOKENS, timeout=MODEL_TIMEOUT_S)

``layer_chat_model`` returns None when no provider is configured, like ``get_llm_anthropic``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.services import llm


@dataclass
class LayerMessage:
    content: str
    usage_metadata: Dict[str, int] = field(default_factory=dict)
    response_metadata: Dict[str, Any] = field(default_factory=dict)


def _split(messages: Any) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """LangChain messages, (role, text) tuples, dicts or a bare string -> (system, messages)."""
    if isinstance(messages, str):
        return None, [{"role": "user", "content": messages}]
    system: List[str] = []
    out: List[Dict[str, Any]] = []
    for m in messages:
        if isinstance(m, tuple):
            role, content = m[0], m[1]
        elif isinstance(m, dict):
            role, content = m.get("role", "user"), m.get("content", "")
        else:
            role = getattr(m, "type", None) or getattr(m, "role", "user")
            content = getattr(m, "content", "")
        if not isinstance(content, str):
            content = "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content)
        role = str(role).lower()
        if role in ("system",):
            system.append(content)
        elif role in ("ai", "assistant"):
            out.append({"role": "assistant", "content": content})
        else:   # human / user
            out.append({"role": "user", "content": content})
    return ("\n\n".join(system) or None), out


class LayerChatModel:
    def __init__(self, *, feature: str = "sec_insights", tier: str = "fast", max_tokens: int = 800,
                 temperature: Optional[float] = 0.0, timeout: Optional[float] = None) -> None:
        self.feature, self.tier = feature, tier
        self.max_tokens, self.temperature, self.timeout = max_tokens, temperature, timeout
        planned = llm.plan(tier)
        self.model: Optional[str] = planned[0].model if planned else None   # read by _model_name()

    async def ainvoke(self, messages: Sequence[Any] | str, **_: Any) -> LayerMessage:
        system, msgs = _split(messages)
        r = await llm.acomplete(feature=self.feature, tier=self.tier, system=system, messages=msgs,
                                max_tokens=self.max_tokens, temperature=self.temperature,
                                deadline_s=self.timeout, read_timeout_s=self.timeout,
                                raise_on_unavailable=True)
        self.model = r.model or self.model
        u = r.usage or {}
        total_in = u.get("input_tokens", 0) + u.get("cache_read_tokens", 0) + u.get("cache_write_tokens", 0)
        return LayerMessage(
            content=r.text,
            usage_metadata={"input_tokens": total_in, "output_tokens": u.get("output_tokens", 0),
                            "total_tokens": total_in + u.get("output_tokens", 0)},
            response_metadata={"model": r.model, "provider": r.provider, "cost_usd": r.cost_usd},
        )


def layer_chat_model(**kwargs: Any) -> Optional[LayerChatModel]:
    """The model object, or None when no provider is available (as get_llm_anthropic)."""
    if not llm.available(kwargs.get("tier", "fast")):
        return None
    return LayerChatModel(**kwargs)
