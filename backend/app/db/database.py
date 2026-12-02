"""
Database connection and session management
"""
from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from app.config import settings

# libpq connect timeout (seconds) so a black-holed network cannot hold a connection
# attempt (and the thread behind it) for the OS TCP timeout. DB_CONNECT_TIMEOUT_S
# overrides it (blank = default, 0 = none).
DEFAULT_CONNECT_TIMEOUT_S = 5


def build_connect_args(database_url: str, env=None) -> dict:
    """Driver connect args for the app engine. PostgreSQL URLs only."""
    import os

    env = os.environ if env is None else env
    args: dict = {}
    if not database_url.startswith("postgresql"):
        return args
    # Server-side cap per statement (ms; 0 disables). One runaway query must not
    # pin a pooled connection for minutes while every other request queues.
    stmt_timeout_ms = int(env.get("DB_STATEMENT_TIMEOUT_MS", "60000") or 0)
    # PgBouncer-style poolers (Neon "-pooler" hosts) reject the `options` startup parameter.
    if stmt_timeout_ms > 0 and "pooler" not in database_url:
        args["options"] = f"-c statement_timeout={stmt_timeout_ms}"
    raw = (env.get("DB_CONNECT_TIMEOUT_S") or "").strip()
    try:
        timeout = int(raw) if raw else DEFAULT_CONNECT_TIMEOUT_S
    except ValueError:
        timeout = DEFAULT_CONNECT_TIMEOUT_S
    if timeout > 0:
        args["connect_timeout"] = timeout
    return args


# Lazily create engine only when DATABASE_URL is set (allows /health to work without DB)
engine = None
SessionLocal = None

if settings.DATABASE_URL:
    database_url = settings.DATABASE_URL
    if database_url.startswith("postgresql://") and "+psycopg" not in database_url:
        database_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)
    import os
    from urllib.parse import urlsplit

    # Local development must never talk to a shared/prod database: a local run
    # would hold prod connections and write prod rows. APP_ENV=development
    # (set by docker-compose.dev.yml and backend/.env.local.example) enforces it.
    _LOCAL_DB_HOSTS = {"localhost", "127.0.0.1", "::1", "postgres", "db", "host.docker.internal"}
    _db_host = (urlsplit(database_url).hostname or "").lower()
    if (
        os.environ.get("APP_ENV", "").lower() in {"development", "dev", "local"}
        and _db_host not in _LOCAL_DB_HOSTS
        and os.environ.get("ALLOW_REMOTE_DB") != "1"
    ):
        raise RuntimeError(
            f"APP_ENV=development but DATABASE_URL points at remote host {_db_host!r}. "
            "Use the local Postgres from docker-compose.dev.yml (see docs/LOCAL_DEV.md), "
            "or set ALLOW_REMOTE_DB=1 if you really mean it."
        )

    _connect_args = build_connect_args(database_url)
    engine = create_engine(
        database_url,
        pool_pre_ping=True,
        # 10 + 30 = 40 = anyio's default threadpool size: every sync handler
        # thread can hold a session without starving the others.
        pool_size=int(os.environ.get("DB_POOL_SIZE", "10")),
        max_overflow=int(os.environ.get("DB_MAX_OVERFLOW", "30")),
        pool_recycle=1800,  # Recycle connections after 30min (PostgreSQL idle timeout)
        # Fail fast when the pool is exhausted instead of stacking 30s waits.
        pool_timeout=int(os.environ.get("DB_POOL_TIMEOUT", "10")),
        connect_args=_connect_args,
        echo=settings.DEBUG,
        # Bound parameters (which can include sealed credentials) never reach logs or errors.
        hide_parameters=True,
    )
    # Resolve the user/password at connect time from the RDS-managed secret so a
    # rotation (every 7 days) cannot lock the app out (outage 2026-12-02). With no
    # managed secret, in development, or with DB_DYNAMIC_CREDENTIALS=0 this does
    # nothing and the static credentials in DATABASE_URL are used, as before.
    try:
        from app.db.credentials import attach_to_engine

        attach_to_engine(engine, database_url)
    except Exception as _cred_err:  # never block startup on credential plumbing
        import logging

        logging.getLogger(__name__).warning("dynamic db credentials unavailable (%s)", type(_cred_err).__name__)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db():
    """Dependency for getting database session"""
    if SessionLocal is None:
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail="Database not configured (DATABASE_URL missing)")
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
