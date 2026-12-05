"""The persisted work plan and the runner, with scripted stages. No vendor, SQLite research DB.

Rules proven here:

* stop at any moment and resume without redoing completed units
* a unit left in flight by a crash is re-opened after its lease and counted as
  a failed attempt; a unit that keeps crashing is parked (bounded)
* a failure is retried with backoff at most ``max_attempts`` times, then parked
  with its evidence; an empty answer at most ``max_empty_attempts`` times
* re-running a completed plan executes nothing (no vendor call, no write)
* a stage without its prerequisites refuses to start and the run reports it
* the pause switch (database row or file) and a stop signal are honoured between batches
* the status report (text and JSON) shows states, estimates and parked units with reasons
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine

from data.backfill.config import BackfillConfig
from data.backfill.job import BackfillJob
from data.backfill.models import (BLOCKED, DONE, IN_FLIGHT, PARKED, PENDING, RETRY, BackfillAttempt, BackfillUnit)
from data.backfill.plan import CRASHED, PlanStore, Result, UnitSpec
from data.backfill.stages import STAGE_ORDER, Stage
from data.backfill.status import build_status, format_status
from data.research_db.schema import create_research_schema
from data.research_db.session import ResearchSessionFactory

T0 = datetime(2026, 12, 4, 12, 0)


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


@pytest.fixture
def factory(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path}/research.db")
    create_research_schema(eng, production="", out=lambda _l: None)
    f = ResearchSessionFactory(eng)
    yield f
    eng.dispose()


class Scripted(Stage):
    """A stage whose outcomes are scripted per unit key: a list of Results used in order."""

    def __init__(self, name, keys, script=None, *, needs=None, batch_size=1):
        self.name = name
        self.keys = keys
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.executed = []
        self.needs = needs
        self.batch_size = batch_size

    def prerequisite(self, session, plan):
        if self.needs and plan.outstanding(self.needs):
            return f"stage {self.name} cannot start: stage {self.needs} still has work"
        return None

    def plan(self, session, plan):
        return [UnitSpec(self.name, k, "fake") for k in self.keys]

    def execute(self, session, units):
        for u in units:
            self.executed.append(u.unit_key)
            steps = self.script.get(u.unit_key)
            res = steps.pop(0) if steps else Result(DONE, "stored", "ok", {"k": u.unit_key}, 1, 2)
            if isinstance(res, Exception):
                raise res
            yield u, res

    def estimate_calls(self, n):
        return float(n)


def job(factory, stages, clock, **cfg):
    sleeps = []
    j = BackfillJob(factory, BackfillConfig(write_pause_ms=cfg.pop("write_pause_ms", 0), **cfg),
                    {s.name: s for s in stages}, now=clock, sleep=sleeps.append, owner="test-worker")
    j.sleeps = sleeps
    return j


def units(factory, stage=None):
    s = factory()
    q = s.query(BackfillUnit).order_by(BackfillUnit.id)
    if stage:
        q = q.filter(BackfillUnit.stage == stage)
    out = {u.unit_key: u for u in q.all()}
    s.close()
    return out


def test_stop_and_resume_without_redoing_completed_units(factory):
    clock = Clock()
    a = Scripted("sec_13f_lists", ["u1", "u2", "u3", "u4"])
    r1 = job(factory, [a], clock).run(max_units=2)
    assert r1.stopped == "max_units" and a.executed == ["u1", "u2"]
    a2 = Scripted("sec_13f_lists", ["u1", "u2", "u3", "u4"])
    r2 = job(factory, [a2], clock).run()
    assert r2.stopped == "complete" and a2.executed == ["u3", "u4"]
    assert {k: u.state for k, u in units(factory).items()} == {k: DONE for k in ("u1", "u2", "u3", "u4")}
    assert r2.planned == {"sec_13f_lists": 0}                    # adding units is idempotent


def test_a_completed_plan_runs_to_the_end_without_executing_anything(factory):
    clock = Clock()
    job(factory, [Scripted("sec_13f_lists", ["u1", "u2"])], clock).run()
    s = factory()
    n_attempts = s.query(BackfillAttempt).count()
    s.close()
    again = Scripted("sec_13f_lists", ["u1", "u2"])
    report = job(factory, [again], clock).run()
    assert again.executed == [] and report.calls == 0 and report.rows_written == 0 and report.units_attempted == 0
    s = factory()
    assert s.query(BackfillAttempt).count() == n_attempts            # not even an attempt row
    s.close()


def test_a_crashed_in_flight_unit_is_reopened_after_its_lease_and_counted_as_an_attempt(factory):
    clock = Clock()
    s = factory()
    plan = PlanStore(s, "default")
    plan.add_units([UnitSpec("sec_13f_lists", "u1", "fake")])
    s.commit()
    claimed = plan.claim("sec_13f_lists", 1, clock(), owner="dead-worker", lease_s=900)
    assert [u.state for u in claimed] == [IN_FLIGHT]
    s.close()                                                       # the process dies here

    stage = Scripted("sec_13f_lists", ["u1"])
    clock.advance(seconds=60)
    report = job(factory, [stage], clock, lease_seconds=900).run()
    assert stage.executed == [] and report.reclaimed == 0           # lease still valid: left alone
    assert units(factory)["u1"].state == IN_FLIGHT

    clock.advance(seconds=900)
    report = job(factory, [stage], clock, lease_seconds=900).run()
    assert report.reclaimed == 1 and stage.executed == ["u1"]
    u = units(factory)["u1"]
    assert u.state == DONE and u.attempts == 1                     # the crash counted
    s = factory()
    outcomes = [a.outcome for a in s.query(BackfillAttempt).order_by(BackfillAttempt.id)]
    s.close()
    assert outcomes == [CRASHED, "stored"]


def test_a_unit_that_keeps_crashing_the_worker_is_parked_not_retried_for_ever(factory):
    clock = Clock()
    for _ in range(3):
        s = factory()
        plan = PlanStore(s, "default")
        plan.add_units([UnitSpec("sec_13f_lists", "poison", "fake")])
        s.commit()
        assert plan.claim("sec_13f_lists", 1, clock(), owner="w", lease_s=10)
        s.close()
        clock.advance(seconds=11)
        s = factory()
        PlanStore(s, "default").reclaim_expired(clock(), max_attempts=3)
        s.close()
    u = units(factory)["poison"]
    assert u.state == PARKED and u.attempts == 3 and u.last_outcome == CRASHED
    assert "parked after 3 failed attempts" in u.last_detail


def test_reclaim_in_flight_takes_every_in_flight_unit_when_asked(factory):
    clock = Clock()
    s = factory()
    plan = PlanStore(s, "default")
    plan.add_units([UnitSpec("sec_13f_lists", "u1", "fake")])
    s.commit()
    plan.claim("sec_13f_lists", 1, clock(), owner="w", lease_s=3600)
    s.close()
    stage = Scripted("sec_13f_lists", ["u1"])
    report = job(factory, [stage], clock).run(reclaim_in_flight=True)
    assert report.reclaimed == 1 and stage.executed == ["u1"]


def test_failures_back_off_and_are_parked_after_the_bound_with_evidence(factory):
    clock = Clock()
    fail = Result(RETRY, "error", "HTTP 500", {"http_status": 500}, 1)
    stage = Scripted("sec_13f_lists", ["u1"], {"u1": [fail, fail, fail]})
    j = job(factory, [stage], clock, max_attempts=3, retry_base_minutes=5)
    j.run()
    u = units(factory)["u1"]
    assert (u.state, u.attempts, u.next_attempt_not_before) == (RETRY, 1, T0 + timedelta(minutes=5))
    j.run()
    assert stage.executed == ["u1"]                               # not due yet: not attempted
    clock.advance(minutes=5)
    j.run()
    u = units(factory)["u1"]
    assert (u.state, u.attempts, u.next_attempt_not_before) == (RETRY, 2, clock() + timedelta(minutes=10))
    clock.advance(minutes=10)
    j.run()
    u = units(factory)["u1"]
    assert u.state == PARKED and u.attempts == 3 and json.loads(u.evidence) == {"http_status": 500}
    assert u.last_detail.startswith("parked after 3 failed attempts")
    clock.advance(days=30)
    j.run()
    assert stage.executed == ["u1", "u1", "u1"]                   # parked: never attempted again


def test_the_server_retry_after_wins_over_a_shorter_backoff(factory):
    clock = Clock()
    stage = Scripted("sec_13f_lists", ["u1"], {"u1": [Result(RETRY, "rate_limited", "429", calls=1,
                                                             retry_after_s=3600)]})
    job(factory, [stage], clock).run()
    assert units(factory)["u1"].next_attempt_not_before == T0 + timedelta(hours=1)


def test_empty_answers_are_unresolved_retried_after_a_wait_and_parked_after_their_own_bound(factory):
    clock = Clock()
    empty = Result(RETRY, "empty_200", "HTTP 200 with no bars", {"http_status": 200}, 1, unresolved=True)
    stage = Scripted("sec_13f_lists", ["u1"], {"u1": [empty, empty]})
    j = job(factory, [stage], clock, max_empty_attempts=2, empty_retry_hours=24)
    j.run()
    u = units(factory)["u1"]
    assert (u.state, u.unresolved_attempts, u.attempts) == (RETRY, 1, 0)
    assert u.next_attempt_not_before == T0 + timedelta(hours=24)
    clock.advance(hours=24)
    j.run()
    u = units(factory)["u1"]
    assert u.state == PARKED and u.last_outcome == "empty_200"
    assert "unresolved, not evidence that there is no data" in u.last_detail


def test_a_blocked_unit_is_rechecked_later_and_does_not_hold_up_the_run(factory):
    clock = Clock()
    blocked = Result(BLOCKED, "blocked_pending_rename", "rename not verified")
    stage = Scripted("sec_13f_lists", ["u1", "u2"], {"u1": [blocked]})
    report = job(factory, [stage], clock, blocked_recheck_hours=24).run()
    us = units(factory)
    assert us["u1"].state == BLOCKED and us["u1"].attempts == 0 and us["u2"].state == DONE
    assert us["u1"].next_attempt_not_before == T0 + timedelta(hours=24)
    assert report.outcomes["sec_13f_lists"] == {"blocked_pending_rename": 1, "stored": 1}


def test_an_exception_in_a_stage_is_an_error_attempt_for_its_batch_and_the_run_goes_on(factory):
    clock = Clock()
    stage = Scripted("sec_13f_lists", ["u1", "u2"], {"u1": [RuntimeError("parser broke")]})
    report = job(factory, [stage], clock).run()
    us = units(factory)
    assert us["u1"].state == RETRY and us["u1"].last_outcome == "error" and "parser broke" in us["u1"].last_detail
    assert us["u2"].state == DONE and report.stopped == "complete"


def test_a_stage_without_its_prerequisite_refuses_and_fetches_nothing(factory):
    clock = Clock()
    first = Scripted(STAGE_ORDER[0], ["a1"], {"a1": [Result(RETRY, "error", "x")]})
    second = Scripted(STAGE_ORDER[1], ["b1"], needs=STAGE_ORDER[0])
    report = job(factory, [first, second], clock).run()
    assert STAGE_ORDER[1] in report.refused and second.executed == []
    assert units(factory, STAGE_ORDER[1]) == {}                    # not even planned


def test_the_pause_row_stops_the_job_between_batches_and_resume_clears_it(factory):
    clock = Clock()
    s = factory()
    PlanStore(s, "default").pause("instance busy")
    s.close()
    stage = Scripted("sec_13f_lists", ["u1"])
    report = job(factory, [stage], clock).run()
    assert report.stopped == "paused" and "instance busy" in report.stop_detail and stage.executed == []

    class PauseAfterFirst(Scripted):
        def execute(self, session, units_):
            for item in super().execute(session, units_):
                yield item
                PlanStore(session, "default").pause("owner asked")

    s = factory()
    PlanStore(s, "default").resume()
    s.close()
    stage = PauseAfterFirst("sec_13f_lists", ["u1", "u2", "u3"])
    report = job(factory, [stage], clock).run()
    assert report.stopped == "paused" and stage.executed == ["u1"]


def test_the_pause_file_and_a_stop_signal_are_honoured(factory, tmp_path):
    clock = Clock()
    flag = tmp_path / "PAUSE"
    flag.write_text("")
    stage = Scripted("sec_13f_lists", ["u1"])
    report = job(factory, [stage], clock, pause_file=str(flag)).run()
    assert report.stopped == "paused" and stage.executed == []
    flag.unlink()

    class StopAfterFirst(Scripted):
        def execute(self, session, units_):
            for item in super().execute(session, units_):
                yield item
                j.request_stop()

    stage = StopAfterFirst("sec_13f_lists", ["u1", "u2"])
    j = job(factory, [stage], clock)
    report = j.run()
    assert report.stopped == "stop_requested" and stage.executed == ["u1"]


def test_write_pacing_sleeps_after_each_commit_that_wrote_rows(factory):
    clock = Clock()
    stage = Scripted("sec_13f_lists", ["u1", "u2"], {"u2": [Result(DONE, "already_stored", "")]})
    j = job(factory, [stage], clock, write_pause_ms=250)
    j.run()
    assert j.sleeps == [0.25]                                    # u1 wrote 2 rows, u2 wrote none


def test_retry_parked_is_a_persons_decision_and_gives_fresh_attempts(factory):
    clock = Clock()
    fail = Result(RETRY, "error", "x")
    stage = Scripted("sec_13f_lists", ["u1"], {"u1": [fail]})
    job(factory, [stage], clock, max_attempts=1).run()
    assert units(factory)["u1"].state == PARKED
    s = factory()
    assert PlanStore(s, "default").retry_parked() == 1
    s.close()
    u = units(factory)["u1"]
    assert (u.state, u.attempts) == (PENDING, 0)


def test_claim_is_compare_and_set_so_two_workers_never_hold_one_unit(factory):
    clock = Clock()
    s1, s2 = factory(), factory()
    PlanStore(s1, "default").add_units([UnitSpec("sec_13f_lists", "u1", "fake")])
    s1.commit()
    stale = s2.query(BackfillUnit).one()                         # worker 2 read it as pending
    got1 = PlanStore(s1, "default").claim("sec_13f_lists", 1, clock(), owner="w1", lease_s=60)
    from sqlalchemy import update
    res = s2.execute(update(BackfillUnit).where(BackfillUnit.id == stale.id, BackfillUnit.state == PENDING)
                     .values(state=IN_FLIGHT, lease_owner="w2"))
    assert len(got1) == 1 and res.rowcount == 0
    s1.close()
    s2.close()


def test_status_reports_states_estimates_throughput_and_every_parked_unit(factory):
    clock = Clock()
    fail = Result(RETRY, "error", "HTTP 500 from vendor", {"http_status": 500}, 1)
    stage = Scripted("raw_bars", ["u1", "u2", "u3"], {"u1": [fail]})
    job(factory, [stage], clock, max_attempts=1).run()
    s = factory()
    st = build_status(PlanStore(s, "default"), BackfillConfig(), {"raw_bars": stage}, now=clock())
    s.close()
    raw = next(x for x in st["stages"] if x["stage"] == "raw_bars")
    assert raw["states"][DONE] == 2 and raw["states"][PARKED] == 1 and raw["outstanding"] == 0
    assert raw["configured_calls_per_minute"] == 180.0
    assert st["parked_total"] == 1 and st["parked"][0]["unit_key"] == "u1"
    assert "HTTP 500" in st["parked"][0]["reason"] and st["throughput"]["attempts"] == 3
    json.dumps(st, default=str)
    text = format_status(st)
    assert "parked units: 1" in text and "u1 error" in text and "estimated remaining" in text


def test_status_estimates_remaining_calls_and_time_from_the_configured_rate(factory):
    clock = Clock()
    stage = Scripted("raw_bars", [f"u{i}" for i in range(360)])
    s = factory()
    PlanStore(s, "default").add_units(stage.plan(s, None))
    s.commit()
    st = build_status(PlanStore(s, "default"), BackfillConfig(), {"raw_bars": stage}, now=clock())
    s.close()
    raw = next(x for x in st["stages"] if x["stage"] == "raw_bars")
    assert raw["estimated_remaining_calls"] == 360 and raw["estimated_remaining_minutes"] == 2.0


def test_reopen_makes_a_finished_stage_pending_again_and_logs_why(factory):
    clock = Clock()
    job(factory, [Scripted("sec_13f_lists", ["u1", "u2"])], clock).run()
    s = factory()
    assert PlanStore(s, "default").reopen("sec_13f_lists") == 2
    s.close()
    assert {u.state for u in units(factory).values()} == {PENDING}
    again = Scripted("sec_13f_lists", ["u1", "u2"])
    job(factory, [again], clock).run()
    assert again.executed == ["u1", "u2"]


# ---------------------------------------------------------------------------
# Operations: one command, a manual-only workflow, nothing scheduled
# ---------------------------------------------------------------------------

def test_the_workflow_is_manual_only_and_names_no_production_secret():
    import yaml
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    wf = (root / ".github" / "workflows" / "research-backfill.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(wf)
    triggers = doc.get("on", doc.get(True))
    assert list(triggers) == ["workflow_dispatch"]
    run_env = doc["jobs"]["backfill"]["steps"][-1]["env"]
    assert "DATABASE_URL" not in run_env and "secrets.DATABASE_URL" not in wf
    assert "upload-artifact" not in wf


def test_nothing_in_the_web_process_schedules_the_backfill():
    from pathlib import Path

    backend = Path(__file__).resolve().parents[2]
    hits = [str(p.relative_to(backend)) for p in (backend / "app").rglob("*.py")
            if "backfill" in p.read_text(encoding="utf-8") and "data.backfill" in p.read_text(encoding="utf-8")]
    assert hits == []


def test_the_runner_script_refuses_on_production_and_without_a_research_url():
    import os
    import subprocess
    from pathlib import Path

    backend = Path(__file__).resolve().parents[2]
    env = {k: v for k, v in os.environ.items() if not k.startswith("RESEARCH_")}
    out = subprocess.run(["bash", "scripts/research_backfill.sh"], cwd=backend, capture_output=True, text=True,
                         env={**env, "APP_ENV": "production", "RESEARCH_DATABASE_URL": "postgresql://x@h/r"})
    assert out.returncode == 2 and "never on the production host" in out.stderr
    out = subprocess.run(["bash", "scripts/research_backfill.sh"], cwd=backend, capture_output=True, text=True,
                         env={**env, "APP_ENV": "development"})
    assert out.returncode == 2 and "RESEARCH_DATABASE_URL is not set" in out.stderr
