"""The research engine and session factory. Offline processes only.

    from data.research_db.session import research_session

    with research_session() as session:
        RawPriceStore(session).get_bars(...)

What building the factory checks, in order (any failure raises and no engine
is returned):

1. ``RESEARCH_DATABASE_URL`` is set and valid (``config.load_settings``).
2. It is not the production ``DATABASE_URL`` database (``guard.assert_distinct_from_production``).
3. It does not log in as the production user on the same server (least
   privilege; ``RESEARCH_DB_ALLOW_SHARED_ROLE=1`` lifts this for a local Postgres).
4. On the first session: the connected database holds no production tables
   (``guard.assert_no_production_tables``). One catalog query, once per factory.

Every session refuses tables that are not registered research tables
(``guard.install_session_guard``).

PostgreSQL sessions are opened as a good neighbour of the production database
on the same instance: a pool of ``pool_size`` (default 2) connections with no
overflow, ``application_name`` set, and ``statement_timeout``, ``lock_timeout``
and ``idle_in_transaction_session_timeout`` set as startup options, so they
hold for every statement without a round trip.

Credentials: the static pair in the URL, or, when
``RESEARCH_DB_CREDENTIALS_SECRET_ID`` is set, the pair in that Secrets Manager
secret, resolved at connect time and refreshed after a rejected login by
``app.db.credentials`` (the code path the application uses for its own
rotating credential). Only an explicit secret id is used here; the RDS
endpoint is never searched, because that finds the master secret.
"""
from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Mapping, Optional

from data.research_db import guard
from data.research_db.config import (ALLOW_SHARED_ROLE_ENV, ResearchDatabaseConfigError, ResearchDbSettings,
                                     load_settings, production_url)
from data.research_db.identity import same_server

log = logging.getLogger(__name__)


def postgres_connect_args(settings: ResearchDbSettings) -> Dict[str, Any]:
    """libpq connect parameters for a research session (pure; unit-tested without a server).

    The timeouts travel as ``options`` so they are in force from the first
    statement. A PgBouncer-style pooler rejects ``options``; the research
    worker connects to the instance directly."""
    options = " ".join([
        f"-c statement_timeout={settings.statement_timeout_ms}",
        f"-c lock_timeout={settings.lock_timeout_ms}",
        f"-c idle_in_transaction_session_timeout={settings.idle_in_tx_timeout_ms}",
    ])
    return {"connect_timeout": settings.connect_timeout_s, "application_name": settings.application_name,
            "options": options}


def engine_kwargs(settings: ResearchDbSettings) -> Dict[str, Any]:
    """Keyword arguments for ``create_engine`` (pure)."""
    if not settings.is_postgres:
        return {"hide_parameters": True}
    return {
        "pool_size": settings.pool_size, "max_overflow": settings.max_overflow,
        "pool_timeout": settings.pool_timeout_s, "pool_pre_ping": True, "pool_recycle": 1800,
        "connect_args": postgres_connect_args(settings), "hide_parameters": True,
    }


def check_settings(settings: ResearchDbSettings, production: Optional[str]) -> None:
    """Checks 2 and 3 of the module docstring. No connection is made."""
    guard.assert_distinct_from_production(settings.identity, production)
    if production and settings.is_postgres and not settings.allow_shared_role:
        from sqlalchemy.engine import make_url

        try:
            prod_user = make_url(production).username or ""
            shared = bool(settings.username) and settings.username == prod_user and same_server(
                settings.identity, production)
        except Exception:  # noqa: BLE001 - assert_distinct_from_production already parsed it
            shared = False
        if shared:
            raise ResearchDatabaseConfigError(
                "RESEARCH_DATABASE_URL logs in as the same user as DATABASE_URL on the same server. The "
                "research worker must use its own role, which has no access to the production database "
                f"(scripts/sql/research_db_provision.sql). For a local Postgres set {ALLOW_SHARED_ROLE_ENV}=1.")


def _attach_credentials(engine: Any, settings: ResearchDbSettings, env: Mapping[str, str],
                        client_factory: Any = None) -> bool:
    if not (settings.is_postgres and settings.credentials_secret_id):
        return False
    from app.db.credentials import CredentialProvider, install_dynamic_credentials

    secret_id = settings.credentials_secret_id
    region = (env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION") or "").strip() or None
    if secret_id.startswith("arn:"):
        parts = secret_id.split(":")
        if len(parts) > 3 and parts[3]:
            region = parts[3]
    provider = CredentialProvider(secret_id=secret_id, db_host="", expected_user=settings.username or None,
                                  region=region, client_factory=client_factory)
    return install_dynamic_credentials(engine, provider)


def build_engine(settings: Optional[ResearchDbSettings] = None, *, production: Optional[str] = None,
                 env: Optional[Mapping[str, str]] = None, client_factory: Any = None) -> Any:
    """A checked research engine. ``production`` is the production URL to compare
    with (default: resolved from the environment / app settings)."""
    from sqlalchemy import create_engine

    env_map = os.environ if env is None else env
    settings = settings or load_settings(env_map)
    prod = production_url(env) if production is None else production
    check_settings(settings, prod)
    engine = create_engine(settings.url, **engine_kwargs(settings))
    managed = _attach_credentials(engine, settings, env_map, client_factory)
    log.info("research engine: %s, credentials=%s", settings.identity.label(),
             "managed secret" if managed else "static")
    return engine


class ResearchSessionFactory:
    """``sessionmaker`` for the research database with the guards installed.

    Calling it returns a session; the first call verifies the connected
    database (check 4)."""

    def __init__(self, engine: Any, *, verify: bool = True) -> None:
        from sqlalchemy.orm import sessionmaker

        from data.research_db.registry import research_table_names

        self.engine = engine
        self._maker = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)
        guard.install_session_guard(self._maker, research_table_names())
        self._verify = verify
        self._verified = False
        self._lock = threading.Lock()

    def verify(self) -> None:
        with self._lock:
            if self._verified or not self._verify:
                return
            guard.assert_no_production_tables(self.engine)
            self._verified = True

    def __call__(self) -> Any:
        self.verify()
        return self._maker()


_factory: Optional[ResearchSessionFactory] = None
_factory_lock = threading.Lock()


def research_engine() -> Any:
    """The process-wide research engine (built and checked on first use)."""
    return session_factory().engine


def session_factory() -> ResearchSessionFactory:
    global _factory
    with _factory_lock:
        if _factory is None:
            _factory = ResearchSessionFactory(build_engine())
        return _factory


def reset_for_tests() -> None:
    global _factory
    with _factory_lock:
        if _factory is not None:
            _factory.engine.dispose()
        _factory = None


@contextmanager
def research_session(factory: Optional[ResearchSessionFactory] = None) -> Iterator[Any]:
    """A research session that is always closed. The caller commits."""
    session = (factory or session_factory())()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def reads_outside_transactions(session: Any) -> Iterator[Any]:
    """Run a long read-and-compute phase with NO transaction open between its statements.

    The research role ends a session that sits idle inside a transaction for longer than
    ``idle_in_transaction_session_timeout`` (60 s: ``scripts/sql/research_db_provision.sql`` and
    ``RESEARCH_DB_IDLE_IN_TX_TIMEOUT_MS``). Zone 06 builds a dataset and zone 07 trains models
    between their reads, for far longer than that. Inside this block the session's connection
    is in autocommit mode: every read is its own statement, nothing is held between them, and
    the compute in between can take as long as it needs. The reads are of pinned snapshots,
    which never change below their high-water marks, so reading them in separate statements
    loses nothing.

    Read only. The session's current transaction is committed first, and the block refuses to
    start while the session has pending writes. When it ends, the session transaction is
    closed and the connection goes back with its isolation level reset; writes go in a normal
    transaction after it."""
    if session.new or session.dirty or session.deleted:
        raise RuntimeError("reads_outside_transactions: the session has pending writes; commit them first")
    session.commit()
    session.connection(execution_options={"isolation_level": "AUTOCOMMIT"})
    try:
        yield session
    finally:
        session.rollback()
