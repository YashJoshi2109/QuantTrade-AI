"""Database credential rotation: credentials are resolved at connect time.

Everything here uses fakes. No network, no AWS, no real database, no real
password. The "passwords" are throwaway strings used to assert that nothing
secret reaches logs or the status probe.
"""
import json
import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

import psycopg
import pytest
from sqlalchemy import create_engine

from app.db import credentials as cred

BACKEND = Path(__file__).resolve().parents[1]

HOST = "quanttrade-prod.abc123.us-east-2.rds.amazonaws.com"
URL = f"postgresql+psycopg://quantadmin:static-pw@{HOST}:5432/quanttrade"
SECRET_ID = "rds!db-0000-test"
USER = "quantadmin"
A, B, C = "pw-A-xxxx", "pw-B-yyyy", "pw-C-zzzz"


# ── fakes ────────────────────────────────────────────────────────────────

def auth_error():
    return psycopg.OperationalError(
        'connection failed: connection to server at "10.0.0.5", port 5432 failed: '
        'FATAL:  password authentication failed for user "quantadmin"')


class FakeConn:
    def __init__(self, pair):
        self.pair, self.closed = pair, False

    def close(self):
        self.closed = True


class FakeServer:
    """Stands in for PostgreSQL: accepts a set of (user, password) pairs."""

    def __init__(self, *accepted):
        self.accepted = {(USER, p) for p in accepted}
        self.attempts, self.error, self._lock = [], None, threading.Lock()
        self.conns = []

    def connect(self, *cargs, **cparams):
        pair = (cparams.get("user"), cparams.get("password"))
        with self._lock:
            self.attempts.append(pair)
        if self.error is not None:
            raise self.error
        if pair not in self.accepted:
            raise auth_error()
        c = FakeConn(pair)
        self.conns.append(c)
        return c


class FakeDialect:
    def __init__(self, server):
        self.connect = server.connect


class FakeSecrets:
    def __init__(self, password, version="v1"):
        self.password, self.version = password, version
        self.calls, self.fail, self.delay = 0, None, 0.0
        self._lock = threading.Lock()

    def get_secret_value(self, SecretId, **kw):
        with self._lock:
            self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        return {"SecretString": json.dumps({"username": USER, "password": self.password}),
                "VersionId": self.version, "VersionStages": ["AWSCURRENT"]}


class FakeRds:
    def __init__(self, instances):
        self.instances, self.calls, self.fail = instances, 0, None

    def get_paginator(self, name):
        assert name == "describe_db_instances"
        outer = self

        class _P:
            def paginate(self):
                outer.calls += 1
                if outer.fail is not None:
                    raise outer.fail
                yield {"DBInstances": outer.instances}
        return _P()


def rds_instance(host=HOST, arn="arn:aws:secretsmanager:us-east-2:1:secret:rds!db-disc-AbCdEf"):
    return {"DBInstanceIdentifier": "quanttrade-prod", "Endpoint": {"Address": host},
            "MasterUserSecret": {"SecretArn": arn}}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def factory_for(secrets=None, rds=None):
    calls = []

    def f(service):
        calls.append(service)
        return {"secretsmanager": secrets, "rds": rds}[service]
    f.calls = calls
    return f


def make_provider(secrets, clock=None, secret_id=SECRET_ID, **kw):
    clock = clock or Clock()
    p = cred.CredentialProvider(secret_id=secret_id, db_host=HOST, expected_user=USER,
                                client_factory=factory_for(secrets), clock=clock,
                                wall=clock, **kw)
    return p, clock


def connect_via(provider, server, **extra):
    cparams = {"host": HOST, "port": 5432, "dbname": "quanttrade", "user": USER,
               "password": "static-pw", "options": "-c statement_timeout=60000", **extra}
    return cred.connect_with_rotation(provider, FakeDialect(server), [], cparams)


# ── the hook ─────────────────────────────────────────────────────────────

def test_hook_injects_user_and_password_and_leaves_everything_else():
    kwargs = dict(pool_pre_ping=True, pool_size=10, max_overflow=30, pool_recycle=1800,
                  pool_timeout=10, connect_args={"options": "-c statement_timeout=60000"},
                  hide_parameters=True)
    baseline = create_engine(URL, **kwargs)
    eng = create_engine(URL, **kwargs)
    secrets = FakeSecrets(A)
    provider, _ = make_provider(secrets)
    assert cred.install_dynamic_credentials(eng, provider) is True
    assert cred.is_instrumented(eng)

    _, base_params = baseline.dialect.create_connect_args(baseline.url)
    cargs, params = eng.dialect.create_connect_args(eng.url)
    server = FakeServer(A)
    cred.connect_with_rotation(provider, FakeDialect(server), cargs, dict(params))
    assert server.attempts == [(USER, A)]

    # Capture exactly what reaches the driver and compare with today's engine.
    seen = {}
    cred.connect_with_rotation(
        provider, type("D", (), {"connect": staticmethod(lambda *a, **k: seen.update(k) or FakeConn(None))})(),
        cargs, dict(params))
    for k, v in base_params.items():
        if k not in ("user", "password", "context"):   # "context" is a per-engine adapter map
            assert seen[k] == v
    assert set(seen) - {"user", "password"} == set(base_params) - {"user", "password"}
    assert (seen["user"], seen["password"]) == (USER, A)
    # pool settings untouched
    assert (eng.pool.size(), eng.pool._max_overflow, eng.pool._recycle) == (
        baseline.pool.size(), baseline.pool._max_overflow, baseline.pool._recycle)


def test_sqlite_engine_is_not_instrumented():
    eng = create_engine("sqlite://")
    provider, _ = make_provider(FakeSecrets(A))
    assert cred.install_dynamic_credentials(eng, provider) is False
    assert not cred.is_instrumented(eng)
    assert cred.attach_to_engine(eng, "sqlite://") is False


def test_secret_user_other_than_url_user_is_ignored():
    """A future least-privilege app user must not be replaced by the master."""
    provider = cred.CredentialProvider(secret_id=SECRET_ID, db_host=HOST, expected_user="app_rw",
                                       client_factory=factory_for(FakeSecrets(A)))
    assert provider.current() is None
    assert provider.status()["source"] == "static"


# ── rotation ─────────────────────────────────────────────────────────────

def test_rotation_survived_with_one_refresh_for_20_threads_and_open_conns_kept():
    secrets = FakeSecrets(A)
    provider, clock = make_provider(secrets)
    server = FakeServer(A)
    existing = connect_via(provider, server)
    assert existing.pair == (USER, A) and secrets.calls == 1

    # Rotation: PostgreSQL now only accepts B, the secret now says B.
    server.accepted = {(USER, B)}
    secrets.password, secrets.version, secrets.delay = B, "v2", 0.05
    clock.t += 60   # rotation happens well after the last fetch

    results, errors, barrier = [], [], threading.Barrier(20)

    def worker():
        barrier.wait()
        try:
            results.append(connect_via(provider, server).pair)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert results == [(USER, B)] * 20
    assert secrets.calls == 2            # initial fetch + exactly one refresh
    assert existing.closed is False      # the hook never touches live connections


def test_pending_window_falls_back_to_last_known_good_pair():
    secrets = FakeSecrets(A)
    provider, clock = make_provider(secrets)
    server = FakeServer(A)
    assert connect_via(provider, server).pair == (USER, A)   # A confirmed good

    secrets.password, secrets.version = B, "v2"              # secret says B, server not there yet
    clock.t += cred.CREDENTIAL_TTL_S + 1
    conn = connect_via(provider, server)
    assert conn.pair == (USER, A)
    assert (USER, B) in server.attempts

    server.accepted = {(USER, B)}                            # window closes
    conn = connect_via(provider, server)
    assert conn.pair == (USER, B)


# ── provider failures ────────────────────────────────────────────────────

def test_startup_failure_uses_static_then_switches_when_secrets_manager_recovers():
    class Boom(Exception):
        pass

    secrets = FakeSecrets(A)
    secrets.fail = Boom("access denied for arn:aws:secretsmanager:secret-with-suffix")
    provider, clock = make_provider(secrets)
    server = FakeServer("static-pw", A)
    assert connect_via(provider, server).pair == (USER, "static-pw")
    st = provider.status()
    assert st["source"] == "static" and st["last_error"] == "Boom"
    calls = secrets.calls
    connect_via(provider, server)                     # inside the retry delay: no new call
    assert secrets.calls == calls

    secrets.fail = None
    clock.t += cred.FETCH_RETRY_S + 1
    assert connect_via(provider, server).pair == (USER, A)
    assert provider.status()["source"] == "managed secret"
    assert provider.status()["last_error"] is None


def test_refresh_error_after_good_value_keeps_previous_value():
    secrets = FakeSecrets(A)
    provider, clock = make_provider(secrets)
    server = FakeServer(A)
    connect_via(provider, server)
    secrets.fail = RuntimeError("throttled")
    clock.t += cred.CREDENTIAL_TTL_S + 1
    assert connect_via(provider, server).pair == (USER, A)
    st = provider.status()
    assert st["last_error"] == "RuntimeError" and st["source"] == "managed secret"


def test_genuinely_wrong_password_one_refresh_one_retry_then_original_error():
    secrets = FakeSecrets(A)
    provider, clock = make_provider(secrets)
    server = FakeServer()                      # accepts nothing
    # Fetch 1 returns A; the refresh returns C; both rejected.
    real_connect = server.connect

    def connect(*a, **k):
        try:
            return real_connect(*a, **k)
        finally:
            if len(server.attempts) == 1:        # only after the first login attempt
                secrets.password = C
                clock.t += cred.MIN_REFRESH_INTERVAL_S + 1
    server.connect = connect
    with pytest.raises(psycopg.OperationalError, match="password authentication failed"):
        connect_via(provider, server)
    assert server.attempts == [(USER, A), (USER, C)]
    assert secrets.calls == 2
    server.connect = real_connect          # stop advancing the fake clock
    # Immediately again: no new Secrets Manager call (minimum interval), no loop.
    with pytest.raises(psycopg.OperationalError):
        connect_via(provider, server)
    assert secrets.calls == 2
    assert len(server.attempts) <= 4


@pytest.mark.parametrize("msg", [
    "connection failed: connection to server at \"10.0.0.5\", port 5432 failed: Connection refused",
    "connection failed: connection to server at \"10.0.0.5\", port 5432 failed: timeout expired",
    "connection failed: could not translate host name \"x\" to address: Name or service not known",
])
def test_non_auth_errors_do_not_trigger_a_refresh(msg):
    secrets = FakeSecrets(A)
    provider, _ = make_provider(secrets)
    server = FakeServer(A)
    connect_via(provider, server)
    server.error = psycopg.OperationalError(msg)
    with pytest.raises(psycopg.OperationalError):
        connect_via(provider, server)
    assert secrets.calls == 1


def test_auth_failure_detection():
    assert cred.is_auth_failure(auth_error())
    assert cred.is_auth_failure(psycopg.errors.InvalidPassword("x"))          # sqlstate 28P01
    assert cred.is_auth_failure(psycopg.errors.InvalidAuthorizationSpecification("x"))  # 28000
    assert not cred.is_auth_failure(psycopg.OperationalError("connection failed: timeout expired"))
    assert not cred.is_auth_failure(ValueError("password authentication failed"[:0]))


# ── configuration and discovery ──────────────────────────────────────────

def _env(**kw):
    base = {"DB_DYNAMIC_CREDENTIALS": "", "DB_CREDENTIALS_SECRET_ID": "", "APP_ENV": ""}
    base.update(kw)
    return base


def test_explicit_secret_id_wins_and_no_rds_call():
    secrets, rds = FakeSecrets(A), FakeRds([rds_instance()])
    f = factory_for(secrets, rds)
    p = cred.build_provider(URL, env=_env(DB_CREDENTIALS_SECRET_ID="my-explicit-secret"), client_factory=f)
    assert p.current().password == A
    assert "rds" not in f.calls


def test_discovery_by_endpoint_match():
    other = rds_instance(host="other.abc.us-east-2.rds.amazonaws.com", arn="arn:wrong")
    secrets, rds = FakeSecrets(A), FakeRds([other, rds_instance()])
    f = factory_for(secrets, rds)
    p = cred.build_provider(URL, env=_env(), client_factory=f)
    assert p.current().password == A and rds.calls == 1
    p.current()
    assert rds.calls == 1                                    # cached


def test_discovery_no_match_means_static_and_is_not_retried_every_connect():
    rds = FakeRds([rds_instance(host="other.rds.amazonaws.com")])
    f = factory_for(FakeSecrets(A), rds)
    clock = Clock()
    p = cred.build_provider(URL, env=_env(), client_factory=f, clock=clock)
    assert p.current() is None and p.status()["source"] == "static"
    p.current()
    assert rds.calls == 1


def test_discovery_failure_is_retried_lazily():
    rds = FakeRds([rds_instance()])
    rds.fail = RuntimeError("denied")
    clock = Clock()
    p = cred.build_provider(URL, env=_env(), client_factory=factory_for(FakeSecrets(A), rds), clock=clock)
    assert p.current() is None and p.status()["last_error"] == "RuntimeError"
    rds.fail = None
    clock.t += cred.FETCH_RETRY_S + 1
    assert p.current().password == A


def test_development_never_touches_aws():
    f = factory_for(FakeSecrets(A), FakeRds([rds_instance()]))
    for env in ("development", "dev", "local"):
        assert cred.build_provider(URL, env=_env(APP_ENV=env, DB_CREDENTIALS_SECRET_ID="x"),
                                   client_factory=f) is None
    assert f.calls == []


def test_kill_switch_forces_static_and_blank_is_tolerated():
    f = factory_for(FakeSecrets(A), FakeRds([rds_instance()]))
    for off in ("0", " 0 ", "false", "off", "no"):
        assert cred.build_provider(URL, env=_env(DB_DYNAMIC_CREDENTIALS=off), client_factory=f) is None
    assert cred.build_provider(URL, env=_env(DB_DYNAMIC_CREDENTIALS="  "), client_factory=f) is not None
    assert f.calls == []


def test_non_rds_host_without_explicit_id_makes_no_aws_call():
    f = factory_for(FakeSecrets(A), FakeRds([rds_instance()]))
    p = cred.build_provider("postgresql+psycopg://u:p@localhost:5432/x", env=_env(), client_factory=f)
    assert p is None or p.current() is None
    assert f.calls == []
    assert cred.build_provider("sqlite://", env=_env(), client_factory=f) is None


# ── no secrets in logs or status output ──────────────────────────────────

def test_no_secret_material_in_logs_or_status(caplog):
    caplog.set_level(logging.DEBUG)
    secrets = FakeSecrets(A)
    provider, clock = make_provider(secrets)
    server = FakeServer(A)
    connect_via(provider, server)
    server.accepted = {(USER, B)}
    secrets.password, secrets.version = B, "v2"
    clock.t += 60
    connect_via(provider, server)                                  # auth failure -> refresh
    secrets.fail = RuntimeError(f"boom {B} {URL}")
    clock.t += cred.CREDENTIAL_TTL_S + 1
    connect_via(provider, server)                                  # refresh failure

    text = "\n".join(r.getMessage() + (str(r.exc_info) if r.exc_info else "") for r in caplog.records)
    assert text, "expected log lines"
    for needle in (A, B, "static-pw", URL, SECRET_ID):
        assert needle not in text
    assert "credentials changed" in text
    assert "authentication failure" in text
    assert "refresh failed" in text and "RuntimeError" in text

    blob = json.dumps(provider.status())
    for needle in (A, B, "static-pw", URL, SECRET_ID):
        assert needle not in blob


def test_log_lines_are_rate_limited(caplog):
    caplog.set_level(logging.DEBUG)
    secrets = FakeSecrets(A)
    provider, clock = make_provider(secrets)
    secrets.fail = RuntimeError("x")
    for _ in range(5):
        clock.t += cred.FETCH_RETRY_S + 1
        provider.current()
    failures = [r for r in caplog.records if "refresh failed" in r.getMessage()]
    assert 1 <= len(failures) < 5


# ── probe and health ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_probe_reports_credential_source_and_distinguishes_auth_from_unreachable(monkeypatch):
    from sqlalchemy import create_engine as ce
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import sessionmaker
    from app.db import database
    from app.services import system_probes as sp

    secrets = FakeSecrets(A)
    provider, _ = make_provider(secrets)
    connect_via(provider, FakeServer(A))
    monkeypatch.setattr(cred, "_active_provider", provider)

    eng = ce("sqlite://")
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=eng))
    monkeypatch.setattr(database, "engine", eng)
    res = await sp.probe_postgres(object())
    assert res.status == "ok"
    assert "managed secret" in res.detail
    assert res.meta["credential_source"] == "managed secret"
    assert res.meta["credentials_refreshed_at"] and res.meta["last_refresh_error"] is None
    out = json.dumps({"detail": res.detail, "meta": res.meta})
    for needle in (A, "static-pw", URL, SECRET_ID, "rds!db"):
        assert needle not in out

    def failing(exc):
        class S:
            def __call__(self):
                raise exc
        return S()

    monkeypatch.setattr(database, "SessionLocal", failing(OperationalError("SELECT 1", {}, auth_error())))
    res = await sp.probe_postgres(object())
    assert res.status == "down" and "authentication failed" in res.detail.lower()
    assert res.meta["failure"] == "auth"

    refused = psycopg.OperationalError("connection failed: Connection refused")
    monkeypatch.setattr(database, "SessionLocal", failing(OperationalError("SELECT 1", {}, refused)))
    res = await sp.probe_postgres(object())
    assert res.status == "down" and "unreachable" in res.detail.lower()
    assert res.meta["failure"] == "unreachable"


def test_health_classification_helper():
    from sqlalchemy.exc import OperationalError
    assert cred.classify_db_failure(OperationalError("x", {}, auth_error())) == "auth_failed"
    assert cred.classify_db_failure(OperationalError("x", {}, psycopg.OperationalError("refused"))) == "unreachable"


# ── every engine uses the mechanism ──────────────────────────────────────

def test_admin_explorer_keeps_its_own_static_readonly_credentials(monkeypatch):
    """ADMIN_DB_READONLY_URL names a separate read-only role with its own static
    password, not the RDS master user, so the master rotation never affects it
    and the master secret must never replace it. Without the setting the
    explorer uses the (instrumented) default engine."""
    from app.services import admin_db_explorer as ex
    sentinel = object()
    monkeypatch.delenv("ADMIN_DB_READONLY_URL", raising=False)
    assert ex.explorer_engine(sentinel) is sentinel
    monkeypatch.setenv("ADMIN_DB_READONLY_URL", "postgresql+psycopg://ro:pw@db.example.rds.amazonaws.com/x")
    monkeypatch.setattr(ex, "_engine_cache", {})
    assert not cred.is_instrumented(ex.explorer_engine(default=None))


def _run(code, **env):
    import os
    e = {k: v for k, v in os.environ.items() if k not in {"APP_ENV", "ALLOW_REMOTE_DB", "DATABASE_URL",
                                                           "DB_DYNAMIC_CREDENTIALS", "DB_CREDENTIALS_SECRET_ID"}}
    e.update(env)
    return subprocess.run([sys.executable, "-c", code], cwd=BACKEND, env=e, capture_output=True,
                          text=True, timeout=120)


_PRINT = ("import app.db.database as d; from app.db import credentials as c; "
          "print('INSTRUMENTED=%s' % c.is_instrumented(d.engine))")


def test_main_engine_is_instrumented_in_production_config():
    r = _run(_PRINT, DATABASE_URL=f"postgresql://quantadmin:pw@{HOST}/q")
    assert r.returncode == 0, r.stderr
    assert "INSTRUMENTED=True" in r.stdout


def test_main_engine_not_instrumented_in_development_or_with_kill_switch():
    r = _run(_PRINT, APP_ENV="development", DATABASE_URL="postgresql://u:p@localhost:5432/q")
    assert r.returncode == 0, r.stderr
    assert "INSTRUMENTED=False" in r.stdout
    r = _run(_PRINT, DB_DYNAMIC_CREDENTIALS="0", DATABASE_URL=f"postgresql://quantadmin:pw@{HOST}/q")
    assert "INSTRUMENTED=False" in r.stdout


def test_news_worker_and_celery_share_the_instrumented_engine():
    """The news-worker, Celery, the scheduler and the deploy migration scripts all
    import app.db.database; none of them builds an engine of its own."""
    import re
    root = BACKEND / "app"
    for rel in ("services/news_intel/worker.py", "tasks/celery_app.py",
                "services/symbol_identity_refresh.py", "api/model_index.py", "services/system_probes.py"):
        src = (root / rel).read_text()
        assert not re.search(r"create_engine\(|psycopg\.connect\(", src), rel
    assert "from app.db.database import engine" in (root / "services/news_intel/worker.py").read_text()
