"""Configuration of the research database connection. Environment only.

    RESEARCH_DATABASE_URL             required. PostgreSQL URL of the research database.
                                      There is NO fallback to DATABASE_URL: unset means
                                      "not configured" and every research command stops.
    RESEARCH_DB_ALLOW_SQLITE          1 = a ``sqlite:///`` RESEARCH_DATABASE_URL is accepted
                                      (local development and tests). Default off, so a
                                      leftover SQLite URL on the real worker cannot send a
                                      backfill into a local file by accident.
    RESEARCH_DB_CREDENTIALS_SECRET_ID Secrets Manager id/ARN of a secret holding
                                      {"username", "password"} of the RESEARCH role. When
                                      set, the pair is resolved at connect time and
                                      refreshed after a rejected login, by the same code the
                                      app uses for its own credential (app.db.credentials).
                                      It is never discovered from the RDS endpoint: that
                                      lookup finds the MASTER secret, which the worker must
                                      not use.
    RESEARCH_DB_ALLOW_SHARED_ROLE     1 = allow the research URL to log in as the same user
                                      as DATABASE_URL on the same server (local Postgres
                                      only). Default off.

Good-neighbour settings (the instance is shared with production):

    RESEARCH_DB_POOL_SIZE             2      connections kept open
    RESEARCH_DB_MAX_OVERFLOW          0      extra connections under load (none)
    RESEARCH_DB_POOL_TIMEOUT_S        30     wait for a pooled connection
    RESEARCH_DB_CONNECT_TIMEOUT_S     10     libpq connect timeout
    RESEARCH_DB_STATEMENT_TIMEOUT_MS  30000  server cancels a longer statement
    RESEARCH_DB_LOCK_TIMEOUT_MS       5000   server cancels a statement waiting longer for a lock
    RESEARCH_DB_IDLE_IN_TX_TIMEOUT_MS 60000  server ends a session idle inside a transaction
    RESEARCH_DB_APPLICATION_NAME      quanttrade-research-worker   (pg_stat_activity.application_name)

Blank values mean the default. A value that is not a number is an error, not a
silent default: a typo must not quietly remove a timeout.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Mapping, Optional

from data.research_db.identity import DbIdentity, identity_of

URL_ENV = "RESEARCH_DATABASE_URL"
ALLOW_SQLITE_ENV = "RESEARCH_DB_ALLOW_SQLITE"
SECRET_ID_ENV = "RESEARCH_DB_CREDENTIALS_SECRET_ID"
ALLOW_SHARED_ROLE_ENV = "RESEARCH_DB_ALLOW_SHARED_ROLE"
DEFAULT_APPLICATION_NAME = "quanttrade-research-worker"
_ON = {"1", "true", "yes", "on"}
_APP_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,63}$")


class ResearchDatabaseConfigError(RuntimeError):
    """The research database is not configured, or is configured unsafely.
    The message never contains a URL, a user name or a password."""


def _flag(env: Mapping[str, str], name: str) -> bool:
    return (env.get(name) or "").strip().lower() in _ON


def _int(env: Mapping[str, str], name: str, default: int, lo: int, hi: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ResearchDatabaseConfigError(f"{name} must be a whole number") from None
    if not lo <= value <= hi:
        raise ResearchDatabaseConfigError(f"{name}={value} is outside {lo}..{hi}")
    return value


@dataclass(frozen=True)
class ResearchDbSettings:
    url: str
    identity: DbIdentity
    username: str = ""
    credentials_secret_id: str = ""
    allow_shared_role: bool = False
    pool_size: int = 2
    max_overflow: int = 0
    pool_timeout_s: int = 30
    connect_timeout_s: int = 10
    statement_timeout_ms: int = 30000
    lock_timeout_ms: int = 5000
    idle_in_tx_timeout_ms: int = 60000
    application_name: str = DEFAULT_APPLICATION_NAME

    def __repr__(self) -> str:          # never the URL
        return f"ResearchDbSettings({self.identity.label()}, application_name={self.application_name!r})"

    @property
    def is_postgres(self) -> bool:
        return self.identity.backend == "postgresql"

    def describe(self) -> dict:
        """Safe to print: no URL, user name or secret id."""
        return {
            "database": self.identity.database, "host": self.identity.host, "port": self.identity.port,
            "backend": self.identity.backend, "application_name": self.application_name,
            "pool_size": self.pool_size, "max_overflow": self.max_overflow,
            "statement_timeout_ms": self.statement_timeout_ms, "lock_timeout_ms": self.lock_timeout_ms,
            "idle_in_tx_timeout_ms": self.idle_in_tx_timeout_ms,
            "credentials": "managed secret" if self.credentials_secret_id else "static (from the URL)",
        }


def load_settings(env: Optional[Mapping[str, str]] = None) -> ResearchDbSettings:
    """Read and validate the research settings. Fails closed.

    * no ``RESEARCH_DATABASE_URL``           -> error (no fallback to ``DATABASE_URL``)
    * a backend other than PostgreSQL/SQLite -> error
    * SQLite without ``RESEARCH_DB_ALLOW_SQLITE=1`` -> error
    * an in-memory SQLite URL                -> error (a new empty database per connection)
    """
    env = os.environ if env is None else env
    raw = (env.get(URL_ENV) or "").strip()
    if not raw:
        raise ResearchDatabaseConfigError(
            f"{URL_ENV} is not set. The research database is never assumed: there is no fallback to "
            "DATABASE_URL, because research tables must not be created in, read from or written to the "
            f"production database. Set {URL_ENV} to the research database "
            f"(for local work: a sqlite:/// file together with {ALLOW_SQLITE_ENV}=1).")
    try:
        ident = identity_of(raw)
    except ValueError:
        raise ResearchDatabaseConfigError(f"{URL_ENV} is not a valid database URL") from None
    if ident.backend not in ("postgresql", "sqlite"):
        raise ResearchDatabaseConfigError(f"{URL_ENV} must be a PostgreSQL URL (got backend {ident.backend!r})")
    if ident.backend == "sqlite":
        if not _flag(env, ALLOW_SQLITE_ENV):
            raise ResearchDatabaseConfigError(
                f"{URL_ENV} is a SQLite URL and {ALLOW_SQLITE_ENV} is not 1. SQLite is for local development "
                "only and must be asked for explicitly.")
        if ident.is_memory:
            raise ResearchDatabaseConfigError(
                f"{URL_ENV} is an in-memory SQLite database; use a file so the work plan survives the process")
    from sqlalchemy.engine import make_url

    url = make_url(raw)
    if ident.backend == "postgresql" and "+" not in url.drivername:
        url = url.set(drivername="postgresql+psycopg")       # psycopg 3, like the app
    app_name = (env.get("RESEARCH_DB_APPLICATION_NAME") or "").strip() or DEFAULT_APPLICATION_NAME
    if not _APP_NAME_RE.match(app_name):
        raise ResearchDatabaseConfigError(
            "RESEARCH_DB_APPLICATION_NAME may hold letters, digits and _ . : - only (at most 63 characters)")
    return ResearchDbSettings(
        url=url.render_as_string(hide_password=False), identity=ident, username=url.username or "",
        credentials_secret_id=(env.get(SECRET_ID_ENV) or "").strip(),
        allow_shared_role=_flag(env, ALLOW_SHARED_ROLE_ENV),
        pool_size=_int(env, "RESEARCH_DB_POOL_SIZE", 2, 1, 5),
        max_overflow=_int(env, "RESEARCH_DB_MAX_OVERFLOW", 0, 0, 3),
        pool_timeout_s=_int(env, "RESEARCH_DB_POOL_TIMEOUT_S", 30, 1, 600),
        connect_timeout_s=_int(env, "RESEARCH_DB_CONNECT_TIMEOUT_S", 10, 1, 120),
        statement_timeout_ms=_int(env, "RESEARCH_DB_STATEMENT_TIMEOUT_MS", 30000, 100, 600000),
        lock_timeout_ms=_int(env, "RESEARCH_DB_LOCK_TIMEOUT_MS", 5000, 100, 120000),
        idle_in_tx_timeout_ms=_int(env, "RESEARCH_DB_IDLE_IN_TX_TIMEOUT_MS", 60000, 1000, 3600000),
        application_name=app_name,
    )


def production_url(env: Optional[Mapping[str, str]] = None) -> str:
    """The production ``DATABASE_URL`` as this process would resolve it, or "".

    With an explicit ``env`` only that mapping is read (tests). Otherwise the
    process environment, then the application settings (which also read
    ``backend/.env``). Neither path contacts AWS."""
    if env is not None:
        return (env.get("DATABASE_URL") or "").strip()
    raw = (os.environ.get("DATABASE_URL") or "").strip()
    if raw:
        return raw
    try:
        from app.config import settings

        return (settings.DATABASE_URL or "").strip()
    except Exception:  # noqa: BLE001 - a broken app config must not hide the research error path
        return ""
