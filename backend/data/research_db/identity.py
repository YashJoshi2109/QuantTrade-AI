"""Which database does a URL point at? Host, port and database name, normalised.

Pure functions, no connection is made. Credentials, the driver (``+psycopg``)
and query options are not part of the identity:

    postgresql://app:pw@DB.Example.com/quant
    postgresql+psycopg://other:pw2@db.example.com.:5432/quant?sslmode=require

are the same database. Rules:

* scheme: ``postgres`` and ``postgresql`` with any driver are one backend
* host: lower-cased, a trailing dot and IPv6 brackets removed; ``localhost``,
  ``127.0.0.1``, ``::1``, ``0.0.0.0`` and an empty host (a unix socket) are one
  host; a libpq ``?host=`` query parameter is used when the URL has no host
* port: the backend default (5432) when absent; ``?port=`` is honoured
* database: as written (PostgreSQL names are case-sensitive once quoted); a
  libpq ``?dbname=`` is honoured; an absent name is libpq's default, the user name
* SQLite: the resolved absolute path of the file; an in-memory database is
  never equal to anything, itself included

What this cannot see: two different host names that reach the same server (a
DNS alias, an SSH tunnel on localhost, a proxy). ``data.research_db.guard``
adds a check against the tables actually present for that reason.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Optional

_LOOPBACK = frozenset({"", "localhost", "127.0.0.1", "::1", "0.0.0.0"})
_DEFAULT_PORTS = {"postgresql": 5432, "mysql": 3306}
MEMORY = ":memory:"


@dataclass(frozen=True)
class DbIdentity:
    backend: str
    host: str
    port: Optional[int]
    database: str

    @property
    def is_memory(self) -> bool:
        return self.backend == "sqlite" and self.database == MEMORY

    def label(self) -> str:
        """Database name and host only. Never a user name or a password."""
        if self.backend == "sqlite":
            return f"sqlite database {self.database}"
        port = f":{self.port}" if self.port else ""
        return f"{self.backend} database {self.database!r} on {self.host}{port}"


def _first(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    return str(value or "").strip()


def identity_of(url: Any) -> DbIdentity:
    """Identity of a SQLAlchemy URL (string or ``URL``). Raises ``ValueError`` when it cannot be parsed."""
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    try:
        u = make_url(url)
    except (ArgumentError, AttributeError, TypeError, ValueError):
        # The text may hold a password: never echo it, and drop the cause that quotes it.
        raise ValueError("not a database URL") from None
    backend = u.drivername.split("+", 1)[0].lower()
    if backend == "postgres":
        backend = "postgresql"
    if backend == "sqlite":
        db = (u.database or "").strip()
        if not db or db == MEMORY or "mode=memory" in db or _first(u.query.get("mode")) == "memory":
            return DbIdentity("sqlite", "", None, MEMORY)
        if db.startswith("file:"):
            db = db[5:].split("?", 1)[0]
        return DbIdentity("sqlite", "", None, os.path.realpath(os.path.abspath(db)))
    host = (u.host or _first(u.query.get("host"))).lower().rstrip(".").strip("[]")
    if host in _LOOPBACK or host.startswith("/"):          # a unix-socket directory is this machine
        host = "localhost"
    port = u.port
    if port is None:
        raw = _first(u.query.get("port"))
        port = int(raw) if raw.isdigit() else _DEFAULT_PORTS.get(backend)
    database = (u.database or _first(u.query.get("dbname")) or u.username or "").strip()
    return DbIdentity(backend, host, port, database)


def same_database(a: Any, b: Any) -> bool:
    """True when two URLs (or identities) name the same logical database."""
    ia = a if isinstance(a, DbIdentity) else identity_of(a)
    ib = b if isinstance(b, DbIdentity) else identity_of(b)
    if ia.is_memory or ib.is_memory:
        return False
    return ia == ib


def same_server(a: Any, b: Any) -> bool:
    """Same backend, host and port (the databases may differ)."""
    ia = a if isinstance(a, DbIdentity) else identity_of(a)
    ib = b if isinstance(b, DbIdentity) else identity_of(b)
    return ia.backend != "sqlite" and (ia.backend, ia.host, ia.port) == (ib.backend, ib.host, ib.port)
