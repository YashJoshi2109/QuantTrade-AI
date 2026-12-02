"""Database credentials resolved at connect time (RDS-managed master secret).

Why: RDS rotates the master user's password every 7 days in its own Secrets
Manager secret. The app used to carry one static ``DATABASE_URL``, so after the
rotation of 2026-12-02 every *new* connection failed with "password
authentication failed" until the owner pasted the new password by hand.

How: ``CredentialProvider`` reads ``{"username", "password"}`` from the managed
secret (explicit id, or discovered from the RDS endpoint), caches it, and
refreshes it on a TTL and on demand. ``install_dynamic_credentials`` hooks the
SQLAlchemy ``do_connect`` event so every NEW DBAPI connection gets the current
pair; pooled connections that are already open keep working because PostgreSQL
validates the password only at login. If a login is rejected for
authentication, the hook refreshes once (single flight) and retries once.

Rules this module keeps:
  * No AWS call in local development, tests or CI (``APP_ENV`` guard, only
    PostgreSQL URLs, only RDS hosts unless an explicit secret id is set).
  * Secret material is never logged, returned or put in an exception message.
    Only the secret's existence, the error class and timestamps are exposed.
  * Any failure falls back to the static credentials in ``DATABASE_URL``.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# How long a fetched pair is trusted before the next connect refreshes it.
CREDENTIAL_TTL_S = 300.0
# An auth failure may trigger a Secrets Manager call at most this often.
MIN_REFRESH_INTERVAL_S = 10.0
# After a failed fetch or discovery, wait this long before trying again.
FETCH_RETRY_S = 30.0
# Each kind of log line is emitted at most once per this interval.
LOG_INTERVAL_S = 60.0

# invalid_password, invalid_authorization_specification
AUTH_SQLSTATES = frozenset({"28P01", "28000"})
_DEV_ENVS = {"development", "dev", "local"}
_OFF_VALUES = {"0", "false", "off", "no"}

SOURCE_STATIC = "static"
SOURCE_MANAGED = "managed secret"


@dataclass(frozen=True)
class Credentials:
    username: str
    password: str = field(repr=False)

    def pair(self) -> Tuple[str, str]:
        return (self.username, self.password)


# ── failure classification ───────────────────────────────────────────────

def _unwrap(exc: BaseException) -> BaseException:
    """SQLAlchemy wraps the driver error in ``.orig``."""
    return getattr(exc, "orig", None) or exc


def is_auth_failure(exc: BaseException) -> bool:
    """True when the server rejected the login (bad password / authorization).

    psycopg 3 does not set ``sqlstate`` on errors raised while connecting (the
    failure comes from libpq's connection state, not a query result), so the
    SQLSTATE is checked first and a narrow message match is the fallback.
    """
    e = _unwrap(exc)
    state = getattr(e, "sqlstate", None) or getattr(getattr(e, "diag", None), "sqlstate", None)
    if state:
        return state in AUTH_SQLSTATES
    return "authentication failed" in str(e).lower()


def classify_db_failure(exc: BaseException) -> str:
    """``auth_failed`` | ``unreachable`` | ``error`` for status output."""
    if is_auth_failure(exc):
        return "auth_failed"
    e = _unwrap(exc)
    if type(e).__name__ == "OperationalError" or isinstance(e, OSError):
        return "unreachable"
    return "error"


# ── provider ─────────────────────────────────────────────────────────────

def _iso(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds")


class CredentialProvider:
    """Thread-safe cache of the managed secret's (username, password)."""

    def __init__(self, *, secret_id: Optional[str] = None, db_host: str = "",
                 expected_user: Optional[str] = None, region: Optional[str] = None,
                 client_factory: Optional[Callable[[str], Any]] = None,
                 clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time,
                 ttl_s: float = CREDENTIAL_TTL_S,
                 min_refresh_s: float = MIN_REFRESH_INTERVAL_S,
                 retry_s: float = FETCH_RETRY_S):
        self._secret_id = (secret_id or "").strip() or None
        self._host = (db_host or "").strip().lower()
        self._expected_user = expected_user
        self._region = region
        self._client_factory = client_factory or self._default_client_factory
        self._clock, self._wall = clock, wall
        self._ttl, self._min_refresh, self._retry = ttl_s, min_refresh_s, retry_s

        self._state = threading.Lock()      # guards the fields below
        self._fetch_lock = threading.Lock()  # single flight for network calls
        self._creds: Optional[Credentials] = None
        self._good: Optional[Credentials] = None
        self._version: Optional[str] = None
        self._generation = 0
        self._last_attempt: Optional[float] = None
        self._last_attempt_ok = True
        self._refreshed_wall: Optional[float] = None
        self._last_error: Optional[str] = None
        self._no_secret = False             # discovery finished with no match
        self._clients: Dict[str, Any] = {}
        self._log_last: Dict[str, float] = {}

    # -- public --------------------------------------------------------

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def last_good(self) -> Optional[Credentials]:
        return self._good

    def current(self) -> Optional[Credentials]:
        """The pair to try first, or None meaning "use the static URL".

        Refreshes when the TTL has passed. Only one thread does the network
        call; others keep using the cached pair. Without any cached pair the
        callers wait for the first fetch (bounded by the client timeouts).
        """
        if self._no_secret:
            return None
        if self._is_due(self._clock(), forced=False):
            self._refresh(forced=False, seen_generation=None, blocking=self._creds is None)
        return self._creds

    def snapshot(self) -> Tuple[Optional[Credentials], int]:
        """``current()`` plus the generation it belongs to, read together, so a
        later auth failure can tell whether someone refreshed in between."""
        self.current()
        with self._state:
            return self._creds, self._generation

    def refresh_after_auth_failure(self, seen_generation: int) -> Optional[Credentials]:
        """Called by the connect hook after the server rejected a login.

        Threads that failed at the same moment share one fetch: the first does
        it, the rest see the generation moved on and reuse the result.
        """
        self._log("auth_refresh", logging.WARNING,
                  "db credentials: authentication failure on connect; refreshing from Secrets Manager")
        self._refresh(forced=True, seen_generation=seen_generation, blocking=True)
        return self._creds

    def mark_good(self, creds: Credentials) -> None:
        self._good = creds

    def status(self) -> Dict[str, Any]:
        """Public-safe description. Never contains the secret id or any value."""
        with self._state:
            managed = self._creds is not None
            return {
                "source": SOURCE_MANAGED if managed else SOURCE_STATIC,
                "refreshed_at": _iso(self._refreshed_wall),
                "last_error": self._last_error,
            }

    # -- internals -----------------------------------------------------

    def _is_due(self, now: float, forced: bool) -> bool:
        with self._state:
            last = self._last_attempt
            if last is None:
                return True
            age = now - last
            if forced:
                return age >= self._min_refresh
            if self._creds is not None and self._last_attempt_ok:
                return age >= self._ttl
            return age >= self._retry

    def _refresh(self, *, forced: bool, seen_generation: Optional[int], blocking: bool) -> None:
        if not self._fetch_lock.acquire(blocking=blocking):
            return  # another thread is refreshing; keep the cached pair
        try:
            if seen_generation is not None and self._generation != seen_generation:
                return  # someone refreshed since the caller looked
            if not self._is_due(self._clock(), forced):
                return
            self._fetch()
        finally:
            self._fetch_lock.release()

    def _fetch(self) -> None:
        try:
            secret_id = self._resolve_secret_id()
            if secret_id is None:
                self._record_attempt(ok=True)
                return
            resp = self._client("secretsmanager").get_secret_value(SecretId=secret_id)
            data = json.loads(resp["SecretString"])
            user, password = data["username"], data["password"]
            if not (isinstance(user, str) and isinstance(password, str) and user and password):
                raise ValueError("secret has no username/password")
            version = resp.get("VersionId")
        except Exception as e:  # noqa: BLE001 - class name only: messages can carry the secret id
            self._record_attempt(ok=False, error=type(e).__name__)
            self._log("failed", logging.WARNING,
                      "db credentials: refresh failed (%s); keeping previous credentials", type(e).__name__)
            return
        if self._expected_user is not None and user != self._expected_user:
            # The URL's user is not the master user (for example a dedicated app
            # user): never replace its credentials with the master's.
            self._record_attempt(ok=False, error="UsernameMismatch")
            self._log("failed", logging.WARNING,
                      "db credentials: refresh failed (UsernameMismatch); using static credentials")
            return
        creds = Credentials(user, password)
        with self._state:
            first = self._creds is None
            changed = (version != self._version) if version else (self._creds != creds)
            self._creds, self._version = creds, version
            self._generation += 1
        self._record_attempt(ok=True)
        if first:
            self._log("changed", logging.INFO, "db credentials: loaded from the managed secret")
        elif changed:
            self._log("changed", logging.INFO,
                      "db credentials changed (secret version change detected); new connections use them")

    def _record_attempt(self, *, ok: bool, error: Optional[str] = None) -> None:
        with self._state:
            self._last_attempt = self._clock()
            self._last_attempt_ok = ok
            self._last_error = None if ok else error
            if ok:
                self._refreshed_wall = self._wall()

    def _resolve_secret_id(self) -> Optional[str]:
        if self._secret_id:
            return self._secret_id
        if not self._host:
            self._no_secret = True
            return None
        paginator = self._client("rds").get_paginator("describe_db_instances")
        for page in paginator.paginate():
            for inst in page.get("DBInstances", []):
                address = ((inst.get("Endpoint") or {}).get("Address") or "").lower()
                if address == self._host:
                    arn = (inst.get("MasterUserSecret") or {}).get("SecretArn")
                    if arn:
                        self._secret_id = arn
                        return arn
                    break
        self._no_secret = True  # a clean "no match" is final; errors above are retried
        return None

    def _client(self, service: str) -> Any:
        c = self._clients.get(service)
        if c is None:
            c = self._clients[service] = self._client_factory(service)
        return c

    def _default_client_factory(self, service: str) -> Any:
        import boto3
        from botocore.config import Config

        return boto3.client(service, region_name=self._region or "us-east-2",
                            config=Config(connect_timeout=3, read_timeout=5,
                                          retries={"max_attempts": 2, "mode": "standard"}))

    def _log(self, kind: str, level: int, msg: str, *args: Any) -> None:
        now = self._clock()
        with self._state:
            last = self._log_last.get(kind)
            if last is not None and now - last < LOG_INTERVAL_S:
                return
            self._log_last[kind] = now
        logger.log(level, msg, *args)


# ── the connect hook ─────────────────────────────────────────────────────

def connect_with_rotation(provider: CredentialProvider, dialect: Any, cargs: Any, cparams: Dict[str, Any]) -> Any:
    """Open one DBAPI connection with the current credentials.

    On an authentication failure: refresh once, retry with the refreshed pair,
    then with the last pair known to work (the secret can be ahead of the
    server, or the other way round, while a rotation completes). At most three
    attempts in total, never a loop; if all are rejected the first error is
    raised unchanged.
    """
    creds, generation = provider.snapshot()
    first = dict(cparams)
    if creds is not None:
        first["user"], first["password"] = creds.username, creds.password
    try:
        conn = dialect.connect(*cargs, **first)
    except Exception as exc:  # noqa: BLE001
        if not is_auth_failure(exc):
            raise
        tried = {(first.get("user"), first.get("password"))}
        for cand in (provider.refresh_after_auth_failure(generation), provider.last_good):
            if cand is None or cand.pair() in tried:
                continue
            tried.add(cand.pair())
            retry = dict(cparams)
            retry["user"], retry["password"] = cand.username, cand.password
            try:
                conn = dialect.connect(*cargs, **retry)
            except Exception as exc2:  # noqa: BLE001
                if is_auth_failure(exc2):
                    continue
                raise
            provider.mark_good(cand)
            return conn
        raise
    if creds is not None:
        provider.mark_good(creds)
    return conn


_instrumented: "weakref.WeakSet[Any]" = weakref.WeakSet()
_active_provider: Optional[CredentialProvider] = None


def install_dynamic_credentials(engine: Any, provider: CredentialProvider) -> bool:
    """Register the ``do_connect`` hook. PostgreSQL engines only."""
    if engine.dialect.name != "postgresql":
        return False
    from sqlalchemy import event

    @event.listens_for(engine, "do_connect")
    def _do_connect(dialect, conn_rec, cargs, cparams):  # noqa: ANN001
        return connect_with_rotation(provider, dialect, cargs, cparams)

    _instrumented.add(engine)
    return True


def is_instrumented(engine: Any) -> bool:
    return engine in _instrumented


# ── configuration ────────────────────────────────────────────────────────

def build_provider(database_url: str, *, env: Optional[Dict[str, str]] = None,
                   client_factory: Optional[Callable[[str], Any]] = None,
                   clock: Callable[[], float] = time.monotonic) -> Optional[CredentialProvider]:
    """A provider for this URL, or None meaning "static credentials, no AWS".

    Read at call time and tolerant of blank values:
      DB_DYNAMIC_CREDENTIALS   0/false/off/no forces static (kill switch)
      DB_CREDENTIALS_SECRET_ID explicit ARN or name of the managed secret
    Without an explicit id the RDS instance is discovered by endpoint match.
    """
    env = os.environ if env is None else env
    if not database_url or not database_url.startswith("postgresql"):
        return None
    if (env.get("APP_ENV") or "").strip().lower() in _DEV_ENVS:
        return None
    if (env.get("DB_DYNAMIC_CREDENTIALS") or "").strip().lower() in _OFF_VALUES:
        return None
    from sqlalchemy.engine import make_url

    url = make_url(database_url)
    host = (url.host or "").lower()
    explicit = (env.get("DB_CREDENTIALS_SECRET_ID") or "").strip()
    if not explicit and "rds.amazonaws.com" not in host:
        return None  # local or non-RDS database: nothing to discover
    region = (env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION") or "").strip() or None
    if explicit.startswith("arn:"):
        parts = explicit.split(":")
        if len(parts) > 3 and parts[3]:
            region = parts[3]
    return CredentialProvider(secret_id=explicit or None, db_host=host, expected_user=url.username,
                              region=region, client_factory=client_factory, clock=clock)


def attach_to_engine(engine: Any, database_url: str) -> bool:
    """Build the provider from the environment and hook the engine. The first
    engine attached becomes the one the status probe describes."""
    global _active_provider
    if engine.dialect.name != "postgresql":
        return False
    provider = build_provider(database_url)
    if provider is None:
        return False
    if not install_dynamic_credentials(engine, provider):
        return False
    if _active_provider is None:
        _active_provider = provider
    return True


def describe() -> Dict[str, Any]:
    """Public-safe credential status for probes. Never includes secret values or ids."""
    if _active_provider is None:
        return {"source": SOURCE_STATIC, "refreshed_at": None, "last_error": None}
    return _active_provider.status()
