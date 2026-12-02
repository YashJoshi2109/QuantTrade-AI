"""Application logging: INFO lines from ``app.*`` reach the container log.

Nothing in the API ever configured the root logger, so it kept Python's default level (WARNING) and
no handler: every ``logger.info`` from our modules was dropped, WARNING and above were printed by the
"last resort" handler. uvicorn and gunicorn only configure their own loggers (``uvicorn.*``,
``gunicorn.*``), which is why access lines appeared while ``market_snapshot: pass ...`` did not, in a
container run with LOG_LEVEL=INFO (that variable was read by settings and nothing else).

``configure_logging`` makes LOG_LEVEL real: one stream handler on the root logger, root level from
LOG_LEVEL, and third-party libraries that log one INFO line per call held at WARNING so turning the
level on does not flood the log. Idempotent; never touches handlers it did not add.
"""
from __future__ import annotations

import logging
import os
import re
import sys
from typing import Optional

_MARK = "_qt_app_handler"
FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# Libraries that log at INFO on every request / job / call. Their WARNING and above still show.
QUIET_LOGGERS = (
    "httpx", "httpcore", "urllib3", "apscheduler", "yfinance", "peewee", "sqlalchemy.engine",
    "botocore", "boto3", "s3transfer", "asyncio", "websockets", "hpack", "multipart", "PIL",
    "matplotlib", "fsspec", "filelock", "openai", "anthropic",
    "langchain", "langchain_core", "langchain_community", "langchain_anthropic", "langchain_openai",
    "sentence_transformers", "transformers", "huggingface_hub", "stripe", "redis", "sqlalchemy.pool",
    "google", "celery", "kombu",
)

# ── redaction ──────────────────────────────────────────────────────────────
# INFO is on for the whole application, so every record that reaches a handler passes through
# RedactingFilter first: provider keys, tokens, passwords, database credentials and email addresses
# never reach the container log, whatever a call site interpolates (exception text included).
MASK = "***"
# Every quantifier is bounded, so the cost of a scan is linear in the text: a hostile message (one huge line of
# "a.a.a.a...@" or "a-a-a-...key") cannot hold the event loop. Text beyond MAX_SCAN_CHARS is cut.
MAX_SCAN_CHARS = 16 * 1024
_NAME = (r"[\w.\-]{0,40}?(?:api[_\-]?key|apikey|access[_\-]?token|auth[_\-]?token|token|secret|passwd|password"
         r"|signature|key)")
_RE_PARAM = re.compile(r"(?<![\w\-.])(" + _NAME + r")(\s*=\s*)(?:\"[^\"]{0,512}\"|'[^']{0,512}'|[^\s&\"'<>,;)\]]{1,512})", re.I)
_RE_JSON = re.compile(r"([\"'])(" + _NAME + r")\1(\s*:\s*)(?:\"[^\"]{0,512}\"|'[^']{0,512}')", re.I)
_RE_BEARER = re.compile(r"\b(bearer)\s+[A-Za-z0-9._~+/=\-]{6,512}", re.I)
_RE_PREFIX = re.compile(r"(?<![A-Za-z0-9])((?:sk-ant-|sk-|pk_live_|sk_live_|rk_live_|whsec_)[A-Za-z0-9_\-]{8,200})")
_RE_AWS = re.compile(r"(?<![A-Za-z0-9])((?:AKIA|ASIA)[A-Z0-9]{12,40})")
_RE_DBURL = re.compile(r"\b([a-z][a-z0-9+.\-]{0,15}://[^\s:/@\"']{1,128}):([^\s@/\"']{1,128})@", re.I)
_RE_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+\-])([A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]{0,63}@"
                       r"([A-Za-z0-9\-]{1,63}(?:\.[A-Za-z0-9\-]{1,63}){0,6}\.[A-Za-z]{2,24})")
# A message with none of these (case-insensitive) cannot contain anything the patterns look for.
_TRIGGERS = ("key", "token", "secret", "password", "passwd", "signature", "bearer", "sk-", "pk_live", "sk_live",
             "rk_live", "whsec_", "akia", "asia", "://", "@")


def redact(text: str) -> str:
    """Mask credentials and email addresses in ``text``; unchanged when there is nothing to mask."""
    if not text:
        return text
    if len(text) > MAX_SCAN_CHARS:
        return redact(text[:MAX_SCAN_CHARS]) + f" ...[truncated {len(text) - MAX_SCAN_CHARS} chars]"
    low = text.lower()
    if not any(t in low for t in _TRIGGERS):
        return text
    text = _RE_DBURL.sub(lambda m: f"{m.group(1)}:{MASK}@", text)
    text = _RE_JSON.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(1)}{m.group(3)}\"{MASK}\"", text)
    text = _RE_PARAM.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", text)
    text = _RE_BEARER.sub(lambda m: f"{m.group(1)} {MASK}", text)
    text = _RE_PREFIX.sub(lambda m: m.group(1).split("_", 1)[0] + "_" + MASK if "_" in m.group(1)[:9]
                          else m.group(1)[:3] + MASK, text)
    text = _RE_AWS.sub(lambda m: m.group(1)[:4] + MASK, text)
    text = _RE_EMAIL.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", text)
    return text


class RedactingFilter(logging.Filter):
    """Masks the formatted message, the arguments and the exception / stack text of a record. Never raises:
    on any error the record is let through with a fixed placeholder instead of its text."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            clean = redact(msg)
            if clean is not msg and clean != msg:
                record.msg, record.args = clean, ()
            if record.exc_info and record.exc_info[0] is not None and not record.exc_text:
                record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            elif record.exc_text:
                record.exc_text = redact(record.exc_text)
            if record.stack_info:
                record.stack_info = redact(record.stack_info)
        except Exception:  # noqa: BLE001
            record.msg, record.args = f"[log message withheld: redaction failed in {record.name}]", ()
            record.exc_info, record.exc_text, record.stack_info = None, None, None
        return True


def attach_redaction(handler: logging.Handler) -> logging.Handler:
    """Add the filter to a handler once (for loggers with propagate=False that carry their own handler)."""
    if not any(isinstance(f, RedactingFilter) for f in handler.filters):
        handler.addFilter(RedactingFilter())
    return handler


def resolve_level(value: Optional[str] = None) -> int:
    name = (value if value is not None else os.environ.get("LOG_LEVEL", "INFO") or "INFO").strip().upper()
    level = logging.getLevelName(name)
    return level if isinstance(level, int) else logging.INFO


def configure_logging(level: Optional[str] = None, stream=None) -> int:
    """Install the root handler once and apply the level; returns the numeric level."""
    lvl = resolve_level(level)
    root = logging.getLogger()
    handler = next((h for h in root.handlers if getattr(h, _MARK, False)), None)
    if handler is None:
        handler = logging.StreamHandler(stream or sys.stderr)
        handler.setFormatter(logging.Formatter(FORMAT))
        setattr(handler, _MARK, True)
        root.addHandler(handler)
    attach_redaction(handler)
    root.setLevel(lvl)
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(max(lvl, logging.WARNING))
    return lvl


def mask_email(email: object) -> str:
    """j***@example.com: for the few log lines that name a recipient."""
    return redact(str(email)) if "@" in str(email) else "***"


def exc_summary(exc: BaseException) -> str:
    """Exception class and HTTP status only. The message of an httpx / requests / SDK error carries the
    full request URL (query-string credentials included), so call sites log this instead of ``str(exc)``."""
    status = getattr(getattr(exc, "response", None), "status_code", None) or getattr(exc, "status_code", None)
    return type(exc).__name__ + (f" status={status}" if isinstance(status, int) else "")
