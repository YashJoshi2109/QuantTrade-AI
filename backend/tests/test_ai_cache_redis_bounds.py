"""AI result cache: bounded Redis footprint (compression, TTL cap, size/budget guards, read-through)."""
import asyncio
import importlib.util
import json
import math
import pathlib
import random
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services import ai_guard


class _Pipe:
    def __init__(self, r):
        self.r, self.ops = r, []

    def __getattr__(self, name):
        def rec(*a):
            self.ops.append((name, a))
            return self
        return rec

    def execute(self):
        self.r._chk()
        return [getattr(self.r, n)(*a) for n, a in self.ops]


class FakeRedis:
    """Sync, decode_responses=True style subset of redis-py; records every write command in ``cmds``."""

    WRITES = {"setex", "incrby", "expire", "delete", "unlink", "eval"}

    def __init__(self):
        self.kv, self.ttls, self.cmds = {}, {}, []
        self.fail = False
        self.fail_n = 0
        self.fail_eval = False

    def _chk(self):
        if self.fail:
            raise ConnectionError("down")
        if self.fail_n > 0:
            self.fail_n -= 1
            raise ConnectionError("blip")

    def _w(self, name, *a):
        self.cmds.append(name)

    def get(self, k):
        self._chk()
        return self.kv.get(k)

    def setex(self, k, ttl, v):
        self._chk()
        self._w("setex")
        self.kv[k], self.ttls[k] = v, int(ttl)

    def incrby(self, k, n):
        self._chk()
        self._w("incrby")
        self.kv[k] = int(self.kv.get(k, 0)) + int(n)
        return self.kv[k]

    def expire(self, k, ttl):
        self._chk()
        self._w("expire")
        if k in self.kv:
            self.ttls[k] = int(ttl)

    def ttl(self, k):
        if k not in self.kv:
            return -2
        return self.ttls.get(k, -1)

    def strlen(self, k):
        return len(str(self.kv.get(k, "")).encode("utf-8"))

    def delete(self, k):
        self._w("delete")
        self.kv.pop(k, None)
        self.ttls.pop(k, None)

    def unlink(self, k):
        self._w("unlink")
        self.kv.pop(k, None)
        self.ttls.pop(k, None)

    def eval(self, script, numkeys, bkey, ckey, size, budget, ttl, value, day_ttl):
        """Python mirror of ai_guard._LUA_CACHE_PUT (atomic by construction)."""
        self._chk()
        if self.fail_eval:
            raise RuntimeError("unknown command EVAL")
        assert script == ai_guard._LUA_CACHE_PUT and numkeys == 2
        self._w("eval")
        used = int(self.kv.get(bkey, 0))
        if used + int(size) > int(budget):
            self.kv.pop(ckey, None)
            self.ttls.pop(ckey, None)
            return [0, used]
        self.kv[ckey], self.ttls[ckey] = value, int(ttl)
        self.kv[bkey] = used + int(size)
        self.ttls[bkey] = int(day_ttl)
        return [1, used + int(size)]

    def pipeline(self, transaction=False):
        return _Pipe(self)

    def scan_iter(self, match=None, count=None):
        pre = match.rstrip("*")
        return iter([k for k in list(self.kv) if k.startswith(pre)])

    def write_cmds(self):
        return [c for c in self.cmds if c in self.WRITES]


@pytest.fixture
def redis_fake(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(ai_guard, "_redis_client", lambda: r)
    ai_guard._mem_cache.clear()
    ai_guard._warn_at.clear()
    ai_guard._rewarm_skip.clear()
    ai_guard._last_sweep = time.time()      # sweep is exercised explicitly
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


def test_non_persistent_miss_does_not_touch_postgres(redis_fake, monkeypatch):
    from app.db import database
    calls = []
    monkeypatch.setattr(database, "SessionLocal", lambda: calls.append(1))
    assert ai_guard.cache_get("nothing") is None
    ai_guard.cache_set("nothing", "v", 60)
    assert calls == []


def _noise_big(seed, n=3000):
    return _noise(n, seed)


def test_oversize_value_refused_for_redis_but_kept_in_memory_and_db(redis_fake, pg, monkeypatch):
    monkeypatch.setenv("AI_CACHE_REDIS_MAX_VALUE_BYTES", "4096")
    big = _noise(20000, 2)
    ai_guard.cache_set("big", big, 3600, persistent=True)
    assert _rkey("big") not in redis_fake.kv
    assert ai_guard.cache_stats()["oversize_refused"] == 1
    assert ai_guard.cache_get("big") == big                       # process memory
    ai_guard._mem_cache.clear()
    assert ai_guard.cache_get("big", persistent=True) == big      # Postgres


def test_daily_byte_budget_exact_count_and_not_charged_when_refused(redis_fake, monkeypatch):
    vals = [_noise_big(10 + i) for i in range(10)]
    sizes = [len(ai_guard.cache_encode(v).encode("utf-8")) for v in vals]
    assert all(sz >= 2048 for sz in sizes)
    budget = sizes[0] + sizes[1] + 1                              # room for exactly two
    monkeypatch.setenv("AI_CACHE_REDIS_DAILY_BYTES", str(budget))
    for i, v in enumerate(vals):
        ai_guard.cache_set(f"k{i}", v, 3600)
    stored = sorted(k for k in redis_fake.kv if k.startswith(ai_guard._k("cache", "")))
    assert stored == sorted(_rkey(f"k{i}") for i in (0, 1))
    assert ai_guard.cache_stats()["budget_refused"] == 8
    assert redis_fake.kv[ai_guard._k("cachebytes", ai_guard._day())] == sizes[0] + sizes[1]   # refusals not charged


def test_budget_is_charged_in_bytes_not_characters(redis_fake, monkeypatch):
    random.seed(5)
    v = "".join(chr(random.randint(0x4E00, 0x9FFF)) for _ in range(900))      # 2700 bytes, 900 chars
    ai_guard.cache_set("u", v, 3600)
    stored = redis_fake.kv[_rkey("u")]
    assert redis_fake.kv[ai_guard._k("cachebytes", ai_guard._day())] == len(stored.encode("utf-8"))
    ai_guard._mem_cache.clear()
    assert ai_guard.cache_get("u") == v


def test_charge_and_threshold_use_bytes_for_multibyte_values(redis_fake, monkeypatch):
    monkeypatch.setattr(ai_guard, "cache_encode", lambda v: v)                 # keep the multibyte value plain
    v = "\u4e2d" * 1000                                                         # 1000 chars, 3000 bytes
    ai_guard.cache_set("mb", v, 3600)
    assert redis_fake.write_cmds() == ["eval"]                                 # >= 2048 bytes: went through the budget
    assert redis_fake.kv[ai_guard._k("cachebytes", ai_guard._day())] == 3000


def test_refused_write_removes_the_older_value(redis_fake, monkeypatch):
    first, second = _noise_big(1), _noise_big(2)
    sz = len(ai_guard.cache_encode(first).encode("utf-8"))
    monkeypatch.setenv("AI_CACHE_REDIS_DAILY_BYTES", str(sz + 10))             # first fits, second does not
    ai_guard.cache_set("m", first, 3600)
    assert _rkey("m") in redis_fake.kv
    ai_guard.cache_set("m", second, 3600)                                      # same key, budget spent
    assert _rkey("m") not in redis_fake.kv
    ai_guard._mem_cache.clear()
    assert ai_guard.cache_get("m") is None                                     # no stale first value
    # oversize path too
    monkeypatch.setenv("AI_CACHE_REDIS_DAILY_BYTES", str(10 * sz))
    ai_guard.cache_set("o", first, 3600)
    monkeypatch.setenv("AI_CACHE_REDIS_MAX_VALUE_BYTES", "2100")
    ai_guard.cache_set("o", _noise(30000, 7), 3600)
    assert _rkey("o") not in redis_fake.kv


def test_small_state_bypasses_exhausted_budget_and_is_not_charged(redis_fake, monkeypatch):
    monkeypatch.setenv("AI_CACHE_REDIS_DAILY_BYTES", "1")
    ai_guard.cache_set("big", _noise_big(3), 3600)                             # spends / exceeds budget
    assert _rkey("big") not in redis_fake.kv
    ai_guard.cache_set("breaker:m", "rate_limited|1700000000", 600)            # breaker open
    assert redis_fake.kv[_rkey("breaker:m")] == "rate_limited|1700000000"
    ai_guard.cache_set("breaker:m", "", 1)                                     # breaker clear (TTL 1)
    assert redis_fake.kv[_rkey("breaker:m")] == "" and redis_fake.ttls[_rkey("breaker:m")] == 1
    ai_guard.cache_set("x:fail", json.dumps({"n": 1}), 30 * 86400)
    assert redis_fake.ttls[_rkey("x:fail")] == 86400
    assert redis_fake.kv.get(ai_guard._k("cachebytes", ai_guard._day()), 0) == 0


def test_write_and_charge_are_one_round_trip(redis_fake, monkeypatch):
    ai_guard.cache_set("a", _noise_big(4), 3600)
    assert redis_fake.write_cmds() == ["eval"]


def test_budget_warning_is_rate_limited_and_has_no_key_or_value(redis_fake, monkeypatch, caplog):
    import logging
    monkeypatch.setenv("AI_CACHE_REDIS_DAILY_BYTES", "1")
    ai_guard._warn_at.clear()
    secret_key, val = "secretkeyname", _noise_big(5)
    with caplog.at_level(logging.WARNING, logger=ai_guard.logger.name):
        for _ in range(5):
            ai_guard.cache_set(secret_key, val, 3600)
    msgs = [r.getMessage() for r in caplog.records if "budget" in r.getMessage()]
    assert len(msgs) == 1 and secret_key not in msgs[0] and val[:40] not in msgs[0]
    assert ai_guard.cache_stats()["budget_refused"] == 5


def test_redis_errors_never_break_callers(redis_fake):
    redis_fake.fail = True
    ai_guard.cache_set("e", _doc(), 3600)                         # must not raise
    assert ai_guard.cache_get("e") == _doc()                      # memory still serves
    ai_guard._mem_cache.clear()
    assert ai_guard.cache_get("e") is None                        # miss, no exception
    assert ai_guard.cache_stats()["redis_errors"] >= 2


# -- codec ----------------------------------------------------------------------

def test_codec_marker_lookalikes_round_trip():
    import base64
    import zlib
    for v in ["~z1~" + base64.b64encode(zlib.compress(b"hello")).decode(), "~p1~abc", "~z9~x", "~z1~"]:
        enc = ai_guard.cache_encode(v)
        assert ai_guard.cache_decode(enc) == v
    assert ai_guard.cache_decode("~z1~" + base64.b64encode(zlib.compress(b"hello")).decode()) == "hello"   # real z value
    assert ai_guard.cache_encode("~tilde but no marker") == "~tilde but no marker"


def test_codec_threshold_unicode_and_empty():
    assert ai_guard.cache_encode("") == "" and ai_guard.cache_decode("") == ""
    assert ai_guard.cache_encode("a" * 511) == "a" * 511                       # below 512 bytes: plain
    assert ai_guard.cache_encode("a" * 512).startswith("~z1~")                 # at 512: compressed
    u = "\u00e9" * 256                                                          # 256 chars = 512 bytes
    assert ai_guard.cache_encode(u).startswith("~z1~")
    assert ai_guard.cache_decode(ai_guard.cache_encode(u)) == u
    assert ai_guard.cache_encode("\u00e9" * 255) == "\u00e9" * 255                # 510 bytes
    for v in ("\U0001f600" * 300, "caf\u00e9 " * 200):
        assert ai_guard.cache_decode(ai_guard.cache_encode(v)) == v


# -- read-through details ----------------------------------------------------------

def _insert_row(pg, key, value, expires_at):
    from app.models.ai_usage import AIResultCache
    with pg() as db:
        db.add(AIResultCache(key=key, value=value, expires_at=expires_at))
        db.commit()


def test_read_through_naive_none_and_expired_expires_at(redis_fake, pg):
    now = datetime.now(timezone.utc)
    _insert_row(pg, "naive", "v-naive", (now + timedelta(hours=2)).replace(tzinfo=None))
    _insert_row(pg, "none", "v-none", None)
    _insert_row(pg, "dead", "v-dead", now - timedelta(hours=1))
    assert ai_guard.cache_get("naive", persistent=True) == "v-naive"
    assert 0 < redis_fake.ttls[_rkey("naive")] <= 7200
    assert ai_guard.cache_get("none", persistent=True) == "v-none"
    assert redis_fake.ttls[_rkey("none")] == 86400
    assert ai_guard.cache_get("dead", persistent=True) is None
    assert _rkey("dead") not in redis_fake.kv


def test_db_rewarm_counts_only_written_rewarms(redis_fake, pg, monkeypatch):
    monkeypatch.setenv("AI_CACHE_REDIS_MAX_VALUE_BYTES", "4096")
    ai_guard.cache_set("huge", _noise(30000, 8), 3600, persistent=True)
    ai_guard._mem_cache.clear()
    assert ai_guard.cache_get("huge", persistent=True) is not None
    assert ai_guard.cache_stats()["db_rewarm"] == 0                            # refused: not a re-warm
    ai_guard.cache_set("ok", _doc(), 3600, persistent=True)
    redis_fake.kv.pop(_rkey("ok"))
    ai_guard._mem_cache.clear()
    ai_guard.cache_get("ok", persistent=True)
    assert ai_guard.cache_stats()["db_rewarm"] == 1


def test_large_blob_like_tts_is_process_cached_only_and_never_touches_postgres(redis_fake, monkeypatch):
    import base64
    from app.db import database
    calls = []
    monkeypatch.setattr(database, "SessionLocal", lambda: calls.append(1))
    random.seed(9)
    audio = base64.b64encode(bytes(random.getrandbits(8) for _ in range(225_000))).decode()    # ~300 KB text
    assert len(audio) > 290_000
    ai_guard.cache_set("tts:abc", audio, 7 * 86400)
    assert _rkey("tts:abc") not in redis_fake.kv                               # Redis refused as oversize
    assert ai_guard.cache_get("tts:abc") == audio                              # in-process copy
    assert calls == []


def test_tts_synthesize_is_not_persistent(monkeypatch):
    from app.services import tts_service
    seen = {}
    monkeypatch.setattr(tts_service, "_api_key", lambda: "k")
    monkeypatch.setattr(ai_guard, "cache_get", lambda key, persistent=False: seen.setdefault("get", persistent) and None)
    monkeypatch.setattr(ai_guard, "cache_set", lambda key, v, ttl, persistent=False: seen.__setitem__("set", persistent))

    class Res:
        def commit(self, **kw): pass
        def release(self): pass

    class Resp:
        status_code, content, text = 200, b"mp3", ""

    class Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, *a, **kw): return Resp()

    monkeypatch.setattr(ai_guard, "reserve", lambda *a, **kw: Res())
    monkeypatch.setattr(tts_service.httpx, "Client", Client)
    assert tts_service.synthesize("hello", "voice1") == b"mp3"
    assert seen == {"get": False, "set": False}


# -- document vs query embeddings ---------------------------------------------------

def test_document_embeddings_are_not_cached_but_query_embeddings_are(redis_fake, monkeypatch):
    from app.services.agentic import bedrock_client as bc

    class Emb:
        def __init__(self): self.n = 0
        def embed_query(self, t): self.n += 1; return [0.1, 0.2, 0.3, 0.4]
        def embed_documents(self, ts): self.n += len(ts); return [[0.1, 0.2, 0.3, 0.4] for _ in ts]

    class Res:
        def commit(self, **kw): pass
        def release(self): pass

    emb = Emb()
    monkeypatch.setenv("EMBED_MODEL", "openai:m:4")
    monkeypatch.setattr(bc, "get_embedder", lambda: emb)
    monkeypatch.setattr(ai_guard, "reserve", lambda *a, **kw: Res())
    # documents: no Redis read, no Redis write, nothing in the process cache
    ai_guard._mem_cache.clear()
    bc.embed_texts(["chunk one", "chunk two"])
    bc.embed_texts(["chunk one", "chunk two"])
    assert emb.n == 4
    assert redis_fake.write_cmds() == [] and ai_guard._mem_cache == {}
    # query: cached for 24 h
    assert bc.embed_query("what is revenue") == [0.1, 0.2, 0.3, 0.4]
    assert bc.embed_query("what is revenue") == [0.1, 0.2, 0.3, 0.4]
    assert emb.n == 5
    ttls = [t for k, t in redis_fake.ttls.items() if k.startswith(ai_guard._k("cache", ""))]
    assert ttls == [86400]
    passed = []
    real_set = ai_guard.cache_set
    monkeypatch.setattr(ai_guard, "cache_set", lambda k, v, ttl, **kw: (passed.append(ttl), real_set(k, v, ttl, **kw)))
    bc.embed_query("another question")
    assert passed == [86400]                                                   # the constant the caller passes, not the Redis cap


# -- status probe -------------------------------------------------------------

class InfoRedis:
    def __init__(self, used, mx, evicted=0, fail_info=False, cachebytes=None):
        self.used, self.mx, self.evicted, self.fail_info, self.cb = used, mx, evicted, fail_info, cachebytes

    async def ping(self):
        return True

    async def info(self, section):
        if self.fail_info:
            raise RuntimeError("no info")
        return {"used_memory": self.used, "maxmemory": self.mx} if section == "memory" else {"evicted_keys": self.evicted}

    async def get(self, k):
        return self.cb


def _probe(r, fresh=True):
    from app.services import system_probes as sp
    if fresh:
        sp._REDIS_LAST["at"] = 0.0                                             # extras are cached for 30 s
    return asyncio.run(sp.probe_redis(sp.ProbeContext(redis=r)))


MB = 1048576


@pytest.fixture(autouse=True)
def _reset_probe_state():
    from app.services import system_probes as sp
    sp._REDIS_LAST.clear()


def test_probe_ok_below_threshold():
    res = _probe(InfoRedis(100 * MB, 384 * MB, 5))
    assert res.status == "ok" and "26%" in res.detail and "evicted_keys 5" in res.detail
    assert res.meta["used_pct"] == 26.0


def test_probe_degraded_above_threshold_and_eviction_wording():
    res = _probe(InfoRedis(int(383.4 * MB), 384 * MB, 353214))
    assert res.status == "degraded" and "100%" in res.detail and "353214" in res.detail
    assert "evicted since" not in res.detail                                   # first probe: no growth known
    res = _probe(InfoRedis(int(383.4 * MB), 384 * MB, 353214))
    assert res.status == "degraded" and "evicted since" not in res.detail and "being evicted" not in res.detail
    res = _probe(InfoRedis(int(383.4 * MB), 384 * MB, 353300))
    assert "86 keys evicted since the last probe" in res.detail


def test_probe_threshold_boundary_and_env(monkeypatch):
    assert _probe(InfoRedis(84 * MB, 100 * MB)).status == "ok"
    assert _probe(InfoRedis(85 * MB, 100 * MB)).status == "degraded"
    monkeypatch.setenv("REDIS_MEMORY_WARN_PCT", "95")
    assert _probe(InfoRedis(90 * MB, 100 * MB)).status == "ok"


def test_probe_no_maxmemory_and_info_failure_do_not_degrade():
    assert _probe(InfoRedis(900 * MB, 0)).status == "ok"
    assert _probe(InfoRedis(1, 1, fail_info=True)).status == "ok"


def test_probe_shows_ai_cache_budget_without_escalating(monkeypatch):
    for k in ai_guard._cache_stats:
        ai_guard._cache_stats[k] = 0
    ai_guard._cache_stats["budget_refused"] = 3
    res = _probe(InfoRedis(10 * MB, 384 * MB, 0, cachebytes=str(int(32 * MB))))
    assert "ai cache today: 32.0/32 MB, refused 0 oversize / 3 budget" in res.detail
    assert res.status == "ok"                                                  # shown, not escalated


# -- maintenance script -------------------------------------------------------

def _script():
    p = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "trim_ai_cache.py"
    spec = importlib.util.spec_from_file_location("trim_ai_cache", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _seed(r):
    p = ai_guard._PREFIX
    r.setex(f"{p}:cache:long", 30 * 86400, _doc())
    r.setex(f"{p}:cache:big", 30 * 86400, _noise(40000, 4))
    r.setex(f"{p}:cache:short", 600, "x" * 10)
    r.kv[f"{p}:cache:nottl"] = "y" * 10
    r.setex(f"{p}:cachebytes:2026-12-02", 172800, "999999")                    # budget counter: not matched
    r.setex(f"{p}:g:cost:20261202", 172800, "123")                             # spend counter
    r.setex(f"{p}:u:7:rpm:202612020101", 120, "4")                             # rate limit
    r.setex("copilot:freebrake:ev:free", 1000, "z" * 50)
    r.cmds.clear()


UNTOUCHED = ["cachebytes:2026-12-02", "g:cost:20261202", "u:7:rpm:202612020101"]


def test_script_dry_run_issues_no_write_command():
    r = FakeRedis()
    _seed(r)
    snap = (dict(r.kv), dict(r.ttls))
    out = []
    st = _script().trim(r, prefix=ai_guard._PREFIX, apply=False, delete_over=1, sleep=lambda s: None, out=out.append)
    assert r.write_cmds() == [] and (r.kv, r.ttls) == snap
    assert st["scanned"] == 4 and st["would_delete"] == 4 and st["deleted"] == 0 and st["expired"] == 0
    assert any("DRY RUN" in line for line in out)


def test_script_apply_default_only_caps_ttl_and_never_deletes_or_reads_values():
    r = FakeRedis()
    _seed(r)
    p = ai_guard._PREFIX
    st = _script().trim(r, prefix=p, apply=True, sleep=lambda s: None, out=lambda s: None)
    assert r.ttls[f"{p}:cache:long"] == 86400 and r.ttls[f"{p}:cache:big"] == 86400
    assert r.ttls[f"{p}:cache:nottl"] == 86400 and r.ttls[f"{p}:cache:short"] == 600
    assert f"{p}:cache:big" in r.kv and st["deleted"] == 0 and st["expired"] == 3
    assert "unlink" not in r.cmds and "setex" not in r.cmds                    # no value rewrite
    # idempotent
    r.cmds.clear()
    st2 = _script().trim(r, prefix=p, apply=True, sleep=lambda s: None, out=lambda s: None)
    assert st2["expired"] == 0 and r.write_cmds() == []


def test_script_delete_over_leaves_other_keys_untouched():
    r = FakeRedis()
    _seed(r)
    p = ai_guard._PREFIX
    before = {k: (r.kv[k], r.ttls.get(k)) for k in [f"{p}:{u}" for u in UNTOUCHED] + ["copilot:freebrake:ev:free"]}
    st = _script().trim(r, prefix=p, apply=True, delete_over=1, sleep=lambda s: None, out=lambda s: None)
    assert not any(k.startswith(f"{p}:cache:") for k in r.kv)                  # all four are over 1 byte
    assert st["deleted"] == 4 and st["bytes_freed"] > 40000
    assert {k: (r.kv[k], r.ttls.get(k)) for k in before} == before


def test_script_delete_over_threshold_selects_by_strlen():
    r = FakeRedis()
    _seed(r)
    p = ai_guard._PREFIX
    _script().trim(r, prefix=p, apply=True, delete_over=16384, sleep=lambda s: None, out=lambda s: None)
    assert f"{p}:cache:big" not in r.kv and f"{p}:cache:long" in r.kv and r.ttls[f"{p}:cache:long"] == 86400


def test_script_retries_then_continues_and_gives_up_cleanly():
    r = FakeRedis()
    _seed(r)
    out, sleeps = [], []
    r.fail_n = 2                                                               # two blips, third attempt works
    st = _script().trim(r, prefix=ai_guard._PREFIX, apply=True, sleep=sleeps.append, out=out.append)
    assert st["errors"] == 0 and st["retries"] == 2 and st["expired"] == 3 and sleeps    # recovered blips are not errors
    r2 = FakeRedis()
    _seed(r2)
    r2.fail = True
    out2 = []
    st2 = _script().trim(r2, prefix=ai_guard._PREFIX, apply=True, sleep=lambda s: None, out=out2.append)
    assert st2["errors"] == 1 and st2["expired"] == 0                           # one unrecovered batch
    assert any("summary" in line for line in out2)                             # summary printed in finally


def test_script_progress_every_2000_keys():
    r = FakeRedis()
    p = ai_guard._PREFIX
    for i in range(4100):
        r.kv[f"{p}:cache:{i}"] = "v"
    out = []
    _script().trim(r, prefix=p, apply=False, sleep=lambda s: None, out=out.append)
    assert len([line for line in out if line.startswith("progress")]) == 2


def test_script_main_dry_run_and_apply(capsys):
    m = _script()
    r = FakeRedis()
    _seed(r)
    assert m.main(["--pause", "0"], client_factory=lambda: r) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "dry run only" in out and r.write_cmds() == []
    assert "cache:long" not in out and "redis://" not in out
    assert m.main(["--apply", "--pause", "0", "--delete-over", "16384"], client_factory=lambda: r) == 0
    assert f"{ai_guard._PREFIX}:cache:big" not in r.kv
    assert "APPLY" in capsys.readouterr().out


# == round 3 =====================================================================

# -- bounded in-process cache ---------------------------------------------------

def test_mem_cache_byte_cap_evicts_oldest_by_utf8_bytes(monkeypatch):
    monkeypatch.setenv("AI_MEM_CACHE_MAX_BYTES", "10000")
    ai_guard._mem_cache.clear()
    for i in range(5):
        ai_guard._mem_put(f"k{i}", "x" * 3000, 60)
    assert list(ai_guard._mem_cache) == ["k2", "k3", "k4"]
    assert ai_guard._mem_bytes == 9000
    ai_guard._mem_cache.clear()
    ai_guard._mem_put("u1", "\u00e9" * 2000, 60)                                # 4000 bytes
    ai_guard._mem_put("u2", "\u00e9" * 2000, 60)
    ai_guard._mem_put("u3", "\u00e9" * 2000, 60)                                # 12000 > cap: u1 goes
    assert list(ai_guard._mem_cache) == ["u2", "u3"]


def test_mem_cache_refuses_single_value_over_limit_and_drops_stale_entry(monkeypatch):
    monkeypatch.setenv("AI_MEM_CACHE_MAX_VALUE_BYTES", "5000")
    ai_guard._mem_cache.clear()
    ai_guard._mem_put("k", "small", 60)
    ai_guard._mem_put("k", "y" * 6000, 60)
    assert "k" not in ai_guard._mem_cache and ai_guard._mem_bytes == 0
    ai_guard._mem_put("big", "y" * 6000, 60)
    assert "big" not in ai_guard._mem_cache


def test_mem_cache_count_cap_still_holds_and_replace_does_not_leak_bytes(monkeypatch):
    monkeypatch.setattr(ai_guard, "_MEM_MAX", 3)
    ai_guard._mem_cache.clear()
    for i in range(5):
        ai_guard._mem_put(f"k{i}", "v" * 10, 60)
    assert list(ai_guard._mem_cache) == ["k2", "k3", "k4"] and ai_guard._mem_bytes == 30
    ai_guard._mem_put("k4", "v" * 25, 60)
    assert ai_guard._mem_bytes == 10 + 10 + 25


# -- do not pay to encode what will be refused -----------------------------------

def _boom(*a, **k):
    raise AssertionError("encoder must not run")


def test_hopeless_value_is_refused_without_encoding_and_unlinks(redis_fake, monkeypatch):
    monkeypatch.setenv("AI_CACHE_REDIS_MAX_VALUE_BYTES", "4096")              # raw refusal bound = 4 x 4096
    redis_fake.setex(_rkey("h"), 60, "old")
    monkeypatch.setattr(ai_guard, "cache_encode", _boom)
    ai_guard.cache_set("h", "a" * 20000, 60)
    assert _rkey("h") not in redis_fake.kv
    assert ai_guard.cache_stats()["oversize_refused"] == 1


def test_rewarm_of_hopeless_value_skips_encoding_and_redis_commands(redis_fake, pg, monkeypatch):
    monkeypatch.setenv("AI_CACHE_REDIS_MAX_VALUE_BYTES", "4096")
    ai_guard.cache_set("h", "a" * 20000, 3600, persistent=True)
    redis_fake.cmds.clear()
    ai_guard._mem_cache.clear()
    monkeypatch.setattr(ai_guard, "cache_encode", _boom)
    assert ai_guard.cache_get("h", persistent=True) == "a" * 20000
    assert redis_fake.write_cmds() == []


def test_rewarm_refusal_after_encoding_is_remembered_in_process(redis_fake, pg, monkeypatch):
    monkeypatch.setenv("AI_CACHE_REDIS_MAX_VALUE_BYTES", "4096")
    big = _noise(6000, 21)                                                     # not hopeless raw, too big once encoded
    ai_guard.cache_set("r", big, 3600, persistent=True)
    redis_fake.cmds.clear()
    ai_guard._mem_cache.clear()
    assert ai_guard.cache_get("r", persistent=True) == big
    assert "r" in ai_guard._rewarm_skip and redis_fake.write_cmds() == []      # refused, remembered; no UNLINK on a read
    ai_guard._mem_cache.clear()
    monkeypatch.setattr(ai_guard, "cache_encode", _boom)                       # second read must not even encode
    assert ai_guard.cache_get("r", persistent=True) == big
    assert redis_fake.write_cmds() == []


def test_rewarm_skipped_when_under_60s_left(redis_fake, pg):
    _insert_row(pg, "soon", _doc(), datetime.now(timezone.utc) + timedelta(seconds=30))
    assert ai_guard.cache_get("soon", persistent=True) == _doc()
    assert _rkey("soon") not in redis_fake.kv and ai_guard.cache_stats()["db_rewarm"] == 0
    _insert_row(pg, "later", _doc(), datetime.now(timezone.utc) + timedelta(seconds=300))
    ai_guard.cache_get("later", persistent=True)
    assert _rkey("later") in redis_fake.kv


def test_eval_failure_warns_once_without_key_or_value(redis_fake, caplog):
    import logging
    redis_fake.fail_eval = True
    val = _noise(3000, 31)
    with caplog.at_level(logging.WARNING, logger=ai_guard.logger.name):
        for _ in range(3):
            ai_guard.cache_set("secretkeyname", val, 60)                       # must not raise
    msgs = [r.getMessage() for r in caplog.records if "EVAL" in r.getMessage()]
    assert len(msgs) == 1 and "secretkeyname" not in msgs[0] and val[:30] not in msgs[0]
    assert ai_guard.cache_stats()["redis_errors"] == 3


# -- expired row sweep ----------------------------------------------------------

def _row_keys(pg):
    from app.models.ai_usage import AIResultCache
    with pg() as db:
        return sorted(r.key for r in db.query(AIResultCache).all())


def test_sweep_deletes_expired_keeps_live_and_null(redis_fake, pg):
    now = datetime.now(timezone.utc)
    _insert_row(pg, "dead1", "v", now - timedelta(days=2))
    _insert_row(pg, "dead2", "v", (now - timedelta(hours=1)).replace(tzinfo=None))
    _insert_row(pg, "live", "v", now + timedelta(days=2))
    _insert_row(pg, "forever", "v", None)
    ai_guard._last_sweep = 0.0
    ai_guard.cache_set("new", "v", 60, persistent=True)
    assert _row_keys(pg) == ["forever", "live", "new"]


def test_sweep_runs_at_most_once_per_interval_and_is_bounded(redis_fake, pg, monkeypatch):
    now = datetime.now(timezone.utc)
    ai_guard._last_sweep = 0.0
    ai_guard.cache_set("a", "v", 60, persistent=True)
    _insert_row(pg, "dead", "v", now - timedelta(days=1))
    ai_guard.cache_set("b", "v", 60, persistent=True)                          # same hour: no sweep
    assert "dead" in _row_keys(pg)
    ai_guard._last_sweep = time.time() - 3601
    monkeypatch.setattr(ai_guard, "_SWEEP_BATCH", 2)
    for i in range(5):
        _insert_row(pg, f"d{i}", "v", now - timedelta(days=1))
    ai_guard.cache_set("c", "v", 60, persistent=True)
    left = [k for k in _row_keys(pg) if k == "dead" or k.startswith("d")]
    assert len(left) == 6 - 2                                                  # one bounded statement: at most 2 rows


def test_sweep_errors_are_swallowed_and_counted(redis_fake, pg, monkeypatch):
    from sqlalchemy.orm import Session
    ai_guard._last_sweep = 0.0
    real = Session.execute
    monkeypatch.setattr(Session, "execute", lambda self, stmt, *a, **k: (_ for _ in ()).throw(RuntimeError("db")) if "DELETE" in str(stmt) else real(self, stmt, *a, **k))
    ai_guard.cache_set("a", "v", 60, persistent=True)                          # must not raise
    assert ai_guard.cache_stats()["sweep_errors"] == 1


# -- status probe: PING decides, extras are time-boxed and cached ------------------------

class SlowInfo(InfoRedis):
    def __init__(self, delay):
        super().__init__(10 * MB, 384 * MB, 0)
        self.delay, self.info_calls = delay, 0

    async def info(self, section):
        self.info_calls += 1
        await asyncio.sleep(self.delay)
        return await super().info(section)


def test_slow_info_does_not_change_the_ping_verdict(monkeypatch):
    monkeypatch.setenv("REDIS_EXTRAS_TIMEOUT_S", "0.05")
    res = _probe(SlowInfo(5))
    assert res.status == "ok" and "PING in" in res.detail and "memory stats unavailable" in res.detail


def test_extras_collected_at_most_every_30s():
    r = SlowInfo(0)
    first = _probe(r)
    n = r.info_calls
    again = _probe(r, fresh=False)
    assert r.info_calls == n and again.detail.split(" · ", 1)[1] == first.detail.split(" · ", 1)[1]
    from app.services import system_probes as sp
    sp._REDIS_LAST["at"] -= 31
    _probe(r, fresh=False)
    assert r.info_calls > n


def test_failed_extras_are_not_retried_every_probe(monkeypatch):
    monkeypatch.setenv("REDIS_EXTRAS_TIMEOUT_S", "0.05")
    r = SlowInfo(5)
    _probe(r)
    n = r.info_calls
    res = _probe(r, fresh=False)
    assert r.info_calls == n and "memory stats unavailable" in res.detail


# -- trim script guards -------------------------------------------------------------

def test_script_delete_over_below_1024_is_rejected():
    m = _script()
    with pytest.raises(SystemExit) as e:
        m.main(["--apply", "--delete-over", "1023"], client_factory=lambda: FakeRedis())
    assert e.value.code == 2
    r = FakeRedis()
    assert m.main(["--delete-over", "1024", "--pause", "0"], client_factory=lambda: r) == 0


def test_script_delete_over_boundary_is_strictly_greater():
    r = FakeRedis()
    p = ai_guard._PREFIX
    r.setex(f"{p}:cache:eq", 100, "a" * 1024)
    r.setex(f"{p}:cache:gt", 100, "a" * 1025)
    st = _script().trim(r, prefix=p, apply=True, delete_over=1024, sleep=lambda s: None, out=lambda s: None)
    assert f"{p}:cache:eq" in r.kv and f"{p}:cache:gt" not in r.kv and st["deleted"] == 1 and st["bytes_freed"] == 1025


def test_script_skips_vanished_keys():
    r = FakeRedis()
    p = ai_guard._PREFIX
    r.kv[f"{p}:cache:gone"] = "x"
    orig = r.ttl
    r.ttl = lambda k: -2 if k.endswith("gone") else orig(k)                    # expired between SCAN and TTL
    st = _script().trim(r, prefix=p, apply=True, delete_over=2000, sleep=lambda s: None, out=lambda s: None)
    assert st["expired"] == 0 and st["deleted"] == 0 and r.write_cmds() == [] and st["bytes_before"] == 0


@pytest.mark.parametrize("bad", ["a*b", "a b", "a[1]", "", "a\nb", "a?"])
def test_script_rejects_unsafe_prefix_before_scanning(bad):
    r = FakeRedis()
    scanned = []
    r.scan_iter = lambda **kw: scanned.append(1) or iter([])
    with pytest.raises(ValueError):
        _script().trim(r, prefix=bad, apply=False, sleep=lambda s: None, out=lambda s: None)
    assert scanned == []


def test_script_main_exits_nonzero_on_bad_prefix(monkeypatch, capsys):
    monkeypatch.setattr(ai_guard, "_PREFIX", "bad*prefix")
    r = FakeRedis()
    assert _script().main(["--pause", "0"], client_factory=lambda: r) == 1
    assert "prefix" in capsys.readouterr().out.lower()


def test_script_dedupes_keys_within_a_batch():
    r = FakeRedis()
    p = ai_guard._PREFIX
    r.setex(f"{p}:cache:dup", 100, "a" * 2000)
    r.scan_iter = lambda **kw: iter([f"{p}:cache:dup"] * 3)
    st = _script().trim(r, prefix=p, apply=True, delete_over=1024, sleep=lambda s: None, out=lambda s: None)
    assert st["scanned"] == 1 and st["deleted"] == 1 and st["bytes_freed"] == 2000


def test_script_one_bad_key_falls_back_to_per_key_and_continues(capsys):
    from redis.exceptions import ResponseError
    r = FakeRedis()
    p = ai_guard._PREFIX
    for k in ("a", "bad", "c"):
        r.setex(f"{p}:cache:{k}", 30 * 86400, "v")
    orig = r.strlen

    def strlen(k):
        if k.endswith("bad"):
            raise ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value")
        return orig(k)
    r.strlen = strlen
    out = []
    st = _script().trim(r, prefix=p, apply=True, sleep=lambda s: None, out=out.append)
    assert st["errors"] == 1 and st["expired"] == 2 and st["scanned"] == 3
    assert r.ttls[f"{p}:cache:a"] == 86400 and r.ttls[f"{p}:cache:c"] == 86400 and r.ttls[f"{p}:cache:bad"] == 30 * 86400
    assert not any("bad" in line for line in out)                              # key names are not printed
    assert _script().main(["--pause", "0"], client_factory=lambda: r) == 1     # unrecovered error: non-zero


def test_script_exit_code_zero_when_every_error_was_recovered():
    r = FakeRedis()
    _seed(r)
    r.fail_n = 1
    assert _script().main(["--apply", "--pause", "0"], client_factory=lambda: r) == 0
