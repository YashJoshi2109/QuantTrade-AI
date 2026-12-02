"""Database credential rotation: credentials are resolved at connect time.

Everything here uses fakes. No network, no AWS, no real database, no real
password. The "passwords" are throwaway strings used to assert that nothing
secret reaches logs or the status probe.

Background fetches run in a real daemon thread; tests call ``wait_idle()`` to
let one finish. The provider's clock is a fake so TTLs and back-off are exact.
"""
import asyncio
import json
import logging
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import psycopg
import pytest
from sqlalchemy import create_engine

from app.db import credentials as cred

BACKEND = Path(__file__).resolve().parents[1]

HOST = "quanttrade-prod.abc123.us-east-2.rds.amazonaws.com"
URL = f"postgresql+psycopg://quantadmin:static-pw@{HOST}:5432/quanttrade"
SECRET_ID = "rds!db-0000-test"
USER = "quantadmin"
STATIC = "static-pw"
A, B, C = "pw-A-xxxx", "pw-B-yyyy", "pw-C-zzzz"


# ── fakes ────────────────────────────────────────────────────────────────

def auth_error():
    return psycopg.OperationalError(
        'connection failed: connection to server at "10.0.0.5", port 5432 failed: '
        'FATAL:  password authentication failed for user "quantadmin"')


class FakeConn:
    def __init__(self, pair):
        self.pair, self.closed, self.alive = pair, False, True

    def close(self):
        self.closed = True


class FakeServer:
    """Stands in for PostgreSQL: accepts a set of (user, password) pairs."""

    def __init__(self, *accepted):
        self.accepted = {(USER, p) for p in accepted}
        self.attempts, self.error, self._lock = [], None, threading.Lock()
        self.conns, self.params = [], []

    def connect(self, *cargs, **cparams):
        pair = (cparams.get("user"), cparams.get("password"))
        with self._lock:
            self.attempts.append(pair)
            self.params.append(dict(cparams))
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


class NotFound(Exception):
    response = {"Error": {"Code": "ResourceNotFoundException"}}


class FakeSecrets:
    def __init__(self, password, version="v1"):
        self.password, self.version = password, version
        self.pending, self.pending_version = None, "vP"
        self.calls = 0            # AWSCURRENT fetches
        self.pending_calls = 0
        self.fail, self.delay, self.hang = None, 0.0, None
        self.entered = 0          # calls that reached the fake, even if they then hang
        self._lock = threading.Lock()

    def get_secret_value(self, SecretId, VersionStage=None, **kw):
        with self._lock:
            self.entered += 1
        if self.hang is not None:
            self.hang.wait(10)
        if self.delay:
            time.sleep(self.delay)
        if VersionStage == "AWSPENDING":
            with self._lock:
                self.pending_calls += 1
            if self.pending is None:
                raise NotFound("no such stage")
            return {"SecretString": json.dumps({"username": USER, "password": self.pending}),
                    "VersionId": self.pending_version}
        with self._lock:
            self.calls += 1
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
                                client_factory=factory_for(secrets), clock=clock, wall=clock, **kw)
    return p, clock


def primed(secrets, **kw):
    """A provider whose first background fetch has finished."""
    p, clock = make_provider(secrets, **kw)
    p.start()
    assert p.wait_idle()
    return p, clock


def tick(provider, clock, dt):
    """Move time forward and let any background refresh it triggers finish."""
    clock.t += dt
    provider.snapshot()
    assert provider.wait_idle()


def connect_via(provider, server, **extra):
    cparams = {"host": HOST, "port": 5432, "dbname": "quanttrade", "user": USER,
               "password": STATIC, "options": "-c statement_timeout=60000", **extra}
    return cred.connect_with_rotation(provider, FakeDialect(server), [], cparams)


# ── the hook ─────────────────────────────────────────────────────────────

def test_hook_injects_user_and_password_and_leaves_everything_else():
    kwargs = dict(pool_pre_ping=True, pool_size=10, max_overflow=30, pool_recycle=1800,
                  pool_timeout=10, connect_args={"options": "-c statement_timeout=60000"},
                  hide_parameters=True)
    baseline = create_engine(URL, **kwargs)
    eng = create_engine(URL, **kwargs)
    provider, _ = primed(FakeSecrets(A))
    assert cred.install_dynamic_credentials(eng, provider) is True
    assert cred.is_instrumented(eng)

    _, base_params = baseline.dialect.create_connect_args(baseline.url)
    cargs, params = eng.dialect.create_connect_args(eng.url)
    seen = {}
    cred.connect_with_rotation(
        provider, type("D", (), {"connect": staticmethod(lambda *a, **k: seen.update(k) or FakeConn(None))})(),
        cargs, dict(params))
    for k, v in base_params.items():
        if k not in ("user", "password", "context"):   # "context" is a per-engine adapter map
            assert seen[k] == v
    assert set(seen) - {"user", "password"} == set(base_params) - {"user", "password"}
    assert (seen["user"], seen["password"]) == (USER, A)
    assert params["password"] == STATIC            # the engine's own cparams are never mutated
    assert (eng.pool.size(), eng.pool._max_overflow, eng.pool._recycle) == (
        baseline.pool.size(), baseline.pool._max_overflow, baseline.pool._recycle)


def test_sqlite_engine_is_not_instrumented():
    eng = create_engine("sqlite://")
    provider, _ = make_provider(FakeSecrets(A))
    assert cred.install_dynamic_credentials(eng, provider) is False
    assert not cred.is_instrumented(eng)
    assert cred.attach_to_engine(eng, "sqlite://") is False


def test_secret_user_other_than_url_user_is_final_and_ignored(caplog):
    caplog.set_level(logging.DEBUG)
    secrets = FakeSecrets(A)
    clock = Clock()
    provider = cred.CredentialProvider(secret_id=SECRET_ID, db_host=HOST, expected_user="app_rw",
                                       client_factory=factory_for(secrets), clock=clock)
    provider.start()
    assert provider.wait_idle()
    assert provider.snapshot()[0] is None and provider.status()["source"] == "static"
    clock.t += 100000
    provider.snapshot()
    assert provider.wait_idle() and secrets.calls == 1          # final: nothing re-arms
    warns = [r for r in caplog.records if r.levelno == logging.WARNING and "differs" in r.getMessage()]
    assert len(warns) == 1


# ── rotation ─────────────────────────────────────────────────────────────

def test_rotation_survived_with_one_refresh_for_20_threads_and_open_conns_kept():
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    server = FakeServer(A)
    existing = connect_via(provider, server)
    assert existing.pair == (USER, A) and secrets.calls == 1

    server.accepted = {(USER, B)}                 # PostgreSQL now only accepts B
    secrets.password, secrets.version, secrets.delay = B, "v2", 0.05
    clock.t += 60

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
    assert secrets.calls == 2                     # initial fetch + exactly one refresh
    assert existing.closed is False               # the hook never touches live connections


def test_w1_new_password_accepted_before_promotion_uses_awspending():
    """AWSCURRENT=old, AWSPENDING=new, the server already only accepts new."""
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    server = FakeServer(B)
    secrets.pending = B
    clock.t += 5
    conn = connect_via(provider, server)
    assert conn.pair == (USER, B)
    assert server.attempts[:2] == [(USER, A), (USER, B)]
    # B is now the cached pair: the next connection needs one attempt, no fetch.
    n_attempts, n_calls = len(server.attempts), secrets.calls + secrets.pending_calls
    assert connect_via(provider, server).pair == (USER, B)
    assert len(server.attempts) == n_attempts + 1
    assert secrets.calls + secrets.pending_calls == n_calls
    # The pending version id was never taken as the current version.
    assert provider._version == "v1"


def test_awspending_with_the_same_version_as_current_is_ignored():
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    secrets.pending, secrets.pending_version = A, "v1"
    server = FakeServer()
    clock.t += 5
    with pytest.raises(psycopg.OperationalError):
        connect_via(provider, server)
    assert server.attempts.count((USER, A)) == 1


def test_w2_secret_promoted_before_database_falls_back_to_last_known_good():
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    server = FakeServer(A)
    assert connect_via(provider, server).pair == (USER, A)   # A confirmed good
    secrets.password, secrets.version = B, "v2"              # promoted; the server is not there yet
    tick(provider, clock, cred.CREDENTIAL_TTL_S + 1)         # background refresh caches B
    conn = connect_via(provider, server)
    assert conn.pair == (USER, A)
    assert (USER, B) in server.attempts
    server.accepted = {(USER, B)}                            # window closes
    clock.t += cred.MIN_REFRESH_INTERVAL_S + 1               # past the forced-refresh gate
    assert connect_via(provider, server).pair == (USER, B)


def test_restart_inside_w2_uses_the_static_pair():
    secrets = FakeSecrets(B)                                 # secret says B, server still on the old one
    provider, clock = primed(secrets)
    server = FakeServer(STATIC)
    conn = connect_via(provider, server)
    assert conn.pair == (USER, STATIC)
    assert provider.status()["source"] == "static"


def test_w0_refresh_gate_costs_seconds_not_ten():
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    server = FakeServer(B)
    secrets.password, secrets.version = B, "v2"
    clock.t += 1                                            # failure right after the last fetch
    with pytest.raises(psycopg.OperationalError):
        connect_via(provider, server)
    assert secrets.calls == 1                               # gated, no storm
    clock.t += cred.MIN_REFRESH_INTERVAL_S + 0.1
    assert connect_via(provider, server).pair == (USER, B)
    assert cred.MIN_REFRESH_INTERVAL_S <= 3.0


def test_managed_secret_deleted_but_static_url_valid():
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    server = FakeServer(STATIC)
    secrets.fail = NotFound("deleted")
    clock.t += 60
    assert connect_via(provider, server).pair == (USER, STATIC)
    assert provider.status()["source"] == "static"
    # Cached pair is now the working one: next connect is a single attempt.
    n = len(server.attempts)
    connect_via(provider, server)
    assert len(server.attempts) == n + 1


def test_instance_switched_to_unmanaged_with_new_static_password_stale_arn_never_wins():
    secrets = FakeSecrets(A)                                # stale secret still readable
    provider, clock = primed(secrets)
    server = FakeServer("new-static")

    def connect_new():
        cparams = {"host": HOST, "user": USER, "password": "new-static"}
        return cred.connect_with_rotation(provider, FakeDialect(server), [], cparams)

    clock.t += 60
    assert connect_new().pair == (USER, "new-static")
    tick(provider, clock, cred.CREDENTIAL_TTL_S + 1)         # refresh puts the stale pair back
    clock.t += 60
    assert connect_new().pair == (USER, "new-static")        # still survives


# ── Secrets Manager slow or down: connects never wait ────────────────────

def test_hanging_secrets_manager_never_blocks_connects_on_static_pair():
    secrets = FakeSecrets(A)
    secrets.hang = threading.Event()
    provider, clock = make_provider(secrets)
    server = FakeServer(STATIC, A)
    try:
        t0 = time.monotonic()
        results, barrier = [], threading.Barrier(21)

        def worker():
            barrier.wait()
            results.append(connect_via(provider, server).pair)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        [t.start() for t in threads]
        barrier.wait()
        results.append(connect_via(provider, server).pair)
        [t.join() for t in threads]
        assert time.monotonic() - t0 < 2.0
        assert results == [(USER, STATIC)] * 21
        assert secrets.calls == 0                            # the fetch is still hanging
    finally:
        secrets.hang.set()
    assert provider.wait_idle()
    assert connect_via(provider, server).pair == (USER, A)   # recovered: managed pair picked up


def test_hanging_secrets_manager_never_blocks_connects_on_cached_pair():
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    server = FakeServer(A)
    secrets.hang = threading.Event()
    clock.t += cred.CREDENTIAL_TTL_S + 1                    # TTL passed: refresh starts and hangs
    try:
        t0 = time.monotonic()
        for _ in range(20):
            assert connect_via(provider, server).pair == (USER, A)   # stale-while-revalidate
        assert time.monotonic() - t0 < 1.0
    finally:
        secrets.hang.set()
    assert provider.wait_idle()


def test_rejected_login_waits_for_aws_at_most_the_bound(monkeypatch):
    monkeypatch.setattr(cred, "AUTH_WAIT_S", 0.3)
    secrets = FakeSecrets(A)
    secrets.hang = threading.Event()
    provider, _ = make_provider(secrets)
    server = FakeServer()                                    # rejects everything
    try:
        t0 = time.monotonic()
        with pytest.raises(psycopg.OperationalError, match="password authentication failed"):
            connect_via(provider, server)
        assert time.monotonic() - t0 < 2.0
    finally:
        secrets.hang.set()
    provider.wait_idle()


def test_failed_fetch_backs_off_30_60_120_300_300():
    secrets = FakeSecrets(A)
    secrets.fail = RuntimeError("down")
    provider, clock = make_provider(secrets)
    provider.start()
    assert provider.wait_idle()
    delays = []
    for _ in range(5):
        delays.append(provider._next_attempt - clock())
        tick(provider, clock, delays[-1])
    delays.append(provider._next_attempt - clock())
    assert delays == [30, 60, 120, 300, 300, 300]
    assert secrets.calls == 6
    tick(provider, clock, 10)                                # inside a back-off: no call
    assert secrets.calls == 6


def test_startup_failure_uses_static_then_switches_when_secrets_manager_recovers():
    secrets = FakeSecrets(A)
    secrets.fail = RuntimeError("access denied for arn:aws:secretsmanager:secret-with-suffix")
    provider, clock = primed(secrets)
    server = FakeServer(STATIC, A)
    assert connect_via(provider, server).pair == (USER, STATIC)
    assert provider.status()["source"] == "static" and provider.status()["last_error"] == "RuntimeError"
    secrets.fail = None
    tick(provider, clock, cred.FETCH_RETRY_S + 1)
    assert connect_via(provider, server).pair == (USER, A)
    assert provider.status()["source"] == "managed secret" and provider.status()["last_error"] is None


def test_refresh_error_after_good_value_keeps_previous_value():
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    server = FakeServer(A)
    connect_via(provider, server)
    secrets.fail = RuntimeError("throttled")
    tick(provider, clock, cred.CREDENTIAL_TTL_S + 1)
    assert connect_via(provider, server).pair == (USER, A)
    st = provider.status()
    assert st["last_error"] == "RuntimeError" and st["source"] == "managed secret"


def test_genuinely_wrong_password_bounded_attempts_then_original_error():
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    server = FakeServer()                      # accepts nothing
    secrets.password = C
    clock.t += cred.MIN_REFRESH_INTERVAL_S + 1
    with pytest.raises(psycopg.OperationalError, match="password authentication failed"):
        connect_via(provider, server)
    assert server.attempts == [(USER, A), (USER, C), (USER, STATIC)]
    assert secrets.calls == 2                  # initial + exactly one refresh
    with pytest.raises(psycopg.OperationalError):
        connect_via(provider, server)
    assert secrets.calls == 2                  # gated: no loop
    assert len(server.attempts) <= 3 + 3


@pytest.mark.parametrize("msg", [
    "connection failed: connection to server at \"10.0.0.5\", port 5432 failed: Connection refused",
    "connection failed: connection to server at \"10.0.0.5\", port 5432 failed: timeout expired",
    "connection failed: could not translate host name \"x\" to address: Name or service not known",
    "connection failed: FATAL:  sorry, too many clients already",
])
def test_non_auth_errors_do_not_trigger_a_refresh(msg):
    secrets = FakeSecrets(A)
    provider, _ = primed(secrets)
    server = FakeServer(A)
    connect_via(provider, server)
    server.error = psycopg.OperationalError(msg)
    with pytest.raises(psycopg.OperationalError):
        connect_via(provider, server)
    assert secrets.calls == 1 and secrets.pending_calls == 0


def test_auth_failure_detection():
    assert cred.is_auth_failure(auth_error())
    assert cred.is_auth_failure(psycopg.errors.InvalidPassword("x"))          # sqlstate 28P01
    assert cred.is_auth_failure(psycopg.errors.InvalidAuthorizationSpecification("x"))  # 28000
    assert not cred.is_auth_failure(psycopg.OperationalError("connection failed: timeout expired"))


def test_boto3_client_makes_exactly_one_attempt_by_botocores_own_retry_logic(monkeypatch):
    """Not a config assertion: a stubbed HTTP layer answers 500 and we count how many
    times botocore sends the request. Zero retries means one attempt."""
    import io
    from botocore.awsrequest import AWSResponse
    from botocore.exceptions import ClientError

    for k, v in {"AWS_ACCESS_KEY_ID": "AKIAFAKE", "AWS_SECRET_ACCESS_KEY": "fake",
                 "AWS_EC2_METADATA_DISABLED": "true"}.items():
        monkeypatch.setenv(k, v)
    provider = cred.CredentialProvider(secret_id=SECRET_ID, db_host=HOST)
    client = provider._default_client_factory("secretsmanager")
    cfg = client.meta.config
    assert (cfg.connect_timeout, cfg.read_timeout) == (2, 3)

    sent = []

    class Raw:
        def stream(self, *a, **k):
            yield b'{"__type":"InternalFailure","message":"x"}'

    def stub(request, **kw):
        sent.append(1)
        return AWSResponse(request.url, 500, {"content-type": "application/x-amz-json-1.1"}, Raw())

    client.meta.events.register("before-send.secretsmanager.GetSecretValue", stub)
    with pytest.raises(ClientError):
        client.get_secret_value(SecretId="x")
    assert len(sent) == 1
    # Control: the default config really would have retried (so the check above means something).
    from botocore.config import Config
    import boto3
    default = boto3.session.Session().client("secretsmanager", region_name="us-east-2",
                                             config=Config(connect_timeout=2, read_timeout=3))
    sent.clear()
    default.meta.events.register("before-send.secretsmanager.GetSecretValue", stub)
    with pytest.raises(ClientError):
        default.get_secret_value(SecretId="x")
    assert len(sent) > 1


def test_noisy_loggers_are_pinned_to_warning():
    for name in ("botocore", "boto3", "urllib3"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING


def test_fork_reset_unblocks_a_provider_whose_thread_did_not_survive():
    provider, _ = make_provider(FakeSecrets(A))
    provider._inflight = True                       # as inherited from a parent mid-fetch
    provider._reset_after_fork()
    assert provider._inflight is False
    provider.start()
    assert provider.wait_idle() and provider.snapshot()[0].password == A


# ── watchdog, race, early start ──────────────────────────────────────────

def _wait_entered(secrets, n, timeout=2.0):
    end = time.monotonic() + timeout
    while secrets.entered < n and time.monotonic() < end:
        time.sleep(0.01)


def _hang_until_capped(provider, clock, secrets):
    """Drive the provider until MAX_ABANDONED_THREADS fetch threads are hung and abandoned."""
    for _ in range(40):                      # 130 s steps: past the watchdog and every back-off, inside the cool-off
        clock.t += 130
        provider.snapshot()
        time.sleep(0.03)
        if provider._abandoned >= cred.MAX_ABANDONED_THREADS:
            break
    assert provider._abandoned == cred.MAX_ABANDONED_THREADS


def test_hung_fetch_threads_are_abandoned_capped_and_fetching_resumes(caplog):
    caplog.set_level(logging.DEBUG)
    secrets = FakeSecrets(A)
    secrets.hang = threading.Event()
    provider, clock = make_provider(secrets)
    release = secrets.hang
    try:
        provider.start()
        _wait_entered(secrets, 1)
        clock.t += cred.FETCH_WATCHDOG_S - 1
        provider.snapshot()
        assert secrets.entered == 1                       # not yet considered dead
        _hang_until_capped(provider, clock, secrets)
        assert secrets.entered == cred.MAX_ABANDONED_THREADS        # bounded leak
        clock.t += 100
        provider.snapshot()
        time.sleep(0.05)
        assert secrets.entered == cred.MAX_ABANDONED_THREADS        # paused while 3 are still hung
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert provider._final is None                    # NOT a permanent state
        assert provider.health()["refresh"] == "paused"
        # Cool-off: with the threads still hung, one new fetch is allowed after 10 minutes.
        clock.t += cred.HUNG_COOLOFF_S + 1
        provider.snapshot()
        _wait_entered(secrets, cred.MAX_ABANDONED_THREADS + 1)
        assert secrets.entered == cred.MAX_ABANDONED_THREADS + 1
    finally:
        secrets.hang = None
        release.set()
    time.sleep(0.3)                                       # stale threads exit
    assert provider._abandoned <= 1                       # the cool-off thread may still be flagged
    # Recovery without a restart: fetching resumes as soon as the count is below the cap.
    clock.t += 5000
    provider.snapshot()
    assert provider.wait_idle()
    assert provider.snapshot()[0].password == A
    assert provider.health()["refresh"] == "ok"


def test_a_successful_round_resets_the_hung_count():
    secrets = FakeSecrets(A)
    secrets.hang = threading.Event()
    release = secrets.hang
    provider, clock = make_provider(secrets)
    try:
        provider.start()
        _wait_entered(secrets, 1)
        clock.t += 1000
        provider.snapshot()                               # abandoned once
        assert provider._abandoned == 1
        secrets.hang = None                               # the network is back
        clock.t += 1000
        provider.snapshot()
        assert provider.wait_idle()
        assert provider._abandoned == 0 and provider.snapshot()[0].password == A
    finally:
        release.set()
    time.sleep(0.1)
    assert provider._abandoned == 0                       # late exits never go negative


def test_with_the_cap_hit_a_rejected_login_still_succeeds_without_waiting():
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    secrets.hang = threading.Event()
    release = secrets.hang
    try:
        _hang_until_capped(provider, clock, secrets)
        server = FakeServer(STATIC)                       # cached A is now rejected
        t0 = time.monotonic()
        assert connect_via(provider, server).pair == (USER, STATIC)      # last candidate: static
        assert time.monotonic() - t0 < 0.5
        provider.adopt(cred.Credentials(USER, A), "managed secret")
        provider._pending = cred.Credentials(USER, B)
        server = FakeServer(B)                            # pending is accepted
        t0 = time.monotonic()
        assert connect_via(provider, server).pair == (USER, B)
        assert time.monotonic() - t0 < 0.5
        provider.adopt(cred.Credentials(USER, A), "managed secret")
        provider._pending = None
        server = FakeServer(C)
        provider._good = cred.Credentials(USER, C)        # last known good
        assert connect_via(provider, server).pair == (USER, C)
    finally:
        secrets.hang = None
        release.set()
    time.sleep(0.2)


def test_rotation_is_survived_after_three_historical_hangs():
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    secrets.hang = threading.Event()
    release = secrets.hang
    try:
        _hang_until_capped(provider, clock, secrets)
    finally:
        secrets.hang = None
        release.set()
    time.sleep(0.3)                                       # the three hung fetches have finished
    assert provider._abandoned == 0
    server = FakeServer(B)                                # a rotation happens now
    secrets.password, secrets.version = B, "v2"
    clock.t += 5000
    assert connect_via(provider, server).pair == (USER, B)


@pytest.mark.asyncio
async def test_probe_shows_paused_and_failing_refresh_and_returns_to_ok(monkeypatch):
    from sqlalchemy import create_engine as ce
    from sqlalchemy.orm import sessionmaker
    from app.db import database
    from app.services import system_probes as sp

    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    monkeypatch.setattr(cred, "_active_provider", provider)
    eng = ce("sqlite://")
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=eng))
    monkeypatch.setattr(database, "engine", eng)
    sp._PG_FLIGHT.clear()

    res = await sp.probe_postgres(object())
    assert res.status == "ok" and res.meta["credential_refresh"] == "ok"

    # failing for longer than the bound
    secrets.fail = RuntimeError("down")
    for _ in range(12):
        tick(provider, clock, max(provider._next_attempt - clock(), 1))
        if provider.health()["degraded"]:
            break
    res = await sp.probe_postgres(object())
    assert res.status == "degraded" and res.meta["credential_refresh"] == "failing"
    assert "failing" in res.detail and "30 minutes" in res.detail
    for needle in (A, STATIC, SECRET_ID, "RuntimeError"):
        assert needle not in json.dumps({"d": res.detail, "m": res.meta})
    secrets.fail = None
    tick(provider, clock, max(provider._next_attempt - clock(), 1))
    res = await sp.probe_postgres(object())
    assert res.status == "ok" and res.meta["credential_refresh"] == "ok"

    # paused for hung fetches
    secrets.hang = threading.Event()
    release = secrets.hang
    try:
        _hang_until_capped(provider, clock, secrets)
        res = await sp.probe_postgres(object())
        assert res.status == "degraded" and res.meta["credential_refresh"] == "paused"
        assert "paused" in res.detail
    finally:
        secrets.hang = None
        release.set()
    time.sleep(0.3)
    clock.t += 5000
    provider.snapshot()
    assert provider.wait_idle()
    res = await sp.probe_postgres(object())
    assert res.status == "ok" and res.meta["credential_refresh"] == "ok"


def test_an_abandoned_thread_does_not_write_provider_caches():
    secrets = FakeSecrets(A)
    secrets.hang = threading.Event()
    release = secrets.hang
    clock = Clock()
    rds = FakeRds([rds_instance()])
    provider = cred.CredentialProvider(secret_id=None, db_host=HOST, expected_user=USER,
                                       client_factory=factory_for(secrets, rds), clock=clock, wall=clock)
    provider.start()
    _wait_entered(secrets, 1)
    clock.t += 1000
    provider.snapshot()                                   # abandoned; _want_pending must be cleared
    assert provider._want_pending is False
    secrets.hang = None
    release.set()
    time.sleep(0.2)
    assert provider._creds is None and provider._epoch == 1   # the late result changed nothing


def test_a_thread_that_dies_with_an_exception_backs_off_instead_of_respawning(monkeypatch):
    secrets = FakeSecrets(A)
    provider, clock = make_provider(secrets)

    def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(provider, "_apply_locked", boom)
    provider.start()
    assert provider.wait_idle()
    assert provider._next_attempt - clock() >= cred.FETCH_BACKOFF_S[0]
    n = secrets.entered
    for _ in range(5):                                    # every connect calls snapshot()
        provider.snapshot()
    assert provider.wait_idle() and secrets.entered == n


def test_rescue_still_asks_for_awspending_when_a_refresh_landed_between_snapshot_and_rescue():
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    cached, epoch = provider.snapshot()                   # the connect looked here (A) ...
    clock.t += cred.CREDENTIAL_TTL_S + 1
    provider.snapshot()                                   # ... then a TTL refresh landed
    assert provider.wait_idle() and provider.snapshot()[1] != epoch
    secrets.pending = B                                   # W1: pending holds the new password
    pending_before = secrets.pending_calls
    out = provider.rescue(epoch, rejected={cached.pair()})   # A was already rejected on this connect
    assert secrets.pending_calls == pending_before + 1
    assert cred.Credentials(USER, B) in [c for c, _ in out]


def test_warm_starts_the_background_fetch_without_waiting(monkeypatch):
    secrets = FakeSecrets(A)
    secrets.hang = threading.Event()
    provider, _ = make_provider(secrets)
    monkeypatch.setattr(cred, "_active_provider", provider)
    try:
        t0 = time.monotonic()
        cred.warm()
        assert time.monotonic() - t0 < 0.5
        deadline = time.monotonic() + 2
        while secrets.entered < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert secrets.entered == 1
        cred.warm()                                       # idempotent
        time.sleep(0.05)
        assert secrets.entered == 1
    finally:
        secrets.hang.set()
    assert provider.wait_idle()
    cred.warm()
    assert provider.wait_idle() and secrets.entered == 1  # an attempt was made: warm() does not repeat it


# ── configuration and discovery ──────────────────────────────────────────

def _env(**kw):
    base = {"DB_DYNAMIC_CREDENTIALS": "", "DB_CREDENTIALS_SECRET_ID": "", "APP_ENV": ""}
    base.update(kw)
    return base


def test_explicit_secret_id_wins_and_no_rds_call():
    secrets, rds = FakeSecrets(A), FakeRds([rds_instance()])
    f = factory_for(secrets, rds)
    p = cred.build_provider(URL, env=_env(DB_CREDENTIALS_SECRET_ID="my-explicit-secret"), client_factory=f)
    p.start()
    assert p.wait_idle() and p.snapshot()[0].password == A
    assert "rds" not in f.calls


def test_discovery_by_endpoint_match():
    other = rds_instance(host="other.abc.us-east-2.rds.amazonaws.com", arn="arn:wrong")
    secrets, rds = FakeSecrets(A), FakeRds([other, rds_instance()])
    p = cred.build_provider(URL, env=_env(), client_factory=factory_for(secrets, rds))
    p.start()
    assert p.wait_idle() and p.snapshot()[0].password == A and rds.calls == 1
    assert p.snapshot()[0].password == A and rds.calls == 1


def test_discovery_no_match_is_final_static_and_logged(caplog):
    caplog.set_level(logging.DEBUG)
    rds = FakeRds([rds_instance(host="other.rds.amazonaws.com")])
    clock = Clock()
    p = cred.build_provider(URL, env=_env(), client_factory=factory_for(FakeSecrets(A), rds), clock=clock)
    p.start()
    assert p.wait_idle() and p.snapshot()[0] is None and p.status()["source"] == "static"
    clock.t += 100000
    p.snapshot()
    assert p.wait_idle() and rds.calls == 1
    assert any(r.levelno == logging.WARNING and "no RDS instance matched" in r.getMessage()
               for r in caplog.records)


def test_discovery_failure_is_retried_with_backoff():
    rds = FakeRds([rds_instance()])
    rds.fail = RuntimeError("denied")
    clock = Clock()
    p = cred.build_provider(URL, env=_env(), client_factory=factory_for(FakeSecrets(A), rds), clock=clock)
    p.start()
    assert p.wait_idle() and p.snapshot()[0] is None and p.status()["last_error"] == "RuntimeError"
    rds.fail = None
    tick(p, clock, cred.FETCH_RETRY_S + 1)
    assert p.snapshot()[0].password == A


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
    assert f.calls == []                                     # building a provider calls nothing


def test_non_rds_host_without_explicit_id_makes_no_aws_call():
    f = factory_for(FakeSecrets(A), FakeRds([rds_instance()]))
    assert cred.build_provider("postgresql+psycopg://u:p@localhost:5432/x", env=_env(), client_factory=f) is None
    assert cred.build_provider("sqlite://", env=_env(), client_factory=f) is None
    assert f.calls == []


# ── no secrets in logs or status output ──────────────────────────────────

def test_no_secret_material_in_logs_or_status(caplog):
    caplog.set_level(logging.DEBUG)
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    server = FakeServer(A)
    connect_via(provider, server)
    server.accepted = {(USER, B)}
    secrets.password, secrets.version = B, "v2"
    clock.t += 60
    connect_via(provider, server)                                  # auth failure -> refresh
    secrets.fail = RuntimeError(f"boom {B} {URL}")
    tick(provider, clock, cred.CREDENTIAL_TTL_S + 1)               # refresh failure
    server.accepted = {(USER, STATIC)}
    connect_via(provider, server)                                  # static wins

    text = "\n".join(r.getMessage() + (str(r.exc_info) if r.exc_info else "") for r in caplog.records)
    for needle in (A, B, STATIC, URL, SECRET_ID):
        assert needle not in text
    assert "credentials changed" in text
    assert "authentication failure" in text
    assert "refresh failed" in text and "RuntimeError" in text
    assert "only the static DATABASE_URL credentials were accepted" in text

    blob = json.dumps(provider.status())
    for needle in (A, B, STATIC, URL, SECRET_ID):
        assert needle not in blob


def test_log_lines_are_rate_limited(caplog):
    caplog.set_level(logging.DEBUG)
    secrets = FakeSecrets(A)
    secrets.fail = RuntimeError("x")
    provider, clock = make_provider(secrets)
    provider.start()
    assert provider.wait_idle()
    for _ in range(4):                                   # rounds at +30 s, +90 s, +210 s, +510 s
        tick(provider, clock, provider._next_attempt - clock())
    failures = [r for r in caplog.records if "refresh failed" in r.getMessage()]
    assert secrets.calls == 5 and len(failures) == 4     # the +30 s round is inside the 60 s window


# ── probe and health ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_probe_reports_credential_source_and_distinguishes_failures(monkeypatch):
    from sqlalchemy import create_engine as ce
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import sessionmaker
    from app.db import database
    from app.services import system_probes as sp

    provider, _ = primed(FakeSecrets(A))
    monkeypatch.setattr(cred, "_active_provider", provider)

    eng = ce("sqlite://")
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=eng))
    monkeypatch.setattr(database, "engine", eng)
    res = await sp.probe_postgres(object())
    assert res.status == "ok" and "managed secret" in res.detail
    assert res.meta == {"credential_source": "managed secret", "credential_refresh": "ok"}   # public: nothing else
    out = json.dumps({"detail": res.detail, "meta": res.meta})
    for needle in (A, STATIC, URL, SECRET_ID, "rds!db", "refreshed", "RuntimeError"):
        assert needle not in out

    def failing(exc):
        class S:
            def __call__(self):
                raise exc
        return S()

    cases = [(auth_error(), "auth", "authentication failed"),
             (psycopg.OperationalError("connection failed: Connection refused"), "unreachable", "unreachable"),
             (psycopg.OperationalError("connection failed: FATAL:  sorry, too many clients already"),
              "connection_failed", "connection failed")]
    for err, failure, text in cases:
        monkeypatch.setattr(database, "SessionLocal", failing(OperationalError("SELECT 1", {}, err)))
        res = await sp.probe_postgres(object())
        assert res.status == "down" and text in res.detail.lower()
        assert res.meta["failure"] == failure


def test_health_classification_helper():
    from sqlalchemy.exc import OperationalError
    assert cred.classify_db_failure(OperationalError("x", {}, auth_error())) == "auth_failed"
    assert cred.classify_db_failure(OperationalError("x", {}, psycopg.OperationalError("refused"))) == "unreachable"
    assert cred.classify_db_failure(
        OperationalError("x", {}, psycopg.OperationalError("FATAL: sorry, too many clients already"))
    ) == "connection_failed"
    assert cred.classify_db_failure(ValueError("x")) == "error"


@pytest.mark.asyncio
async def test_health_database_check_never_blocks_the_event_loop(fresh_health_state, monkeypatch):
    main = fresh_health_state

    def slow_session():
        time.sleep(1.0)
        raise AssertionError("not reached within the timeout")

    monkeypatch.setattr(main, "SessionLocal", slow_session)
    monkeypatch.setattr(main, "HEALTH_DB_TIMEOUT_S", 0.2)
    ticks = []

    async def heartbeat():
        for _ in range(8):
            ticks.append(time.monotonic())
            await asyncio.sleep(0.02)

    t0 = time.monotonic()
    hb = asyncio.create_task(heartbeat())
    resp = await main.health()
    await hb
    body = json.loads(resp.body)
    assert body["checks"]["database"] == "degraded"
    assert time.monotonic() - t0 < 0.9
    assert len(ticks) == 8 and max(b - a for a, b in zip(ticks, ticks[1:])) < 0.15


# ── real engine through the registered listener ──────────────────────────

class _Driver:
    """Replaces psycopg.connect: a permissive MagicMock connection per login."""

    def __init__(self, server):
        self.server, self.conns = server, []

    def __call__(self, *a, **k):
        fake = self.server.connect(*a, **k)         # raises psycopg.OperationalError on bad login
        conn = mock.MagicMock(name="dbapi_conn")
        conn.alive, conn.pair = True, fake.pair
        self.conns.append(conn)
        return conn


def _real_engine(monkeypatch, provider, server):
    driver = _Driver(server)
    monkeypatch.setattr(psycopg, "connect", driver)
    eng = create_engine(URL, pool_pre_ping=True, pool_size=2, max_overflow=2,
                        connect_args={"connect_timeout": 5})
    monkeypatch.setattr(eng.dialect, "initialize", lambda c: None)
    monkeypatch.setattr(eng.dialect, "do_ping", lambda dbc: dbc.alive)
    assert cred.install_dynamic_credentials(eng, provider)
    return eng, driver


def test_real_engine_first_connect_rotation_preping_and_dispose(monkeypatch):
    secrets = FakeSecrets(A)
    provider, clock = primed(secrets)
    server = FakeServer(A)
    eng, driver = _real_engine(monkeypatch, provider, server)

    # first connect goes through the registered do_connect listener
    c1 = eng.connect()
    assert server.attempts == [(USER, A)]

    # rotation: the next NEW connection (c1 still checked out) retries transparently
    server.accepted = {(USER, B)}
    secrets.password, secrets.version = B, "v2"
    clock.t += 60
    c2 = eng.connect()
    assert [p for p in server.attempts][-2:] == [(USER, A), (USER, B)]
    assert secrets.calls == 2
    assert all(p.get("connect_timeout") == 5 for p in server.params)   # every attempt is bounded
    first_raw, second_raw = driver.conns[0], driver.conns[1]
    assert second_raw.pair == (USER, B)
    c1.close()
    c2.close()
    first_raw.close.assert_not_called()          # existing connections are not closed

    # pool_pre_ping: a dead pooled connection is replaced through the hook
    first_raw.alive = False
    second_raw.alive = False
    n = len(driver.conns)
    c3 = eng.connect()
    assert len(driver.conns) == n + 1 and driver.conns[-1].pair == (USER, B)
    c3.close()

    # dispose() then a new connect goes through the hook again
    eng.dispose()
    c4 = eng.connect()
    assert driver.conns[-1].pair == (USER, B) and len(driver.conns) == n + 2
    c4.close()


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


# Every create_engine( under backend/app must either be the hooked engine or be listed
# here with the reason it does not need the hook. A new one fails this test.
ENGINE_ALLOWLIST = {
    "app/db/database.py": "the app engine; the hook is attached right after it",
    "app/services/admin_db_explorer.py": "separate read-only role with its own static URL, not the master user",
    "app/services/copilot/evalkit.py": "in-memory sqlite for offline evals",
}


def _engine_sites(source: str):
    """Engine/connection creation sites found in real code (comments and docstrings are ignored)."""
    import ast
    sites = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            owner = f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else ""
            if name in ("create_engine", "create_async_engine"):
                sites.append(name)
            elif name == "connect" and owner in ("psycopg", "psycopg2", "asyncpg"):
                sites.append(f"{owner}.connect")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod.split(".")[0] in ("psycopg_pool", "psycopg2", "asyncpg") and mod != "psycopg2.extras":
                sites.append(f"from {mod}")
            if mod == "psycopg" and any(a.name in ("connect", "AsyncConnection") for a in node.names):
                sites.append("from psycopg import connect")
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] in ("psycopg_pool", "asyncpg"):
                    sites.append(f"import {a.name}")
    return sites


def test_engine_scan_sees_real_sites_and_ignores_comments_and_docstrings():
    assert _engine_sites("create_engine(u)\nsqlalchemy.create_async_engine(u)") == ["create_engine", "create_async_engine"]
    assert _engine_sites("import psycopg\npsycopg.connect(x)") == ["psycopg.connect"]
    assert _engine_sites("from psycopg import connect") == ["from psycopg import connect"]
    assert _engine_sites("import psycopg_pool") == ["import psycopg_pool"]
    assert _engine_sites('"""create_engine(x)"""\n# create_engine(y)\nx = 1') == []


def test_every_engine_under_backend_app_is_hooked_or_allowlisted():
    root = BACKEND / "app"
    found = {}
    for path in root.rglob("*.py"):
        sites = _engine_sites(path.read_text())
        if sites:
            found[path.relative_to(BACKEND).as_posix()] = sites
    unexpected = sorted(set(found) - set(ENGINE_ALLOWLIST))
    assert not unexpected, f"new engine without the credential hook or an allowlist reason: {unexpected}"
    assert found["app/db/database.py"] == ["create_engine"]           # exactly one, and it is hooked
    assert "attach_to_engine(engine" in (root / "db/database.py").read_text()
    for rel, reason in ENGINE_ALLOWLIST.items():
        assert reason, rel
    assert "from app.db.database import engine" in (root / "services/news_intel/worker.py").read_text()


# ── /health single flight, connect timeout ───────────────────────────────

@pytest.fixture
def fresh_health_state():
    from app import main
    main._HEALTH_DB.reset()
    yield main
    main._HEALTH_DB.reset()


@pytest.mark.asyncio
async def test_40_concurrent_health_calls_start_exactly_one_database_check(fresh_health_state, monkeypatch):
    main = fresh_health_state
    started, release = [], threading.Event()

    def blocking_session():
        started.append(1)
        release.wait(5)
        return mock.MagicMock()

    monkeypatch.setattr(main, "SessionLocal", blocking_session)
    monkeypatch.setattr(main, "HEALTH_DB_TIMEOUT_S", 0.3)
    t0 = time.monotonic()
    try:
        results = await asyncio.gather(*[main.health() for _ in range(40)])
    finally:
        release.set()
    assert len(started) == 1
    assert time.monotonic() - t0 < 1.5
    assert all(json.loads(r.body)["checks"]["database"] == "degraded" for r in results)
    await asyncio.sleep(0.1)                           # the one check finishes
    body = json.loads((await main.health()).body)
    assert body["checks"]["database"] == "ok" and len(started) == 2


@pytest.mark.asyncio
async def test_health_returns_last_known_status_with_age_while_a_check_is_running(fresh_health_state, monkeypatch):
    main = fresh_health_state
    session = mock.MagicMock()
    monkeypatch.setattr(main, "SessionLocal", lambda: session)
    assert json.loads((await main.health()).body)["checks"]["database"] == "ok"

    release = threading.Event()

    def blocking_session():
        release.wait(5)
        return session

    monkeypatch.setattr(main, "SessionLocal", blocking_session)
    monkeypatch.setattr(main, "HEALTH_DB_TIMEOUT_S", 0.3)
    try:
        first = asyncio.create_task(main.health())     # starts the slow check
        await asyncio.sleep(0.05)
        t0 = time.monotonic()
        body = json.loads((await main.health()).body)  # in flight, under the timeout: last known, at once
        assert time.monotonic() - t0 < 0.1
        assert body["checks"]["database"] == "ok" and body["database_age_s"] >= 0
        await first                                    # times out at 0.3 s
        body = json.loads((await main.health()).body)  # in flight longer than the timeout
        assert body["checks"]["database"] == "degraded" and "database_age_s" in body
    finally:
        release.set()


def test_connect_args_carry_a_connect_timeout_for_postgres_only():
    from app.db import database
    pg = "postgresql+psycopg://u:p@h/x"
    assert database.build_connect_args(pg, {})["connect_timeout"] == database.DEFAULT_CONNECT_TIMEOUT_S == 5
    assert database.build_connect_args(pg, {"DB_CONNECT_TIMEOUT_S": "9"})["connect_timeout"] == 9
    assert database.build_connect_args(pg, {"DB_CONNECT_TIMEOUT_S": "  "})["connect_timeout"] == 5
    assert database.build_connect_args(pg, {"DB_CONNECT_TIMEOUT_S": "junk"})["connect_timeout"] == 5
    assert "connect_timeout" not in database.build_connect_args(pg, {"DB_CONNECT_TIMEOUT_S": "0"})
    both = database.build_connect_args(pg, {})
    assert both["options"] == "-c statement_timeout=60000"          # merged with the existing option
    assert database.build_connect_args("sqlite:///x.db", {}) == {}
    assert database.build_connect_args("postgresql://u:p@pool-pooler.h/x", {}) == {"connect_timeout": 5}


def test_psycopg_accepts_connect_timeout_as_a_connect_keyword():
    from psycopg.conninfo import make_conninfo
    assert "connect_timeout=5" in make_conninfo(host="h", connect_timeout=5)


def test_production_engine_is_created_with_the_connect_timeout():
    code = ("import psycopg\n"
            "seen = {}\n"
            "def fake(*a, **k):\n    seen.update(k); raise psycopg.OperationalError('stop')\n"
            "psycopg.connect = fake\n"
            "import app.db.database as d\n"
            "try:\n    d.engine.connect()\nexcept Exception: pass\n"
            "print('CT=%s' % seen.get('connect_timeout'))")
    r = _run(code, DATABASE_URL=f"postgresql://quantadmin:pw@{HOST}/q", DB_DYNAMIC_CREDENTIALS="0")
    assert r.returncode == 0, r.stderr
    assert "CT=5" in r.stdout


@pytest.mark.asyncio
async def test_status_probe_does_not_stack_checks_while_one_is_stuck(monkeypatch):
    from app.db import database
    from app.services import system_probes as sp

    sp._PG_FLIGHT.clear()
    started, release = [], threading.Event()

    def stuck_session():
        started.append(1)
        release.wait(5)
        return mock.MagicMock()

    monkeypatch.setattr(database, "SessionLocal", stuck_session)
    try:
        first = asyncio.create_task(sp.probe_postgres(object()))
        await asyncio.sleep(0.05)
        first.cancel()                                   # the collector's timeout
        res = await sp.probe_postgres(object())
        assert res.status == "degraded" and res.meta["failure"] == "slow" and len(started) == 1
    finally:
        release.set()
        await asyncio.sleep(0.1)
        sp._PG_FLIGHT.clear()


@pytest.mark.asyncio
async def test_health_timeout_path_also_reports_the_age_of_the_remembered_value(fresh_health_state, monkeypatch):
    main = fresh_health_state
    session = mock.MagicMock()
    monkeypatch.setattr(main, "SessionLocal", lambda: session)
    await main.health()                                   # remembers "ok"
    release = threading.Event()

    def blocking():
        release.wait(5)
        return session

    monkeypatch.setattr(main, "SessionLocal", blocking)
    monkeypatch.setattr(main, "HEALTH_DB_TIMEOUT_S", 0.1)
    try:
        body = json.loads((await main.health()).body)     # starts the check, times out waiting for it
    finally:
        release.set()
    assert body["checks"]["database"] == "degraded" and "database_age_s" in body


def test_provider_client_uses_only_the_default_credential_chain(monkeypatch):
    """config_aws refuses to inject AWS identity/endpoint names from the application
    secret, and the provider never reads or passes them: the instance role is used."""
    import boto3
    session = mock.MagicMock()
    monkeypatch.setattr(boto3.session, "Session", lambda *a, **k: session)
    cred.CredentialProvider(secret_id=SECRET_ID, db_host=HOST)._default_client_factory("secretsmanager")
    (service,), kwargs = session.client.call_args
    assert service == "secretsmanager"
    assert set(kwargs) == {"region_name", "config"}      # no access keys, token, profile or endpoint_url
