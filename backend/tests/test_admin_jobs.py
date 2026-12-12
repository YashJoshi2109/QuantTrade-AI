"""Admin 'run now' for scheduled jobs: allowlist only, NYSE trading days only,
never concurrently with the scheduled run (same per-job lock), state recorded."""
import time
from datetime import date

import pytest

from app.services import admin_jobs as aj


class FakeRedis:
    def __init__(self):
        self.d = {}

    def set(self, k, v, nx=False, px=None, ex=None):
        if nx and k in self.d:
            return None
        self.d[k] = v
        return True

    def get(self, k):
        return self.d.get(k)

    def delete(self, k):
        return 1 if self.d.pop(k, None) is not None else 0


@pytest.fixture
def env(monkeypatch):
    r = FakeRedis()
    calls = []
    monkeypatch.setattr(aj, "_redis", lambda: r)
    monkeypatch.setitem(aj.RUNNERS, "eod_verification", lambda session: calls.append(("verify", session)) or {"status": "ok"})
    monkeypatch.setitem(aj.RUNNERS, "eod_bar_ingest", lambda session: calls.append(("ingest", session)) or {"stored": 3})
    monkeypatch.setitem(aj.RUNNERS, "stock_briefs_submit", lambda session: calls.append(("briefs", session)) or {"status": "submitted"})
    return r, calls


def _wait(job, r):
    for _ in range(100):
        st = aj.job_state(job)
        if st and st["state"] != "running":
            return st
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_unknown_job_rejected(env):
    with pytest.raises(aj.JobError, match="not allowed"):
        aj.start("drop_tables", None)


def test_session_must_be_a_recent_trading_day(env):
    with pytest.raises(aj.JobError, match="not an NYSE trading day"):
        aj.start("eod_verification", date(2026, 11, 26), today=date(2026, 11, 29))   # Thanksgiving
    with pytest.raises(aj.JobError, match="future"):
        aj.start("eod_verification", date(2026, 12, 1), today=date(2026, 11, 29))
    with pytest.raises(aj.JobError, match="older than"):
        aj.start("eod_verification", date(2026, 10, 1), today=date(2026, 11, 29))


def test_runs_with_session_and_records_state(env):
    r, calls = env
    aj.start("eod_verification", date(2026, 11, 27), today=date(2026, 11, 29))       # early-close Friday
    st = _wait("eod_verification", r)
    assert st["state"] == "done" and st["result"] == {"status": "ok"} and st["session_date"] == "2026-11-27"
    assert calls == [("verify", date(2026, 11, 27))]
    assert r.get("qt:job:eod_verification") is None                                     # lock released


def test_never_overlaps_the_scheduled_run(env):
    r, calls = env
    r.set("qt:job:eod_bar_ingest", "scheduled-run-token")                              # scheduler holds the job
    with pytest.raises(aj.JobError, match="already running"):
        aj.start("eod_bar_ingest", date(2026, 11, 27), today=date(2026, 11, 29))
    assert calls == []


def test_failure_is_recorded_not_raised(env, monkeypatch):
    r, _ = env

    def boom(session):
        raise RuntimeError("provider down")

    monkeypatch.setitem(aj.RUNNERS, "stock_briefs_submit", boom)
    aj.start("stock_briefs_submit", None, today=date(2026, 11, 29))
    st = _wait("stock_briefs_submit", r)
    assert st["state"] == "failed" and "provider down" in st["error"]
    assert r.get("qt:job:stock_briefs_submit") is None
