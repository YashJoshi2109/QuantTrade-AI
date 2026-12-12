"""Per-request trace: stage timings, tool calls, retrieved doc ids, model, usage.

Emitted as ONE structured log line (logger ``copilot.trace``) per request.  No
PII beyond the numeric user id (the question text is not logged; only its
length).  Optional exporters, enabled by env and only if the package is
installed:
  COPILOT_OTEL=1          -> an OpenTelemetry span with the trace as attributes
  LANGFUSE_PUBLIC_KEY=... -> a Langfuse trace (langfuse SDK)
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger("copilot.trace")


def _install_trace_handler() -> None:
    """One stdout line per request -> docker logs. The trace logger owns its handler (propagate=False)
    whatever the root logger looks like, so COPILOT_TRACE_LEVEL and the format behave the same whether
    this module is imported before or after app.logging_setup.configure_logging(); the redaction filter is
    attached to that handler because the root handler never sees these records."""
    from app.logging_setup import attach_redaction
    if not any(getattr(h, "_qt_copilot_trace", False) for h in logger.handlers):
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(asctime)s %(name)s %(message)s"))
        h._qt_copilot_trace = True       # type: ignore[attr-defined]
        logger.addHandler(h)
    for h in logger.handlers:
        if getattr(h, "_qt_copilot_trace", False):
            attach_redaction(h)
    level = os.getenv("COPILOT_TRACE_LEVEL", "INFO").strip().upper()
    lv = logging.getLevelName(level)
    logger.setLevel(lv if isinstance(lv, int) else logging.INFO)
    logger.propagate = False


_install_trace_handler()


_CURRENT: "contextvars.ContextVar[Optional[Trace]]" = contextvars.ContextVar("copilot_trace", default=None)


def note_retrieval(path: str) -> None:
    """Record which filing-retrieval path served this request ("vector",
    "bm25_fallback", "bm25_live" ...); a no-op outside a copilot request."""
    t = _CURRENT.get()
    if t is not None:
        paths = t.data.setdefault("retrieval_paths", [])
        if path not in paths:
            paths.append(path)


class Trace:
    def __init__(self, request_id: str, user_id: Optional[int]):
        self.t0 = time.perf_counter()
        self.data: Dict[str, Any] = {"request_id": request_id, "user_id": user_id,
                                     "stages_ms": {}, "tools": [], "doc_ids": [],
                                     "llm_calls": 0, "rounds": 0,
                                     "usage": {"input_tokens": 0, "output_tokens": 0,
                                               "cache_read_tokens": 0, "cache_write_tokens": 0}}
        _CURRENT.set(self)

    def usage(self, msg: Any) -> None:
        """Add one model turn's provider usage (uncached in / out / cache read / write)."""
        try:
            from app.services.ai_guard import usage_breakdown_from_langchain
            u = usage_breakdown_from_langchain(msg)
        except Exception:  # noqa: BLE001 — usage accounting never breaks a request
            return
        d = self.data["usage"]
        d["input_tokens"] += u.input_tokens
        d["output_tokens"] += u.output_tokens
        d["cache_read_tokens"] += u.cache_read_tokens
        d["cache_write_tokens"] += u.cache_write_tokens

    @contextlib.contextmanager
    def stage(self, name: str):
        t = time.perf_counter()
        try:
            yield
        finally:
            self.data["stages_ms"][name] = self.data["stages_ms"].get(name, 0) + int((time.perf_counter() - t) * 1000)

    def mark(self, name: str) -> None:
        """Time from request start to an event (e.g. first_token)."""
        self.data["stages_ms"].setdefault(name, int((time.perf_counter() - self.t0) * 1000))

    def tool(self, name: str, args: Dict[str, Any], ms: int, ok: bool, n_facts: int) -> None:
        self.data["tools"].append({"name": name, "args": args, "ms": ms, "ok": ok, "facts": n_facts})

    def docs(self, ids: List[str]) -> None:
        for i in ids:
            if i not in self.data["doc_ids"]:
                self.data["doc_ids"].append(i)

    def set(self, **kw: Any) -> None:
        self.data.update(kw)

    def finish(self) -> Dict[str, Any]:
        self.data["stages_ms"]["total"] = int((time.perf_counter() - self.t0) * 1000)
        logger.info(json.dumps(self.data, default=str, separators=(",", ":")))
        _export(self.data)
        try:  # admin console AI observability (no prompt / answer text)
            from app.services.admin_metrics import record_copilot_trace
            record_copilot_trace(self.data)
        except Exception:  # noqa: BLE001
            pass
        return self.data


def _export(data: Dict[str, Any]) -> None:
    if os.getenv("COPILOT_OTEL") == "1":
        try:
            from opentelemetry import trace as ot
            with ot.get_tracer("quanttrade.copilot").start_as_current_span("copilot.request") as span:
                for k, v in data.items():
                    span.set_attribute(f"copilot.{k}", v if isinstance(v, (str, int, float, bool)) else json.dumps(v, default=str))
        except Exception as e:  # exporter problems never break a request
            logger.debug("otel export skipped: %s", e)
    if os.getenv("LANGFUSE_PUBLIC_KEY"):
        try:
            from langfuse import Langfuse  # type: ignore
            Langfuse().trace(name="copilot.request", id=data.get("request_id"),
                             user_id=str(data.get("user_id")), metadata=data)
        except Exception as e:
            logger.debug("langfuse export skipped: %s", e)
