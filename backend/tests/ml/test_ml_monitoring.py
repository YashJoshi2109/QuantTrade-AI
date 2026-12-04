"""The monitoring job: immutable report + audit entry per run; a breach opens
a proposal and never moves the production pointer. SQLite, in-memory fakes,
synthetic numbers only."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.models.ml_governance import MLMonitoringReport
from governance_fixtures import BOT, MODEL, OWNER, Session, cfg, db, engine, events, pointer, register  # noqa: F401
from ml.governance import proposals, registry
from ml.monitoring import __main__ as cli
from ml.monitoring import job
from ml.monitoring.interfaces import InMemoryDataHealth, StaticOperational

NOW = datetime(2026, 12, 3, 22, 0, tzinfo=timezone.utc)
FEATURES = ["momentum_20d", "sue"]


def _health(**over):
    universe = [f"S{i:03d}" for i in range(100)]
    kw = dict(newest={"price_bars": NOW - timedelta(days=1), "fundamentals": NOW - timedelta(days=2)},
              universe=universe, covered_ids=universe, quality_events=0, quarantined=0)
    kw.update(over)
    return InMemoryDataHealth(**kw)


def _outcomes(ic_sign=1.0, days=30, names=40, seed=0):
    """Synthetic scored outcomes: realized = ic_sign * score + noise."""
    rng = np.random.default_rng(seed)
    rows = []
    for d in range(days):
        day = (datetime(2026, 9, 1) + timedelta(days=d)).date().isoformat()
        score = rng.normal(size=names)
        realized = ic_sign * 0.5 * score + rng.normal(scale=0.5, size=names)
        rows += [{"date": day, "symbol": f"S{i:03d}", "score": float(s), "realized": float(r)}
                 for i, (s, r) in enumerate(zip(score, realized))]
    return rows


def _healthy_inputs(**over):
    rng = np.random.default_rng(1)
    train = {f: rng.normal(size=2000).tolist() for f in FEATURES}
    recent = {f: rng.normal(size=500).tolist() for f in FEATURES}
    kw = dict(data_health=_health(), training_features=train, serving_features=recent,
              reference_scores=rng.normal(size=1000).tolist(), recent_scores=rng.normal(size=400).tolist(),
              scored_outcomes=_outcomes(), dataset_ref={"id": "panel-20261128", "sha256": "c" * 64, "kind": "pit_panel"},
              operational=StaticOperational({"requests": 500, "errors": 0, "p95_ms": 180, "source": "test"}))
    kw.update(over)
    return job.MonitoringInputs(**kw)


@pytest.fixture
def live(db, cfg):
    register(db, cfg, "v1")
    register(db, cfg, "v2")
    registry.promote(db, version_id="v1", actor="test-reviewer", trigger="cli", gate_config=cfg)
    registry.promote(db, version_id="v2", actor="test-reviewer", trigger="cli", gate_config=cfg)
    return "v2"


def _run(db, cfg, inputs, **kw):
    return job.run(db, MODEL, inputs, trigger="test", gate_config=cfg, now=kw.pop("now", NOW), **kw)


def test_repo_monitoring_config_is_valid_and_marked_provisional(tmp_path):
    c = job.load_monitoring_config()
    assert c.status == "provisional" and len(c.sha256) == 64 and set(c.thresholds) == set(job.CHECKS)
    bad = tmp_path / "m.yaml"
    bad.write_text("schema_version: 1\nfreshness: {warn_age_days: 1}\n")
    with pytest.raises(job.MonitoringConfigError):
        job.load_monitoring_config(bad)
    assert cli.main(["verify-config"]) == 0


def test_healthy_run_writes_an_immutable_report_and_an_audit_entry(db, cfg, live, Session, engine):
    before = pointer(Session)
    out = _run(db, cfg, _healthy_inputs())
    rep = out["report"]
    assert rep["status"] == "ok" and rep["reasons"] == ["every check is ok"] and out["proposal"] is None
    assert rep["version_id"] == "v2" and rep["model_name"] == MODEL
    assert rep["dataset_ref"] == {"status": "recorded", "id": "panel-20261128", "sha256": "c" * 64, "kind": "pit_panel"}
    assert rep["monitoring_config_sha256"] == job.load_monitoring_config().sha256
    assert rep["gate_config_sha256"] == cfg.sha256
    checks = rep["metrics"]["checks"]
    assert set(checks) == set(job.CHECKS) and all(c["status"] == "ok" for c in checks.values())
    assert set(checks["input_drift"]["features"]) == set(FEATURES)
    assert {"psi", "ks_statistic", "ks_p_value"} <= set(checks["input_drift"]["features"]["sue"])
    rq = checks["realized_quality"]
    assert rq["metrics"]["information_coefficient"] > 0.05 and rq["metrics"]["directional_accuracy"] > 0.54
    # judged with the gates' own thresholds (DA >= 0.54, IC >= 0.05 retained)
    assert rq["gates"]["G04_directional_accuracy"]["thresholds"] == {"min_directional_accuracy": 0.54}
    assert rq["gates"]["G05_information_coefficient"]["thresholds"] == {"min_information_coefficient": 0.05}
    assert rep["thresholds"]["monitoring_config_status"] == "provisional"

    last = registry.audit_entries(db, model_name=MODEL)[0]
    assert last["event_type"] == "monitoring_report" and last["inputs"]["report_id"] == rep["report_id"]
    assert last["outcome"]["report_sha256"] == rep["report_sha256"] and last["seq"] == rep["audit_seq"]
    assert registry.verify_chain(db) == (True, None)
    assert pointer(Session) == before

    for sql in ("UPDATE ml_monitoring_reports SET status = 'ok'", "DELETE FROM ml_monitoring_reports"):
        with pytest.raises(DBAPIError):
            with engine.begin() as conn:
                conn.execute(text(sql))
    assert job.latest_report(db, MODEL)["report_id"] == rep["report_id"]


def test_realized_quality_reuses_the_gate_metric_code(db, cfg, live, monkeypatch):
    """Not a reimplementation: the job calls the pipeline's IC function, the
    evaluator's directional accuracy and the gates' evaluators."""
    from ml import evaluate, phase9_ic
    from ml.governance import gates
    calls = []
    real_ic, real_cm, real_g05 = phase9_ic.daily_spearman, evaluate.compute_metrics, gates._EVALUATORS[
        "G05_information_coefficient"]
    monkeypatch.setattr(phase9_ic, "daily_spearman", lambda *a, **k: calls.append("ic") or real_ic(*a, **k))
    monkeypatch.setattr(evaluate, "compute_metrics", lambda *a, **k: calls.append("da") or real_cm(*a, **k))
    monkeypatch.setitem(gates._EVALUATORS, "G05_information_coefficient",
                        lambda *a, **k: calls.append("g05") or real_g05(*a, **k))
    _run(db, cfg, _healthy_inputs())
    assert calls == ["ic", "da", "g05"]


def test_quality_breach_opens_a_rollback_proposal_and_never_moves_the_pointer(db, cfg, live, Session):
    before = pointer(Session)
    out = _run(db, cfg, _healthy_inputs(scored_outcomes=_outcomes(ic_sign=-1.0)))
    rep, prop = out["report"], out["proposal"]
    assert rep["status"] == "breach"
    assert rep["metrics"]["checks"]["realized_quality"]["gates"]["G05_information_coefficient"]["status"] == "fail"
    assert any(r.startswith("realized_quality: breach") for r in rep["reasons"])

    assert pointer(Session) == before                              # still v2, same revision
    assert "rollback" not in events(db)[4:] and events(db).count("promotion") == 2

    assert prop["opened"] is True and prop["kind"] == "rollback" and prop["status"] == proposals.EVIDENCE
    d = proposals.describe(db, prop["proposal_id"])
    assert d["opened_by"] == "monitoring-job" and d["opened_by_kind"] == "automated"
    assert d["monitoring_report_id"] == rep["report_id"] and d["missing_evidence"] == []
    assert d["events"][-1]["details"]["reference"] == f"monitoring_report:{rep['report_id']}"

    # the job's identity can go no further
    for act in (proposals.approve, proposals.reject):
        with pytest.raises(proposals.HumanRequired):
            act(db, prop["proposal_id"], actor=job.ACTOR, reason="auto")
    assert pointer(Session) == before

    # a second breaching run adds evidence to the open proposal instead of opening another
    out2 = _run(db, cfg, _healthy_inputs(scored_outcomes=_outcomes(ic_sign=-1.0, seed=3)),
                now=NOW + timedelta(days=1))
    assert out2["proposal"]["proposal_id"] == prop["proposal_id"] and out2["proposal"]["opened"] is False
    assert len(proposals.list_proposals(db, model_name=MODEL)) == 1
    assert db.query(MLMonitoringReport).count() == 2

    # only a human decision executes it, through the registry
    proposals.approve(db, prop["proposal_id"], actor=OWNER, reason="live IC is negative")
    assert pointer(Session) == before                              # approval alone moves nothing
    proposals.execute(db, prop["proposal_id"], actor=OWNER, reason="roll back", kv=None)
    assert pointer(Session)[0] == "v1"


@pytest.mark.parametrize("over, check, kind", [
    ({"data_health": _health(newest={"price_bars": NOW - timedelta(days=30)})}, "freshness", "data_source_change"),
    ({"data_health": _health(newest={"price_bars": None})}, "freshness", "data_source_change"),
    ({"data_health": _health(covered_ids=[f"S{i:03d}" for i in range(50)])}, "coverage", "data_source_change"),
    ({"data_health": _health(quarantined=40)}, "data_quality", "data_source_change"),
    ({"serving_features": {f: (np.random.default_rng(5).normal(loc=3.0, size=500)).tolist() for f in FEATURES}},
     "input_drift", "retrain"),
    ({"recent_scores": np.random.default_rng(6).normal(loc=4.0, size=400).tolist()}, "prediction_drift", "retrain"),
    ({"operational": StaticOperational({"requests": 500, "errors": 100, "p95_ms": 150, "source": "test"})},
     "operational", "rollback"),
])
def test_each_breach_is_reported_with_evidence_and_proposed(db, cfg, live, Session, over, check, kind):
    before = pointer(Session)
    out = _run(db, cfg, _healthy_inputs(**over))
    assert out["report"]["status"] == "breach"
    assert out["report"]["metrics"]["checks"][check]["status"] == "breach"
    assert out["proposal"]["kind"] == kind and out["proposal"]["opened"] is True
    assert pointer(Session) == before


def test_rollback_is_not_proposed_when_there_is_nothing_to_roll_back_to(db, cfg, Session):
    register(db, cfg, "v1")
    registry.promote(db, version_id="v1", actor="test-reviewer", trigger="cli", gate_config=cfg)
    out = _run(db, cfg, _healthy_inputs(scored_outcomes=_outcomes(ic_sign=-1.0)))
    assert out["proposal"]["kind"] == "retrain" and pointer(Session)[0] == "v1"


def test_missing_evidence_is_never_ok(db, cfg, live):
    out = _run(db, cfg, job.MonitoringInputs())
    rep = out["report"]
    assert rep["status"] == "warn" and out["proposal"] is None
    assert all(c["status"] == "not_evaluated" for c in rep["metrics"]["checks"].values())
    assert rep["dataset_ref"] == {"status": "not_recorded"}
    # too few scored days: not judged at all
    few = _run(db, cfg, _healthy_inputs(scored_outcomes=_outcomes(ic_sign=-1.0, days=5)), now=NOW + timedelta(1))
    rq = few["report"]["metrics"]["checks"]["realized_quality"]
    assert rq["status"] == "not_evaluated" and few["report"]["status"] == "warn"
    # the data layer does not expose quality events yet
    ne = job.check_data_quality(_health(quality_events=None, quarantined=None),
                                job.load_monitoring_config().thresholds["data_quality"])
    assert ne["status"] == "not_evaluated" and ne["open_quality_events"] == "not_exposed"
    half = job.check_data_quality(_health(quality_events=0, quarantined=None),
                                  job.load_monitoring_config().thresholds["data_quality"])
    assert half["status"] == "warn"


def test_no_live_version_is_reported_and_proposes_nothing(db, cfg, Session):
    out = _run(db, cfg, _healthy_inputs())
    assert out["report"]["status"] == "no_live_model" and out["report"]["version_id"] is None
    assert "no_pointer" in out["report"]["reasons"][0] and out["proposal"] is None
    assert pointer(Session) is None and events(db) == ["monitoring_report"]


def test_shadow_scorer_history_feeds_prediction_drift_and_realized_ic(db, cfg, live, tmp_path):
    """The shadow scorer's own history files (ml.shadow_scorer) are the score and live-IC source."""
    rng = np.random.default_rng(2)
    tmp_path = tmp_path / "shadow" / "pit_composite_panel-x"
    tmp_path.mkdir(parents=True)
    for d in range(30):
        day = (datetime(2026, 9, 1) + timedelta(days=d)).date().isoformat()
        rec = {"model_id": "pit_composite@panel-x", "score_date": day, "variant": "pit_composite",
               "panel_sha256": "d" * 64,
               "scores": [{"symbol": f"S{i:03d}", "score": float(s), "rank_pct": 0.5}
                          for i, s in enumerate(rng.normal(size=40))]}
        if d < 25:
            rec["ic"] = {"score_date": day, "horizon": 20, "ic": 0.08, "n_names": 40}
        (tmp_path / f"{day}.json").write_text(json.dumps(rec))
    kw = job.inputs_from_shadow_history(tmp_path)
    assert len(kw["daily_ic"]) == 25 and len(kw["recent_scores"]) == 200 and kw["dataset_ref"]["sha256"] == "d" * 64
    rep = _run(db, cfg, job.MonitoringInputs(**kw))["report"]
    checks = rep["metrics"]["checks"]
    assert checks["prediction_drift"]["status"] == "ok"
    rq = checks["realized_quality"]
    assert rq["n_days"] == 25 and rq["gates"]["G05_information_coefficient"]["status"] == "pass"
    # the history has no per-name outcomes, so directional accuracy is stated as not evaluated
    assert rq["gates"]["G04_directional_accuracy"]["status"] == "not_evaluated" and rq["status"] == "warn"


def test_cli_run_and_latest(db, cfg, live, Session, tmp_path, monkeypatch, capsys):
    from app.db import database
    from ml.governance import config as gconfig
    monkeypatch.setattr(database, "SessionLocal", Session)
    monkeypatch.setattr(gconfig, "load_config", lambda *a, **k: cfg)
    bundle = {"data_health": {"newest_input_at": {"price_bars": "2020-01-01T00:00:00Z"},
                              "expected_universe": ["A", "B"], "covered": ["A", "B"],
                              "open_quality_events": 0, "quarantined_items": 0},
              "request_summary": {"requests": 100, "errors_5xx": 0, "p95_ms": 90}}
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(bundle))
    assert cli.main(["run", "--model", MODEL, "--bundle", str(path), "--out", str(tmp_path / "r.json")]) == 3
    out = capsys.readouterr().out
    assert "breach" in out and "a human must approve" in out
    assert json.loads((tmp_path / "r.json").read_text())["proposal"]["kind"] == "data_source_change"
    assert cli.main(["latest", "--model", MODEL]) == 0
    assert '"status": "breach"' in capsys.readouterr().out
    assert cli.main(["run", "--model", "lstm_h1"]) == 4            # no governed live version
    assert pointer(Session)[0] == "v2"


def test_admin_api_exposes_the_latest_report_read_only(db, cfg, live, Session):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import auth, mlops
    from app.db.database import get_db
    _run(db, cfg, _healthy_inputs())
    app = FastAPI()
    app.include_router(mlops.governance_router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: Session()
    app.dependency_overrides[auth.require_auth] = lambda: object()
    app.dependency_overrides[auth.require_admin] = lambda: object()
    c = TestClient(app)
    r = c.get("/api/v1/mlops/governance/monitoring/latest", params={"model": MODEL}).json()["report"]
    assert r["status"] == "ok" and r["version_id"] == "v2"
    assert len(c.get("/api/v1/mlops/governance/monitoring/reports").json()["reports"]) == 1
    assert c.get("/api/v1/mlops/governance/summary", params={"model": MODEL}).json()["monitoring"]["status"] == "ok"
    for verb in ("post", "put", "delete"):
        assert getattr(c, verb)("/api/v1/mlops/governance/monitoring/latest").status_code == 405
