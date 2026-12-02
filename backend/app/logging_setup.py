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
import sys
from typing import Optional

_MARK = "_qt_app_handler"
FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# Libraries that log at INFO on every request / job / call. Their WARNING and above still show.
QUIET_LOGGERS = (
    "httpx", "httpcore", "urllib3", "apscheduler", "yfinance", "peewee", "sqlalchemy.engine",
    "botocore", "boto3", "s3transfer", "asyncio", "websockets", "hpack", "multipart", "PIL",
    "matplotlib", "fsspec", "filelock", "openai", "anthropic",
)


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
    root.setLevel(lvl)
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(max(lvl, logging.WARNING))
    return lvl
