"""Runs the REAL ai_guard._LUA_CACHE_PUT script on a throwaway local redis-server (no network, no Docker).

Skipped with a reason when the redis-server binary is not installed."""
import os
import shutil
import socket
import subprocess
import time

import pytest

from app.services import ai_guard

_HAVE_SERVER = shutil.which("redis-server") is not None
# On a developer machine without Redis these tests skip. In CI they must run: a skip there would
# put the Lua script back to "never executed by any test".
pytestmark = pytest.mark.skipif(not _HAVE_SERVER and not os.environ.get("CI"),
                                reason="redis-server binary not installed")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server():
    import redis
    if not _HAVE_SERVER:
        pytest.fail("redis-server is required in CI for the real Lua script tests (apt-get install redis-server)")
    port = _free_port()
    proc = subprocess.Popen(["redis-server", "--port", str(port), "--bind", "127.0.0.1", "--save", "", "--appendonly", "no",
                             "--daemonize", "no"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cli = redis.Redis(host="127.0.0.1", port=port, decode_responses=True, socket_timeout=2)
    for _ in range(100):
        if proc.poll() is not None:  # our server died (port taken?): never talk to whatever owns the port
            pytest.fail(f"redis-server exited with code {proc.returncode} before accepting connections")
        try:
            cli.ping()
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    else:
        proc.kill()
        pytest.fail("redis-server did not start")
    try:
        yield cli
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.fixture
def cli(server, monkeypatch):
    server.flushdb()
    monkeypatch.setattr(ai_guard, "_redis_client", lambda: server)
    for n in ("AI_CACHE_REDIS_MAX_TTL_S", "AI_CACHE_REDIS_MAX_VALUE_BYTES", "AI_CACHE_REDIS_DAILY_BYTES"):
        monkeypatch.delenv(n, raising=False)
    ai_guard._mem_cache.clear()
    ai_guard._warn_at.clear()
    return server


def _val(n, seed):
    import random
    random.seed(seed)
    return "".join(random.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(n))


def _size(v):
    return len(ai_guard.cache_encode(v).encode("utf-8"))


def _bkey():
    return ai_guard._k("cachebytes", ai_guard._day())


def _rkey(k):
    return ai_guard._k("cache", k)


def test_budget_boundary_equal_is_stored_one_over_is_refused(cli, monkeypatch):
    a, b, c = _val(3000, 1), _val(3000, 2), _val(3000, 3)
    monkeypatch.setenv("AI_CACHE_REDIS_DAILY_BYTES", str(_size(a) + _size(b)))     # exactly two fit
    ai_guard.cache_set("a", a, 600)
    ai_guard.cache_set("b", b, 600)                                                # used + size == budget: stored
    assert cli.exists(_rkey("a")) and cli.exists(_rkey("b"))
    assert int(cli.get(_bkey())) == _size(a) + _size(b)
    ai_guard.cache_set("c", c, 600)                                                # one more: refused
    assert not cli.exists(_rkey("c")) and int(cli.get(_bkey())) == _size(a) + _size(b)


def test_budget_one_byte_short_refuses(cli, monkeypatch):
    a, b = _val(3000, 4), _val(3000, 5)
    monkeypatch.setenv("AI_CACHE_REDIS_DAILY_BYTES", str(_size(a) + _size(b) - 1))
    ai_guard.cache_set("a", a, 600)
    ai_guard.cache_set("b", b, 600)
    assert cli.exists(_rkey("a")) and not cli.exists(_rkey("b"))


def test_refusal_unlinks_the_old_value(cli, monkeypatch):
    a, b = _val(3000, 6), _val(3000, 7)
    monkeypatch.setenv("AI_CACHE_REDIS_DAILY_BYTES", str(_size(a)))
    ai_guard.cache_set("m", a, 600)
    assert cli.exists(_rkey("m"))
    ai_guard.cache_set("m", b, 600)                                                # budget spent
    assert not cli.exists(_rkey("m"))


def test_stored_key_has_the_ttl_passed_and_counter_has_its_ttl(cli):
    ai_guard.cache_set("t", _val(3000, 8), 600)
    assert 590 <= cli.ttl(_rkey("t")) <= 600
    assert 172000 <= cli.ttl(_bkey()) <= 172800                                     # _DAY_TTL, set with EXPIRE


def test_counter_is_charged_only_on_success(cli, monkeypatch):
    a = _val(3000, 9)
    monkeypatch.setenv("AI_CACHE_REDIS_DAILY_BYTES", str(_size(a)))
    ai_guard.cache_set("a", a, 600)
    before = int(cli.get(_bkey()))
    ai_guard.cache_set("b", _val(3000, 10), 600)                                    # refused
    assert int(cli.get(_bkey())) == before == _size(a)


def test_small_values_are_not_charged_and_not_refused(cli, monkeypatch):
    monkeypatch.setenv("AI_CACHE_REDIS_DAILY_BYTES", "1")
    ai_guard.cache_set("s", "tiny", 30)
    assert cli.get(_rkey("s")) == "tiny" and cli.ttl(_rkey("s")) <= 30
    assert not cli.exists(_bkey())


def test_value_is_stored_with_a_ttl_not_persistently(cli):
    ai_guard.cache_set("t2", _val(3000, 11), 600)
    assert cli.ttl(_rkey("t2")) > 0                                                 # SETEX, never a bare SET (ttl -1)
