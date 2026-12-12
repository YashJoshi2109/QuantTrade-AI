"""Leader election + per-job locks: background jobs never run twice, even when
two processes (API + scheduler container, or several gunicorn workers) both
have the scheduler enabled."""
import threading
import time

from app.services import scheduler_guard as sg


class FakeRedis:
    """Minimal sync Redis: SET NX PX, GET, PEXPIRE, DELETE, with expiry."""

    def __init__(self):
        self.d, self.lock = {}, threading.Lock()

    def _alive(self, k):
        v = self.d.get(k)
        if v and v[1] is not None and v[1] < time.monotonic():
            del self.d[k]
            return None
        return v

    def set(self, k, v, nx=False, px=None):
        with self.lock:
            if nx and self._alive(k):
                return None
            self.d[k] = (v, time.monotonic() + px / 1000 if px else None)
            return True

    def get(self, k):
        with self.lock:
            v = self._alive(k)
            return v[0] if v else None

    def pexpire(self, k, px):
        with self.lock:
            v = self._alive(k)
            if not v:
                return False
            self.d[k] = (v[0], time.monotonic() + px / 1000)
            return True

    def delete(self, k):
        with self.lock:
            return 1 if self.d.pop(k, None) else 0


def test_only_one_leader_and_takeover_after_expiry():
    r = FakeRedis()
    a = sg.Leader(r, ttl_ms=200, owner="a")
    b = sg.Leader(r, ttl_ms=200, owner="b")
    assert a.try_acquire() is True
    assert b.try_acquire() is False
    assert a.renew() is True
    time.sleep(0.25)                       # a died without renewing
    assert b.try_acquire() is True
    assert a.renew() is False and a.is_leader is False


def test_non_leader_skips_jobs_and_leader_runs_them():
    r = FakeRedis()
    leader, follower = sg.Leader(r, owner="l"), sg.Leader(r, owner="f")
    leader.try_acquire(); follower.try_acquire()
    ran = []
    sg.guard("job", lambda: ran.append("l"), redis=r, leader=leader)()
    sg.guard("job", lambda: ran.append("f"), redis=r, leader=follower)()
    assert ran == ["l"]


def test_job_lock_prevents_overlapping_runs():
    r = FakeRedis()
    leader = sg.Leader(r, owner="l"); leader.try_acquire()
    started, ran = threading.Event(), []

    def slow():
        ran.append(1); started.set(); time.sleep(0.2)

    t = threading.Thread(target=sg.guard("slow", slow, redis=r, leader=leader))
    t.start(); started.wait(1)
    sg.guard("slow", slow, redis=r, leader=leader)()   # overlapping tick is skipped
    t.join()
    assert ran == [1]
    sg.guard("slow", slow, redis=r, leader=leader)()   # lock released afterwards
    assert ran == [1, 1]


def test_redis_down_falls_back_to_running():
    ran = []
    sg.guard("x", lambda: ran.append(1), redis=None, leader=None)()
    assert ran == [1]


def test_guard_scheduler_wraps_every_add_job():
    calls = []

    class Sched:
        def add_job(self, func, *a, **kw):
            calls.append((func, kw.get("id")))

    s = Sched()
    sg.guard_scheduler(s, redis=None, leader=None)
    s.add_job(lambda: None, "cron", id="exchange_nightly_sync")
    s.add_job(print, "interval")
    assert [i for _f, i in calls] == ["exchange_nightly_sync", None]
    assert all(getattr(f, "__qt_guarded__", False) for f, _ in calls)


def test_process_leader_gate():
    r = FakeRedis()
    sg.set_current(None)
    assert sg.leads() is True                 # no Redis: this process acts alone
    a, b = sg.Leader(r, owner="a"), sg.Leader(r, owner="b")
    a.try_acquire(); b.try_acquire()
    sg.set_current(b)
    assert sg.leads() is False and sg.wait_decided(0) is True
    sg.set_current(a)
    assert sg.leads() is True
    sg.set_current(None)


def test_release_on_shutdown_hands_over_immediately():
    r = FakeRedis()
    old, new = sg.Leader(r, owner="old"), sg.Leader(r, owner="new")
    old.try_acquire()
    sg.set_current(old)
    assert new.try_acquire() is False
    sg.release_current()
    assert new.try_acquire() is True
    sg.set_current(None)
