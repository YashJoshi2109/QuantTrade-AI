"""Gunicorn worker class for the API container (``--worker-class app.gunicorn_worker.QuantUvicornWorker``).

The server event loop is a stock asyncio loop unless ``UVICORN_LOOP=uvloop`` (or ``auto``) asks
otherwise. Why: using a loop-bound object (a client, a transport, a lock) from the wrong loop or
thread raises a Python exception under stock asyncio, which we can log and fix. Under uvloop the same
mistake has been killing the worker with SIGSEGV inside the loop's native code (2026-12-02 02:27 UTC
dump: the crashing frame was the loop run call itself, with no Python frame above it). At this traffic
level uvloop's throughput gain does not matter.

``http`` stays "auto" (httptools when installed). Read once at import.
"""
import os

from uvicorn.workers import UvicornWorker

_ALLOWED = {"asyncio", "uvloop", "auto"}


def resolve_loop(value=None) -> str:
    v = (value if value is not None else os.environ.get("UVICORN_LOOP", "asyncio")) or "asyncio"
    v = v.strip().lower()
    return v if v in _ALLOWED else "asyncio"


class QuantUvicornWorker(UvicornWorker):
    CONFIG_KWARGS = {"loop": resolve_loop(), "http": "auto"}
