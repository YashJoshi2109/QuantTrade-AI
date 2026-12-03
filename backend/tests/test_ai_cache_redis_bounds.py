"""AI result cache: bounded Redis footprint (compression, TTL cap, size/budget guards, read-through)."""
import asyncio
import importlib.util
import json
import math
import pathlib
import random
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services import ai_guard


class FakeRedis:
    """Sync, decode_responses=True style subset of redis-py."""

    def __init__(self):
        self.kv, self.ttls = {}, {}
        self.fail = False

    def _chk(self):
        if self.fail:
            raise ConnectionError("down")

    def get(self, k):
        self._chk()
        return self.kv.get(k)

    def setex(self, k, ttl, v):
        self._chk()
        self.kv[k], self.ttls[k] = v, int(ttl)

    def incrby(self, k, n):
        self._chk()
        self.kv[k] = int(self.kv.get(k, 0)) + int(n)
        return self.kv[k]

    def expire(self, k, ttl):
        self._chk()
        if k in self.kv:
            self.ttls[k] = int(ttl)

    def ttl(self, k):
        if k not in self.kv:
            return -2
        return self.ttls.get(k, -1)

    def delete(self, k):
        self.kv.pop(k, None)
        self.ttls.pop(k, None)

    def scan_iter(self, match=None, count=None):
        pre = match.rstrip("*")
        return iter([k for k in list(self.kv) if k.startswith(pre)])


@pytest.fixture
def redis_fake(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(ai_guard, "_redis_client", lambda: r)
    ai_guard._mem_cache.clear()
    for k in ai_guard._cache_stats:
        ai_guard._cache_stats[k] = 0
    for n in ("AI_CACHE_REDIS_MAX_TTL_S", "AI_CACHE_REDIS_MAX_VALUE_BYTES", "AI_CACHE_REDIS_DAILY_BYTES"):
        monkeypatch.delenv(n, raising=False)
    return r


@pytest.fixture
def pg(monkeypatch):
    from app.db import database
    from app.models.ai_usage import AIResultCache
    eng = create_engine("sqlite://", poolclass=__import__("sqlalchemy.pool", fromlist=["StaticPool"]).StaticPool,
                        connect_args={"check_same_thread": False})
    AIResultCache.__table__.create(eng)
    Session = sessionmaker(bind=eng)
    monkeypatch.setattr(database, "SessionLocal", Session)
    return Session


def _doc(n=40):
    return json.dumps({"sections": [{"t": f"s{i}", "x": "supply chain concentration and regulatory scrutiny. " * 6}
                                    for i in range(n)]})


def _noise(n, seed):
    random.seed(seed)
    return "".join(random.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(n))


def _rkey(k):
    return ai_guard._k("cache", k)


def test_round_trip_compressed(redis_fake):
    v = _doc()
    ai_guard.cache_set("k1", v, 3600)
    stored = redis_fake.kv[_rkey("k1")]
    assert stored.startswith("~z1~") and len(stored) < len(v) / 4
    ai_guard._mem_cache.clear()
    assert ai_guard.cache_get("k1") == v


def test_measured_ratios_on_realistic_values():
    random.seed(1)
    vec = [random.gauss(0, 1) for _ in range(1536)]
    norm = math.sqrt(sum(x * x for x in vec))
    emb = json.dumps([x / norm for x in vec])
    assert len(ai_guard.cache_encode(emb)) < 0.7 * len(emb)       # measured ~0.59: why doc embeddings are not cached
    d = _doc()
    assert len(ai_guard.cache_encode(d)) < 0.1 * len(d)


def test_legacy_uncompressed_value_still_reads(redis_fake):
    redis_fake.kv[_rkey("old")] = "plain legacy value " * 100
    assert ai_guard.cache_get("old") == "plain legacy value " * 100


def test_small_values_stay_plain(redis_fake):
    ai_guard.cache_set("s", "tiny", 60)
    assert redis_fake.kv[_rkey("s")] == "tiny"


def test_corrupt_compressed_value_is_a_miss(redis_fake):
    redis_fake.kv[_rkey("bad")] = "~z1~not-base64-zlib!!"
    assert ai_guard.cache_get("bad") is None


def test_redis_ttl_capped_postgres_keeps_caller_ttl(redis_fake, pg):
    from app.models.ai_usage import AIResultCache
    ai_guard.cache_set("p", _doc(), 120 * 86400, persistent=True)
    assert redis_fake.ttls[_rkey("p")] == 86400
    with pg() as db:
        row = db.get(AIResultCache, "p")
        exp = row.expires_at.replace(tzinfo=timezone.utc)
        assert exp - datetime.now(timezone.utc) > timedelta(days=119)
        assert row.value == _doc()                                # DB copy is the plain value


def test_short_ttl_not_extended(redis_fake):
    ai_guard.cache_set("b", "x", 30)
    assert redis_fake.ttls[_rkey("b")] == 30


def test_read_through_rewarms_redis_from_postgres(redis_fake, pg):
    v = _doc()
    ai_guard.cache_set("rt", v, 10 * 86400, persistent=True)
    redis_fake.kv.clear()
    redis_fake.ttls.clear()
    ai_guard._mem_cache.clear()                                   # Redis lost it (eviction/expiry)
    assert ai_guard.cache_get("rt", persistent=True) == v
    assert redis_fake.kv[_rkey("rt")].startswith("~z1~")
    assert redis_fake.ttls[_rkey("rt")] == 86400
    assert ai_guard.cache_stats()["db_rewarm"] == 1


def test_non_persistent_miss_does_not_touch_postgres(redis_fake, pg):
    assert ai_guard.cache_get("nothing") is None


def test_oversize_value_refused_for_redis_but_kept_in_memory_and_db(redis_fake, pg, monkeypatch):
    monkeypatch.setenv("AI_CACHE_REDIS_MAX_VALUE_BYTES", "2048")
    big = _noise(20000, 2)
    ai_guard.cache_set("big", big, 3600, persistent=True)
    assert _rkey("big") not in redis_fake.kv
    assert ai_guard.cache_stats()["oversize_refused"] == 1
    assert ai_guard.cache_get("big") == big                       # process memory
    ai_guard._mem_cache.clear()
    assert ai_guard.cache_get("big", persistent=True) == big      # Postgres


def test_daily_byte_budget_is_a_hard_ceiling(redis_fake, monkeypatch):
    monkeypatch.setenv("AI_CACHE_REDIS_DAILY_BYTES", "3000")
    for i in range(10):
        ai_guard.cache_set(f"k{i}", _noise(1000, 10 + i), 3600)
    stored = [k for k in redis_fake.kv if k.startswith(ai_guard._k("cache", ""))]
    assert 1 <= len(stored) <= 3
    assert ai_guard.cache_stats()["budget_refused"] >= 7


def test_redis_errors_never_break_callers(redis_fake):
    redis_fake.fail = True
    ai_guard.cache_set("e", _doc(), 3600)                         # must not raise
    assert ai_guard.cache_get("e") == _doc()                      # memory still serves
    ai_guard._mem_cache.clear()
    assert ai_guard.cache_get("e") is None                        # miss, no exception
    assert ai_guard.cache_stats()["redis_errors"] >= 2


# -- status probe -------------------------------------------------------------

class InfoRedis:
    def __init__(self, used, mx, evicted=0, fail_info=False):
        self.used, self.mx, self.evicted, self.fail_info = used, mx, evicted, fail_info

    async def ping(self):
        return True

    async def info(self, section):
        if self.fail_info:
            raise RuntimeError("no info")
        return {"used_memory": self.used, "maxmemory": self.mx} if section == "memory" else {"evicted_keys": self.evicted}


def _probe(r):
    from app.services import system_probes as sp
    return asyncio.run(sp.probe_redis(sp.ProbeContext(redis=r)))


MB = 1048576


def test_probe_ok_below_threshold():
    res = _probe(InfoRedis(100 * MB, 384 * MB, 5))
    assert res.status == "ok" and "26%" in res.detail and "evicted_keys 5" in res.detail
    assert res.meta["used_pct"] == 26.0


def test_probe_degraded_above_threshold():
    res = _probe(InfoRedis(int(383.4 * MB), 384 * MB, 353214))
    assert res.status == "degraded" and "100%" in res.detail and "353214" in res.detail and "evicted" in res.detail


def test_probe_threshold_boundary_and_env(monkeypatch):
    assert _probe(InfoRedis(84 * MB, 100 * MB)).status == "ok"
    assert _probe(InfoRedis(85 * MB, 100 * MB)).status == "degraded"
    monkeypatch.setenv("REDIS_MEMORY_WARN_PCT", "95")
    assert _probe(InfoRedis(90 * MB, 100 * MB)).status == "ok"


def test_probe_no_maxmemory_and_info_failure_do_not_degrade():
    assert _probe(InfoRedis(900 * MB, 0)).status == "ok"
    assert _probe(InfoRedis(1, 1, fail_info=True)).status == "ok"


# -- maintenance script -------------------------------------------------------

def _script():
    p = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "trim_ai_cache.py"
    spec = importlib.util.spec_from_file_location("trim_ai_cache", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _seed(r):
    p = ai_guard._PREFIX
    r.setex(f"{p}:cache:legacy_doc", 30 * 86400, _doc())                # compressible, long ttl
    r.setex(f"{p}:cache:legacy_big", 30 * 86400, _noise(40000, 4))      # stays big after compression
    r.setex(f"{p}:cache:short", 600, "x" * 10)                          # already fine
    r.kv[f"{p}:cache:nottl"] = "y" * 10                                 # no ttl
    r.setex(f"{p}:g:cost:20261202", 172800, "123")                      # counter: must never be touched


def test_script_dry_run_changes_nothing():
    r = FakeRedis()
    _seed(r)
    snap = (dict(r.kv), dict(r.ttls))
    st = _script().trim(r, prefix=ai_guard._PREFIX, apply=False, sleep=lambda s: None)
    assert (r.kv, r.ttls) == snap
    assert st["scanned"] == 4 and st["deleted"] == 1 and st["recompressed"] == 1 and st["ttl_capped"] == 2


def test_script_apply_trims_and_is_idempotent():
    r = FakeRedis()
    _seed(r)
    p = ai_guard._PREFIX
    sleeps = []
    _script().trim(r, prefix=p, apply=True, batch=2, sleep=sleeps.append)
    assert f"{p}:cache:legacy_big" not in r.kv
    doc = r.kv[f"{p}:cache:legacy_doc"]
    assert doc.startswith("~z1~") and ai_guard.cache_decode(doc) == _doc() and r.ttls[f"{p}:cache:legacy_doc"] == 86400
    assert r.ttls[f"{p}:cache:nottl"] == 86400 and r.ttls[f"{p}:cache:short"] == 600
    assert r.kv[f"{p}:g:cost:20261202"] == "123" and r.ttls[f"{p}:g:cost:20261202"] == 172800
    assert sleeps                                                       # paused between batches
    st2 = _script().trim(r, prefix=p, apply=True, sleep=lambda s: None)
    assert st2["deleted"] == 0 and st2["recompressed"] == 0 and st2["ttl_capped"] == 0 and st2["unchanged"] == 3
