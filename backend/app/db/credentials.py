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
  * The connect path never waits on AWS while it holds a usable credential: it
    uses the cached managed pair (even past its TTL) or the static URL pair.
    Fetches run in a short-lived daemon thread. Only a login the server REJECTED
    waits for a fetch, for at most ``AUTH_WAIT_S``. So adding Secrets Manager can
    not make the database less available than the static URL was.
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

# At DEBUG, botocore logs parsed response bodies, which include SecretString.
for _noisy in ("botocore", "boto3", "urllib3"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

# How long a fetched pair is trusted before the next connect refreshes it.
CREDENTIAL_TTL_S = 300.0
# A rejected login may start a forced refresh at most this often.
MIN_REFRESH_INTERVAL_S = 3.0
# After failed fetches the background refresh backs off 30 s, 60 s, 2 min, then 5 min.
FETCH_BACKOFF_S = (30.0, 60.0, 120.0, 300.0)
FETCH_RETRY_S = FETCH_BACKOFF_S[0]
# A fetch thread in flight longer than this is presumed hung and abandoned (it is a daemon).
FETCH_WATCHDOG_S = 30.0
# While this many abandoned fetch threads are still alive (hung), no NEW background
# fetch starts, so a hanging DNS or network cannot leak threads without bound.
MAX_ABANDONED_THREADS = 3
# With the cap hit and the threads still hung, one new background fetch is allowed this often.
HUNG_COOLOFF_S = 600.0
# Refreshes failing for longer than this make the status probe report "degraded".
REFRESH_DEGRADED_AFTER_S = 1800.0
# Only a rejected login ever waits on AWS, and never longer than this in total.
AUTH_WAIT_S = 5.0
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


_NETWORK_HINTS = ("refused", "timeout", "timed out", "could not translate host", "name or service",
                  "no route to host", "network is unreachable", "connection reset", "could not connect")


def classify_db_failure(exc: BaseException) -> str:
    """``auth_failed`` | ``unreachable`` | ``connection_failed`` | ``error``.

    ``unreachable`` is a network-level failure; any other OperationalError
    (too many clients, pg_hba, SSL) is ``connection_failed``.
    """
    if is_auth_failure(exc):
        return "auth_failed"
    e = _unwrap(exc)
    if isinstance(e, OSError) or any(h in str(e).lower() for h in _NETWORK_HINTS):
        return "unreachable"
    if type(e).__name__ == "OperationalError":
        return "connection_failed"
    return "error"


# ── provider ─────────────────────────────────────────────────────────────

def _iso(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds")


_providers: "weakref.WeakSet[CredentialProvider]" = weakref.WeakSet()


def _reset_providers_after_fork() -> None:
    for p in list(_providers):
        p._reset_after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_providers_after_fork)


@dataclass
class _Round:
    creds: Optional[Credentials] = None
    version: Optional[str] = None
    pending: Optional[Credentials] = None
    error: Optional[str] = None
    final: Optional[str] = None


class CredentialProvider:
    """Thread-safe cache of the managed secret's (username, password).

    All AWS calls happen in a short-lived daemon thread, never in a caller's
    connect. Callers read the cache (``snapshot``) and only ``rescue`` after a
    rejected login waits, for at most ``AUTH_WAIT_S``.
    """

    def __init__(self, *, secret_id: Optional[str] = None, db_host: str = "",
                 expected_user: Optional[str] = None, region: Optional[str] = None,
                 client_factory: Optional[Callable[[str], Any]] = None,
                 clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time,
                 ttl_s: float = CREDENTIAL_TTL_S,
                 min_refresh_s: float = MIN_REFRESH_INTERVAL_S):
        self._secret_id = (secret_id or "").strip() or None
        self._host = (db_host or "").strip().lower()
        self._expected_user = expected_user
        self._region = region
        self._client_factory = client_factory or self._default_client_factory
        self._clock, self._wall = clock, wall
        self._ttl, self._min_refresh = ttl_s, min_refresh_s

        self._cond = threading.Condition(threading.Lock())  # guards every field below
        self._creds: Optional[Credentials] = None
        self._good: Optional[Credentials] = None
        self._pending: Optional[Credentials] = None
        self._source = SOURCE_STATIC
        self._version: Optional[str] = None
        self._inflight = False
        self._inflight_since = 0.0
        self._run_id = 0
        self._abandoned = 0                 # abandoned fetch threads that are still alive
        self._paused_since: Optional[float] = None
        self._failing_since: Optional[float] = None
        self._last_with_pending = False
        self._want_pending = False
        self._epoch = 0
        self._next_attempt = 0.0            # clock time of the next background refresh
        self._last_attempt: Optional[float] = None
        self._fail_n = 0
        self._final: Optional[str] = None   # permanent only: no secret / username mismatch
        self._refreshed_wall: Optional[float] = None
        self._last_error: Optional[str] = None
        self._clients: Dict[str, Any] = {}
        self._log_last: Dict[str, float] = {}
        _providers.add(self)

    # -- public --------------------------------------------------------

    @property
    def last_good(self) -> Optional[Credentials]:
        return self._good

    def start(self) -> None:
        """Begin the first fetch (and discovery) in the background. Never waits.
        Does nothing once any attempt has been made (the TTL schedule takes over)."""
        with self._cond:
            if self._last_attempt is None:
                self._spawn_locked()

    def snapshot(self) -> Tuple[Optional[Credentials], int]:
        """The cached pair (None: use the static URL pair) and its epoch. Never
        waits on AWS. When the TTL or a back-off has elapsed it starts a
        background refresh and still returns the cached pair (stale-while-revalidate)."""
        now = self._clock()
        with self._cond:
            if self._inflight and now - self._inflight_since > FETCH_WATCHDOG_S:
                self._abandon_locked(now)
            if not self._inflight and self._final is None and now >= self._next_attempt:
                self._spawn_locked()
            return self._creds, self._epoch

    def rescue(self, seen_epoch: int, rejected: Optional[set] = None) -> list:
        """After a REJECTED login: the other pairs worth trying, in order
        (cached current, AWSPENDING, last known good), as ``(Credentials, source)``.

        ``rejected`` holds the pairs this connect attempt already had refused. Waits, at
        most ``AUTH_WAIT_S`` in total, for a refresh that includes AWSPENDING (started
        here, subject to the ``min_refresh_s`` gate, or already running)."""
        give_up = time.monotonic() + AUTH_WAIT_S
        now = self._clock()
        with self._cond:
            self._log_locked("auth_refresh", logging.WARNING,
                             "db credentials: authentication failure on connect; refreshing from Secrets Manager")
            if self._abandoned >= MAX_ABANDONED_THREADS:
                # Cap hit at this instant: no new thread, no waiting. Remaining candidates only.
                return self._candidates_locked()
            # A refresh may have landed between the connect's snapshot() and now. If the
            # cached pair is one this attempt already had refused and the last round did
            # not look at AWSPENDING, ask for a pending-enabled round anyway.
            raced = (self._epoch != seen_epoch and not self._last_with_pending
                     and self._creds is not None and self._creds.pair() in (rejected or ()))
            if (self._epoch == seen_epoch or raced) and self._final is None:
                if raced:
                    seen_epoch = self._epoch
                if self._inflight:
                    self._want_pending = True
                elif raced or self._last_attempt is None or now - self._last_attempt >= self._min_refresh:
                    self._want_pending = True
                    self._spawn_locked()
            while self._inflight and (self._epoch == seen_epoch or self._want_pending):
                remaining = give_up - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            return self._candidates_locked()

    def _candidates_locked(self) -> list:
        out = []
        if self._creds is not None:
            out.append((self._creds, self._source))
        if self._pending is not None:
            out.append((self._pending, SOURCE_MANAGED))
        if self._good is not None:
            out.append((self._good, self._source))
        return out

    def health(self) -> Dict[str, Any]:
        """Non-secret refresh state for status output: ok | failing | paused."""
        now = self._clock()
        with self._cond:
            paused = self._abandoned >= MAX_ABANDONED_THREADS
            failing = self._failing_since is not None
            long_failing = failing and now - self._failing_since > REFRESH_DEGRADED_AFTER_S
            managed = self._creds is not None and self._source == SOURCE_MANAGED
            return {"refresh": "paused" if paused else "failing" if failing else "ok",
                    "degraded": bool(managed and (paused or long_failing))}

    def mark_good(self, creds: Credentials) -> None:
        with self._cond:
            self._good = creds

    def adopt(self, creds: Credentials, source: str) -> None:
        """The server accepted this pair: it becomes the cached and last-known-good
        pair at once. The next background refresh reconciles it with AWSCURRENT."""
        with self._cond:
            self._creds = self._good = creds
            self._source = source

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Block until no background refresh is running (tests, diagnostics)."""
        end = time.monotonic() + timeout
        with self._cond:
            while self._inflight:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
        return True

    def status(self) -> Dict[str, Any]:
        """Describes the provider without the secret id or any value."""
        with self._cond:
            return {
                "source": self._source if self._creds is not None else SOURCE_STATIC,
                "refreshed_at": _iso(self._refreshed_wall),
                "last_error": self._last_error,
            }

    # -- background refresh -------------------------------------------

    def _spawn_locked(self) -> None:
        if self._inflight or self._final is not None:
            return
        if self._abandoned >= MAX_ABANDONED_THREADS:
            now = self._clock()
            if self._paused_since is None:
                self._paused_since = now
            if now - self._paused_since < HUNG_COOLOFF_S:
                return                      # paused while the hung threads are still alive
            self._paused_since = now        # cool-off over: one more attempt per window
        self._inflight = True
        self._inflight_since = self._clock()
        self._run_id += 1
        try:
            threading.Thread(target=self._run, args=(self._run_id,),
                             name="db-credentials-refresh", daemon=True).start()
        except Exception:  # noqa: BLE001 - cannot start a thread: stay on the cache
            self._inflight = False

    def _abandon_locked(self, now: float) -> None:
        """The in-flight fetch has hung: forget it (its thread is a daemon and its
        late result is discarded) and allow a new one after a back-off."""
        self._run_id += 1
        self._inflight = False
        self._want_pending = False
        self._abandoned += 1
        self._epoch += 1
        self._note_failure_locked(now, "FetchHung")
        if self._abandoned >= MAX_ABANDONED_THREADS:
            self._paused_since = now
            logger.error("db credentials: %d fetch threads are hung; background fetching is paused until "
                         "one of them returns or %d minutes pass (the cached or static credentials keep "
                         "being used; if this persists check DNS and the instance role, then restart)",
                         self._abandoned, int(HUNG_COOLOFF_S // 60))
        else:
            self._log_locked("failed", logging.WARNING,
                             "db credentials: a fetch hung for over %d s and was abandoned", int(FETCH_WATCHDOG_S))
        self._cond.notify_all()

    def _note_failure_locked(self, now: float, error: str) -> None:
        self._last_attempt = now
        self._fail_n += 1
        self._last_error = error
        if self._failing_since is None:
            self._failing_since = now
        self._next_attempt = now + FETCH_BACKOFF_S[min(self._fail_n - 1, len(FETCH_BACKOFF_S) - 1)]

    def _stale_exit_locked(self) -> None:
        """An abandoned thread has finally returned: it no longer counts as leaked."""
        self._abandoned = max(0, self._abandoned - 1)
        self._cond.notify_all()

    def _run(self, rid: int) -> None:
        try:
            while True:
                with self._cond:
                    if rid != self._run_id:
                        self._stale_exit_locked()
                        return          # abandoned while starting
                    with_pending = self._want_pending
                    self._inflight_since = self._clock()
                result = self._round(with_pending, rid)
                with self._cond:
                    if rid != self._run_id:
                        self._stale_exit_locked()
                        return          # abandoned: discard the late result, touch nothing
                    self._apply_locked(result, with_pending)
                    if with_pending:
                        self._want_pending = False
                    self._cond.notify_all()
                    if not (self._want_pending and self._final is None):
                        self._inflight = False
                        self._cond.notify_all()
                        return
        except BaseException:  # noqa: BLE001
            with self._cond:
                if rid == self._run_id:
                    self._inflight = False
                    self._epoch += 1
                    self._note_failure_locked(self._clock(), "ThreadError")
                else:
                    self._stale_exit_locked()
                self._cond.notify_all()

    def _round(self, with_pending: bool, rid: int) -> _Round:
        try:
            sid = self._resolve_secret_id(rid)
            if sid is None:
                return _Round(final="NoMatchingInstance")
            cur, version = self._fetch(sid, None, rid)
            if self._expected_user is not None and cur.username != self._expected_user:
                return _Round(final="UsernameMismatch")
            pend = None
            if with_pending:
                try:   # absent stage ("no such version") is normal: stay quiet
                    p, pv = self._fetch(sid, "AWSPENDING", rid)
                    if pv != version and p.username == cur.username:
                        pend = p
                except Exception:  # noqa: BLE001
                    pend = None
            return _Round(creds=cur, version=version, pending=pend)
        except Exception as e:  # noqa: BLE001 - class name only: messages can carry the secret id
            return _Round(error=type(e).__name__)

    def _apply_locked(self, r: _Round, with_pending: bool) -> None:
        now = self._clock()
        self._epoch += 1
        self._last_attempt = now
        self._last_with_pending = with_pending
        if r.final is not None:
            self._final = r.final
            self._last_error = r.final
            msg = ("no RDS instance matched this endpoint, or it has no managed master secret"
                   if r.final == "NoMatchingInstance"
                   else "the secret's user differs from the DATABASE_URL user")
            self._log_locked("final", logging.WARNING,
                             "db credentials: %s; using the static credentials from DATABASE_URL "
                             "(they go stale when RDS rotates the master password)", msg)
            return
        if r.error is not None:
            self._note_failure_locked(now, r.error)
            self._log_locked("failed", logging.WARNING,
                             "db credentials: refresh failed (%s); keeping the previous credentials", r.error)
            return
        first = self._creds is None
        changed = r.version != self._version if r.version else self._creds != r.creds
        self._creds, self._version, self._source = r.creds, r.version, SOURCE_MANAGED
        if with_pending:
            self._pending = r.pending
        self._fail_n, self._last_error = 0, None
        self._failing_since = None
        self._abandoned = 0             # the network works again: hung threads will drain
        self._paused_since = None
        self._refreshed_wall = self._wall()
        self._next_attempt = now + self._ttl
        if first:
            self._log_locked("changed", logging.INFO, "db credentials: loaded from the managed secret")
        elif changed:
            self._log_locked("changed", logging.INFO,
                             "db credentials changed (secret version change detected); new connections use them")

    def _fetch(self, secret_id: str, stage: Optional[str], rid: int) -> Tuple[Credentials, Optional[str]]:
        kw = {"VersionStage": stage} if stage else {}
        resp = self._client("secretsmanager", rid).get_secret_value(SecretId=secret_id, **kw)
        data = json.loads(resp["SecretString"])
        user, password = data["username"], data["password"]
        if not (isinstance(user, str) and isinstance(password, str) and user and password):
            raise ValueError("secret has no username/password")
        return Credentials(user, password), resp.get("VersionId")

    def _resolve_secret_id(self, rid: int) -> Optional[str]:
        if self._secret_id:
            return self._secret_id
        if not self._host:
            return None
        paginator = self._client("rds", rid).get_paginator("describe_db_instances")
        for page in paginator.paginate():
            for inst in page.get("DBInstances", []):
                address = ((inst.get("Endpoint") or {}).get("Address") or "").lower()
                if address == self._host:
                    arn = (inst.get("MasterUserSecret") or {}).get("SecretArn")
                    if arn:
                        with self._cond:
                            if rid == self._run_id:     # an abandoned thread must not write caches
                                self._secret_id = arn
                        return arn
                    return None
        return None  # a clean "no match" is final; errors above are retried with back-off

    def _client(self, service: str, rid: int) -> Any:
        with self._cond:
            c = self._clients.get(service)
        if c is None:
            c = self._client_factory(service)
            with self._cond:
                if rid == self._run_id:                 # an abandoned thread must not write caches
                    self._clients[service] = c
        return c

    def _default_client_factory(self, service: str) -> Any:
        import boto3
        from botocore.config import Config

        # A private session (the global default one is not safe to share across threads)
        # and exactly ONE attempt. "max_attempts": 0 means zero retries in every botocore
        # that has the retries option, including the one pulled in by boto3 1.34.0
        # ("total_max_attempts" is newer and could not be confirmed there). A test counts
        # the requests botocore really sends. This runs beside live traffic, never in front of it.
        return boto3.session.Session().client(
            service, region_name=self._region or "us-east-2",
            config=Config(connect_timeout=2, read_timeout=3, retries={"max_attempts": 0}))

    def _reset_after_fork(self) -> None:
        """A forked child (Celery prefork) inherits locks and a thread that no longer exist."""
        self._cond = threading.Condition(threading.Lock())
        self._inflight = False
        self._clients = {}

    def log(self, kind: str, level: int, msg: str, *args: Any) -> None:
        with self._cond:
            self._log_locked(kind, level, msg, *args)

    def _log_locked(self, kind: str, level: int, msg: str, *args: Any) -> None:
        now = self._clock()
        last = self._log_last.get(kind)
        if last is not None and now - last < LOG_INTERVAL_S:
            return
        self._log_last[kind] = now
        logger.log(level, msg, *args)


# ── the connect hook ─────────────────────────────────────────────────────

def connect_with_rotation(provider: CredentialProvider, dialect: Any, cargs: Any, cparams: Dict[str, Any]) -> Any:
    """Open one DBAPI connection with the current credentials.

    No AWS wait: the first attempt uses the cached managed pair, or the static
    URL pair while nothing is cached. If the server REJECTS the login, the other
    candidates are tried once each, in this order, skipping pairs already tried:
    fresh AWSCURRENT, AWSPENDING, the last pair that worked, the static URL pair.
    The accepted pair becomes the cached pair. If all are rejected the first
    error is raised unchanged. At most five attempts, never a loop.

    (Because nothing here waits except after a rejected login, and then for at
    most AUTH_WAIT_S, this path cannot stall the event loop through a healthy or
    unhealthy Secrets Manager.)
    """
    static = Credentials(cparams.get("user") or "", cparams.get("password") or "")
    creds, epoch = provider.snapshot()
    first = creds if creds is not None else static

    def attempt(c: Credentials) -> Any:
        params = dict(cparams)
        params["user"], params["password"] = c.username, c.password
        return dialect.connect(*cargs, **params)

    try:
        conn = attempt(first)
    except Exception as exc:  # noqa: BLE001
        if not is_auth_failure(exc):
            raise
        tried = {first.pair()}
        for cand, source in provider.rescue(epoch, rejected=set(tried)) + [(static, SOURCE_STATIC)]:
            if cand.pair() in tried:
                continue
            tried.add(cand.pair())
            try:
                conn = attempt(cand)
            except Exception as exc2:  # noqa: BLE001
                if is_auth_failure(exc2):
                    continue
                raise
            provider.adopt(cand, source)
            if source == SOURCE_STATIC:
                provider.log("static_won", logging.WARNING,
                             "db credentials: only the static DATABASE_URL credentials were accepted; "
                             "the managed secret does not match the database")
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
    # No AWS activity at import: the first connect starts the background fetch.
    return True


def warm() -> None:
    """Start the first background fetch early (app startup). Never waits; a no-op
    without a provider or once any attempt has been made."""
    if _active_provider is not None:
        _active_provider.start()


def describe() -> Dict[str, Any]:
    """Public-safe credential status for probes. Never includes secret values or ids."""
    if _active_provider is None:
        return {"source": SOURCE_STATIC, "refreshed_at": None, "last_error": None,
                "refresh": "ok", "degraded": False}
    return {**_active_provider.status(), **_active_provider.health()}
