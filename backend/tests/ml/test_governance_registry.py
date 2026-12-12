"""Model versioning, the append-only audit log, promotion and rollback.

SQLite only, no network. The database guards (triggers) are installed by the
same function production uses, ``install_governance_guards``.
"""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.db.database import Base, get_db
from app.models.ml_governance import (
    GovernanceImmutableError, MLGovernanceAuditLog, MLModelVersionRecord, MLProductionPointer,
    install_governance_guards,
)
from app.models.ml_training import ModelVersion, TrainingRun
from governance_fakes import COMMIT, SHA_A, SHA_B, SHA_C, approved_config, passing_inputs
from ml.governance import registry

MODEL = "ranker_h20"


@pytest.fixture
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path}/gov.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng, tables=[
        MLModelVersionRecord.__table__, MLGovernanceAuditLog.__table__, MLProductionPointer.__table__,
        TrainingRun.__table__, ModelVersion.__table__])
    assert install_governance_guards(eng) is True
    return eng


@pytest.fixture
def Session(engine):
    return sessionmaker(bind=engine, autoflush=False)


@pytest.fixture
def db(Session):
    s = Session()
    yield s
    s.close()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """The repo gate config with a recorded (test) approval; also what code
    paths that load the config themselves will see."""
    c, _, _ = approved_config(tmp_path)
    monkeypatch.setattr(registry, "load_config", lambda *a, **k: c)
    return c


def _failing_inputs():
    i = passing_inputs()
    i["universe"]["n_delisted"] = 0
    return i


def _register(db, cfg, version_id, *, inputs=None, sha=SHA_A, model=MODEL, **over):
    kw = dict(model_name=model, version_id=version_id, artifact_uri=f"s3://bucket/models/{version_id}/model.txt",
              artifact_sha256=sha, code_commit=COMMIT,
              data_snapshots=[{"id": "panel-20261128", "sha256": SHA_C, "kind": "pit_panel"}],
              config={"model": "lgbm", "seed": 42}, feature_list=["momentum_20d", "sue"],
              gate_inputs=passing_inputs() if inputs is None else inputs, actor="ci-bot", trigger="workflow",
              gate_config=cfg)
    kw.update(over)
    return registry.register_version(db, **kw)


def _events(db, model=MODEL):
    return [(e["event_type"], e["version_id"]) for e in reversed(registry.audit_entries(db, model_name=model))]


def _pointer(Session, model=MODEL):
    s = Session()
    try:
        p = s.get(MLProductionPointer, model)
        return p.version_id if p else None
    finally:
        s.close()


# ── version records ──────────────────────────────────────────────────────────

def test_version_record_holds_everything_needed_to_reproduce_and_audit(db, cfg):
    rec = _register(db, cfg, "v1")
    assert (rec.model_name, rec.version_id) == (MODEL, "v1")
    assert rec.artifact_uri.startswith("s3://") and rec.artifact_sha256 == SHA_A
    assert rec.code_commit == COMMIT
    assert rec.data_snapshots == [{"id": "panel-20261128", "sha256": SHA_C, "kind": "pit_panel"}]
    assert rec.config == {"model": "lgbm", "seed": 42} and list(rec.feature_list) == ["momentum_20d", "sue"]
    assert rec.gate_framework_version == cfg.framework_version and rec.gate_config_sha256 == cfg.sha256
    assert rec.gate_verdict == "PASS" and rec.gate_report["gates_total"] == 11
    assert len(rec.gate_report["gates"]) == 11 and rec.gate_report["inputs"]["metrics"]["directional_accuracy"] == 0.56
    assert rec.record_sha256 == registry.record_hash(registry._record_fields(rec))
    manifest = registry.version_manifest(rec)
    assert manifest["record_sha256"] == rec.record_sha256 and json.dumps(manifest)

    # registration is an evaluation, never a promotion
    assert registry.current_production(db, MODEL) is None
    ev = registry.audit_entries(db, model_name=MODEL)[0]
    assert ev["event_type"] == "evaluation" and ev["actor"] == "ci-bot" and ev["trigger"] == "workflow"
    assert ev["outcome"]["verdict"] == "PASS" and ev["outcome"]["gates_passed"] == 11
    assert ev["inputs"]["artifact_sha256"] == SHA_A and ev["inputs"]["code_commit"] == COMMIT
    assert ev["occurred_at"]


def test_failed_candidate_is_recorded_with_its_report(db, cfg):
    rec = _register(db, cfg, "v-bad", inputs=_failing_inputs())
    assert rec.gate_verdict == "FAIL" and rec.gate_report["blocking_gates"] == ["G03_survivorship_bias_control"]
    assert registry.audit_entries(db, model_name=MODEL)[0]["outcome"]["verdict"] == "FAIL"


@pytest.mark.parametrize("over", [
    {"artifact_uri": ""}, {"artifact_uri": None}, {"artifact_sha256": "abc"}, {"artifact_sha256": None},
    {"artifact_sha256": "G" * 64}, {"code_commit": "not-a-sha"}, {"code_commit": None},
    {"data_snapshots": []}, {"data_snapshots": None}, {"data_snapshots": [{"sha256": SHA_C}]},
    {"config": {}}, {"config": None}, {"feature_list": []}, {"feature_list": None},
    {"model_name": ""}, {"version_id": "has space"},
])
def test_incomplete_version_record_is_refused(db, cfg, over):
    with pytest.raises(registry.InvalidVersionRecord):
        _register(db, cfg, over.pop("version_id", "v1"), **over)
    assert db.query(MLModelVersionRecord).count() == 0 and registry.count_audit(db) == 0


def test_actor_and_trigger_are_required(db, cfg):
    for over in ({"actor": ""}, {"trigger": " "}):
        with pytest.raises(registry.GovernanceError):
            _register(db, cfg, "v1", **over)
    assert db.query(MLModelVersionRecord).count() == 0


def test_version_ids_are_never_reused(db, cfg):
    _register(db, cfg, "v1")
    with pytest.raises(registry.VersionExists):
        _register(db, cfg, "v1", sha=SHA_B)
    assert db.get(MLModelVersionRecord, "v1").artifact_sha256 == SHA_A


# ── immutability / append-only, enforced ─────────────────────────────────────

def test_orm_cannot_update_or_delete_version_records_or_audit_entries(db, cfg, Session):
    _register(db, cfg, "v1")
    for model, attr, value in ((MLModelVersionRecord, "gate_verdict", "FAIL"),
                               (MLGovernanceAuditLog, "actor", "someone-else")):
        s = Session()
        row = s.query(model).first()
        setattr(row, attr, value)
        with pytest.raises(GovernanceImmutableError):
            s.commit()
        s.rollback()
        s.delete(s.query(model).first())
        with pytest.raises(GovernanceImmutableError):
            s.commit()
        s.rollback()
        s.close()
    assert db.query(MLModelVersionRecord).count() == 1


@pytest.mark.parametrize("sql", [
    "UPDATE ml_governance_audit_log SET actor = 'x'",
    "UPDATE ml_governance_audit_log SET outcome = '{}' WHERE seq = 1",
    "DELETE FROM ml_governance_audit_log",
    "DELETE FROM ml_governance_audit_log WHERE seq = 1",
    "UPDATE ml_model_version_records SET gate_verdict = 'PASS'",
    "UPDATE ml_model_version_records SET artifact_sha256 = 'x', gate_report = '{}'",
    "DELETE FROM ml_model_version_records",
])
def test_database_rejects_raw_sql_mutation(db, cfg, engine, sql):
    """The trigger holds against SQL that never goes through the ORM."""
    _register(db, cfg, "v-bad", inputs=_failing_inputs())
    before = registry.audit_entries(db)
    with pytest.raises(DBAPIError) as e:
        with engine.begin() as conn:
            conn.execute(text(sql))
    assert "append-only" in str(e.value)
    db.expire_all()
    assert registry.audit_entries(db) == before
    assert db.get(MLModelVersionRecord, "v-bad").gate_verdict == "FAIL"


def test_guards_are_idempotent_and_installed_by_the_migration_script(tmp_path):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "create_ml_governance_tables",
        Path(__file__).resolve().parents[2] / "scripts" / "create_ml_governance_tables.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    eng = create_engine(f"sqlite:///{tmp_path}/fresh.db")
    mod.migrate(eng)
    mod.migrate(eng)                                  # second run is a no-op
    with eng.begin() as conn:
        tables = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))}
        triggers = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='trigger'"))}
    assert {"ml_model_version_records", "ml_governance_audit_log", "ml_production_pointer"} <= tables
    assert {"ml_governance_audit_log_no_update", "ml_governance_audit_log_no_delete",
            "ml_model_version_records_no_update", "ml_model_version_records_no_delete",
            "ml_production_pointer_gate_insert", "ml_production_pointer_gate_update"} <= triggers


def test_audit_chain_detects_tampering_by_someone_who_removed_the_trigger(db, cfg, engine):
    _register(db, cfg, "v1")
    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    assert registry.verify_chain(db) == (True, None)
    with engine.begin() as conn:                       # a privileged actor drops the guard
        conn.execute(text("DROP TRIGGER ml_governance_audit_log_no_update"))
        conn.execute(text("UPDATE ml_governance_audit_log SET actor = 'nobody' WHERE event_type = 'promotion'"))
    db.expire_all()
    ok, problem = registry.verify_chain(db)
    assert ok is False and "does not match its hash" in problem


def test_audit_chain_detects_a_removed_entry(db, cfg, engine):
    _register(db, cfg, "v1")
    _register(db, cfg, "v2")
    with engine.begin() as conn:
        conn.execute(text("DROP TRIGGER ml_governance_audit_log_no_delete"))
        conn.execute(text("DELETE FROM ml_governance_audit_log WHERE seq = 2"))
    db.expire_all()
    assert registry.verify_chain(db)[0] is False


# ── promotion needs a passing 11-gate report ─────────────────────────────────

def test_promotion_sets_the_pointer_and_writes_one_audit_entry(db, cfg, Session):
    _register(db, cfg, "v1")
    rec = registry.promote(db, version_id="v1", actor="ops-admin", trigger="admin_api", reason="first release",
                           gate_config=cfg)
    assert rec.version_id == "v1" and _pointer(Session) == "v1"
    assert registry.current_production(db, MODEL).artifact_sha256 == SHA_A
    e = registry.audit_entries(db, model_name=MODEL)[0]
    assert e["event_type"] == "promotion" and e["actor"] == "ops-admin" and e["trigger"] == "admin_api"
    assert e["inputs"] == {"from_version": None, "to_version": "v1", "reason": "first release",
                           "artifact_sha256": SHA_A, "record_sha256": rec.record_sha256,
                           "gate_config_sha256": cfg.sha256}
    assert e["outcome"]["promoted"] is True and e["outcome"]["gate"]["verdict"] == "PASS"
    ptr = db.get(MLProductionPointer, MODEL)
    assert ptr.audit_seq == e["seq"] and ptr.updated_by == "ops-admin"


def test_version_that_was_never_evaluated_cannot_be_promoted(db, cfg, Session):
    with pytest.raises(registry.PromotionBlocked, match="never been evaluated"):
        registry.promote(db, version_id="ghost", actor="ops", trigger="cli", gate_config=cfg)
    assert _pointer(Session) is None
    e = registry.audit_entries(db)[0]
    assert e["event_type"] == "rejection" and e["version_id"] == "ghost" and e["outcome"]["promoted"] is False


@pytest.mark.parametrize("mutate,blocker", [
    (lambda i: i["universe"].__setitem__("n_delisted", 0), "G03_survivorship_bias_control"),
    (lambda i: i["metrics"].__setitem__("directional_accuracy", 0.53), "G04_directional_accuracy"),
    (lambda i: i["metrics"].__setitem__("information_coefficient", 0.04), "G05_information_coefficient"),
    (lambda i: i.pop("leakage"), "G02_leakage_prevention"),                 # not evaluated
    (lambda i: i.pop("cost"), "G07_cost_adjusted_performance"),
    (lambda i: i.pop("walk_forward"), "G01_walk_forward_validation"),
    (lambda i: i.pop("benchmark"), "G08_benchmark_comparison"),
])
def test_failed_or_unevaluated_gate_blocks_promotion(db, cfg, Session, mutate, blocker):
    inputs = passing_inputs()
    mutate(inputs)
    _register(db, cfg, "v1", inputs=inputs)
    with pytest.raises(registry.PromotionBlocked, match=blocker):
        registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    assert _pointer(Session) is None
    assert _events(db) == [("evaluation", "v1"), ("rejection", "v1")]
    assert registry.audit_entries(db)[0]["inputs"]["blocking_gates"] == [blocker]


def test_database_refuses_a_pointer_to_a_version_without_a_passing_report(db, cfg, engine, Session):
    """Even a direct write, bypassing the registry, cannot make a failed model production."""
    _register(db, cfg, "v-bad", inputs=_failing_inputs())
    _register(db, cfg, "v-good")
    for vid in ("v-bad", "no-such-version"):
        with pytest.raises(DBAPIError, match="no passing gate report"):
            with engine.begin() as conn:
                conn.execute(text(
                    "INSERT INTO ml_production_pointer (model_name, version_id, revision, audit_seq, updated_at, "
                    "updated_by) VALUES (:m, :v, 1, 1, '2026-01-01', 'x')"), {"m": MODEL, "v": vid})
    registry.promote(db, version_id="v-good", actor="ops", trigger="cli", gate_config=cfg)
    with pytest.raises(DBAPIError, match="no passing gate report"):
        with engine.begin() as conn:
            conn.execute(text("UPDATE ml_production_pointer SET version_id = 'v-bad'"))
    assert _pointer(Session) == "v-good"


def test_proposed_but_unapproved_gate_config_cannot_promote(db, cfg, Session, tmp_path):
    """Gates can be evaluated under a config that is only proposed; nothing is
    promoted until a reviewer has recorded the approval."""
    from ml.governance import config as gconfig
    d = tmp_path / "proposed"
    d.mkdir()
    _, cfg_path, appr_path = approved_config(d, approve=False)
    appr_path.write_text(json.dumps({"schema_version": 1, "approvals": [
        {"status": "proposed", "config_sha256": cfg.sha256, "framework_version": cfg.framework_version}]}))
    proposed = gconfig.load_config(cfg_path, appr_path)
    assert proposed.sha256 == cfg.sha256 and proposed.approved is False

    rec = _register(db, proposed, "v1")
    assert rec.gate_verdict == "PASS"
    with pytest.raises(registry.PromotionBlocked, match="only proposed"):
        registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=proposed)
    assert _pointer(Session) is None and _events(db)[-1] == ("rejection", "v1")
    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)     # once approved
    assert _pointer(Session) == "v1"


def test_report_from_an_older_gate_config_cannot_promote(db, cfg, Session, tmp_path):
    d = tmp_path / "other"
    d.mkdir()

    def mutate(raw):
        next(g for g in raw["gates"] if g["id"] == "G06_ic_consistency")["thresholds"]["min_ic_hit_rate"] = 0.50
    looser, _, _ = approved_config(d, mutate=mutate)
    _register(db, looser, "v1")
    with pytest.raises(registry.PromotionBlocked, match="different gate configuration"):
        registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    assert _pointer(Session) is None


def test_promoting_the_current_version_again_changes_nothing(db, cfg):
    _register(db, cfg, "v1")
    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    n = registry.count_audit(db)
    with pytest.raises(registry.GovernanceError, match="already the production version"):
        registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    assert registry.count_audit(db) == n and registry.promotion_stack(db, MODEL) == ["v1"]


def test_models_have_independent_pointers(db, cfg, Session):
    _register(db, cfg, "a1", model="model_a")
    _register(db, cfg, "b1", model="model_b", sha=SHA_B)
    registry.promote(db, version_id="a1", actor="ops", trigger="cli", gate_config=cfg)
    registry.promote(db, version_id="b1", actor="ops", trigger="cli", gate_config=cfg)
    assert _pointer(Session, "model_a") == "a1" and _pointer(Session, "model_b") == "b1"
    with pytest.raises(registry.NoPreviousVersion):
        registry.rollback(db, model_name="model_a", actor="ops", trigger="cli", reason="test")
    assert _pointer(Session, "model_b") == "b1"


def test_estimated_data_flag_travels_to_the_version_record_and_audit_log(db, cfg):
    inputs = passing_inputs()
    inputs["data_flags"] = {"estimated": True, "estimated_sections": ["cost"],
                            "estimated_fields": ["confirmed_failure_outcome_unavailable"]}
    rec = _register(db, cfg, "v1", inputs=inputs)
    assert rec.estimated_data is True and rec.gate_report["estimated_sections"] == ["cost"]
    assert registry.audit_entries(db)[0]["outcome"]["estimated_data"] is True
    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    assert registry.audit_entries(db)[0]["outcome"]["gate"]["estimated_data"] is True


# ── rollback ─────────────────────────────────────────────────────────────────

def _three_versions(db, cfg):
    for vid, sha in (("v1", SHA_A), ("v2", SHA_B), ("v3", SHA_C)):
        _register(db, cfg, vid, sha=sha)


def test_rollback_makes_the_previous_promoted_version_current_and_audits_it(db, cfg, Session):
    _three_versions(db, cfg)
    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    registry.promote(db, version_id="v2", actor="ops", trigger="cli", gate_config=cfg)
    n = registry.count_audit(db)

    rec = registry.rollback(db, model_name=MODEL, actor="on-call", trigger="admin_api", reason="live IC collapsed")
    assert rec.version_id == "v1" and _pointer(Session) == "v1"
    assert registry.current_production(db, MODEL).artifact_sha256 == SHA_A
    assert registry.count_audit(db) == n + 1
    e = registry.audit_entries(db, model_name=MODEL)[0]
    assert e["event_type"] == "rollback" and e["version_id"] == "v1"
    assert e["actor"] == "on-call" and e["trigger"] == "admin_api"
    assert e["inputs"] == {"from_version": "v2", "to_version": "v1", "reason": "live IC collapsed"}
    assert e["outcome"]["rolled_back"] is True and e["outcome"]["production_version"] == "v1"
    assert e["outcome"]["artifact_sha256"] == SHA_A
    assert db.get(MLProductionPointer, MODEL).audit_seq == e["seq"]
    assert registry.verify_chain(db) == (True, None)


def test_rollback_walks_back_one_promotion_at_a_time(db, cfg, Session):
    _three_versions(db, cfg)
    for vid in ("v1", "v2", "v3"):
        registry.promote(db, version_id=vid, actor="ops", trigger="cli", gate_config=cfg)
    assert registry.rollback(db, model_name=MODEL, actor="ops", trigger="cli", reason="r1").version_id == "v2"
    assert registry.rollback(db, model_name=MODEL, actor="ops", trigger="cli", reason="r2").version_id == "v1"
    assert _pointer(Session) == "v1" and registry.promotion_stack(db, MODEL) == ["v1"]
    with pytest.raises(registry.NoPreviousVersion):
        registry.rollback(db, model_name=MODEL, actor="ops", trigger="cli", reason="r3")
    assert _pointer(Session) == "v1"
    # a version rolled back from can be promoted again (it still has its passing report)
    registry.promote(db, version_id="v3", actor="ops", trigger="cli", gate_config=cfg)
    assert registry.rollback(db, model_name=MODEL, actor="ops", trigger="cli", reason="r4").version_id == "v1"


@pytest.mark.parametrize("promoted", [[], ["v1"]])
def test_rollback_with_nothing_to_go_back_to_is_refused_and_audited(db, cfg, Session, promoted):
    _three_versions(db, cfg)
    for vid in promoted:
        registry.promote(db, version_id=vid, actor="ops", trigger="cli", gate_config=cfg)
    before = _pointer(Session)
    with pytest.raises(registry.NoPreviousVersion):
        registry.rollback(db, model_name=MODEL, actor="ops", trigger="cli", reason="panic")
    assert _pointer(Session) == before
    e = registry.audit_entries(db, model_name=MODEL)[0]
    assert e["event_type"] == "rejection" and "rollback refused" in e["outcome"]["reason"]
    assert e["inputs"]["reason"] == "panic"


def test_rollback_requires_a_reason_and_an_actor(db, cfg, Session):
    _three_versions(db, cfg)
    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    registry.promote(db, version_id="v2", actor="ops", trigger="cli", gate_config=cfg)
    n = registry.count_audit(db)
    for kw in ({"reason": ""}, {"reason": "  "}, {"actor": ""}):
        args = {"model_name": MODEL, "actor": "ops", "trigger": "cli", "reason": "ok", **kw}
        with pytest.raises(registry.GovernanceError):
            registry.rollback(db, **args)
    assert _pointer(Session) == "v2" and registry.count_audit(db) == n


def test_rollback_does_not_depend_on_the_current_gate_config(db, cfg, Session, monkeypatch):
    """Rollback is the emergency path: it must work even if the gate config
    on disk is broken or has changed since the old version was promoted."""
    _three_versions(db, cfg)
    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    registry.promote(db, version_id="v2", actor="ops", trigger="cli", gate_config=cfg)

    def boom(*a, **k):
        raise AssertionError("rollback must not load the gate config")
    monkeypatch.setattr(registry, "load_config", boom)
    assert registry.rollback(db, model_name=MODEL, actor="ops", trigger="cli", reason="bad").version_id == "v1"


def test_rollback_refuses_when_pointer_and_audit_log_disagree(db, cfg, engine, Session):
    _three_versions(db, cfg)
    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    registry.promote(db, version_id="v2", actor="ops", trigger="cli", gate_config=cfg)
    with engine.begin() as conn:       # someone moved the pointer by hand (v3 has a passing report)
        conn.execute(text("UPDATE ml_production_pointer SET version_id = 'v3'"))
    db.expire_all()
    with pytest.raises(registry.RegistryInconsistent):
        registry.rollback(db, model_name=MODEL, actor="ops", trigger="cli", reason="x")
    assert _pointer(Session) == "v3"


# ── atomicity of the production pointer ──────────────────────────────────────

@pytest.mark.parametrize("fail_at", ["_set_pointer", "_mirror_legacy_status"])
def test_promotion_is_all_or_nothing(db, cfg, Session, monkeypatch, fail_at):
    _three_versions(db, cfg)
    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    events, revision = _events(db), db.get(MLProductionPointer, MODEL).revision

    def boom(*a, **k):
        raise RuntimeError("crash between the audit entry and the commit")
    monkeypatch.setattr(registry, fail_at, boom)
    with pytest.raises(RuntimeError):
        registry.promote(db, version_id="v2", actor="ops", trigger="cli", gate_config=cfg)
    monkeypatch.undo()

    assert _pointer(Session) == "v1"                       # pointer did not move
    s = Session()
    assert [(e["event_type"], e["version_id"]) for e in reversed(registry.audit_entries(s, model_name=MODEL))] == events
    assert s.get(MLProductionPointer, MODEL).revision == revision
    assert registry.verify_chain(s) == (True, None)
    s.close()


@pytest.mark.parametrize("fail_at", ["_set_pointer", "_mirror_legacy_status"])
def test_rollback_is_all_or_nothing(db, cfg, Session, monkeypatch, fail_at):
    _three_versions(db, cfg)
    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    registry.promote(db, version_id="v2", actor="ops", trigger="cli", gate_config=cfg)
    events = _events(db)

    def boom(*a, **k):
        raise RuntimeError("crash")
    monkeypatch.setattr(registry, fail_at, boom)
    with pytest.raises(RuntimeError):
        registry.rollback(db, model_name=MODEL, actor="ops", trigger="cli", reason="x")
    monkeypatch.undo()

    s = Session()
    assert _pointer(Session) == "v2"
    assert [(e["event_type"], e["version_id"]) for e in reversed(registry.audit_entries(s, model_name=MODEL))] == events
    s.close()
    # and the operation still works afterwards
    assert registry.rollback(db, model_name=MODEL, actor="ops", trigger="cli", reason="x").version_id == "v1"


def test_audit_entry_failure_leaves_the_pointer_alone(db, cfg, Session, monkeypatch):
    _three_versions(db, cfg)
    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)

    def boom(*a, **k):
        raise RuntimeError("audit log unavailable")
    monkeypatch.setattr(registry, "_append", boom)
    with pytest.raises(RuntimeError):
        registry.promote(db, version_id="v2", actor="ops", trigger="cli", gate_config=cfg)
    assert _pointer(Session) == "v1"


def test_stale_pointer_revision_is_a_conflict_not_a_lost_update(db, cfg, Session):
    """Two operations read the same pointer; the second to write must fail."""
    _three_versions(db, cfg)
    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    stale = SimpleNamespace(revision=db.get(MLProductionPointer, MODEL).revision)
    other = Session()
    registry.promote(other, version_id="v2", actor="ops-2", trigger="cli", gate_config=cfg)   # wins the race
    other.close()
    with pytest.raises(registry.ConcurrentUpdate):
        registry._set_pointer(db, stale, model_name=MODEL, version_id="v3", audit_seq=99, actor="ops")
    db.rollback()
    assert _pointer(Session) == "v2"


def test_legacy_model_versions_status_follows_the_pointer(db, cfg, Session):
    _three_versions(db, cfg)
    for vid in ("v1", "v2"):
        db.add(ModelVersion(model_version=vid, promotion_status="staging"))
    db.add(ModelVersion(model_version="old-prod", promotion_status="production"))
    db.commit()

    def status():
        s = Session()
        out = {m.model_version: m.promotion_status for m in s.query(ModelVersion).all()}
        s.close()
        return out

    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    assert status() == {"v1": "production", "v2": "staging", "old-prod": "archived"}
    registry.promote(db, version_id="v2", actor="ops", trigger="cli", gate_config=cfg)
    assert status() == {"v1": "archived", "v2": "production", "old-prod": "archived"}
    registry.rollback(db, model_name=MODEL, actor="ops", trigger="cli", reason="x")
    assert status() == {"v1": "production", "v2": "archived", "old-prod": "archived"}


# ── threshold changes are audited ────────────────────────────────────────────

def test_every_gate_config_is_audited_the_first_time_it_is_used(db, cfg, tmp_path):
    _register(db, cfg, "v1")
    _register(db, cfg, "v2")
    changes = [e for e in registry.audit_entries(db) if e["event_type"] == "threshold_change"]
    assert len(changes) == 1                                       # once per config, not per evaluation
    first = changes[0]
    assert first["outcome"]["config_sha256"] == cfg.sha256 and first["outcome"]["first_use"] is True
    assert first["outcome"]["thresholds"]["G04_directional_accuracy"] == {"min_directional_accuracy": 0.54}
    assert first["inputs"]["approval"]["approved_by"] == "test-reviewer"
    assert first["seq"] < next(e["seq"] for e in registry.audit_entries(db) if e["version_id"] == "v1")

    d = tmp_path / "next"
    d.mkdir()

    def mutate(raw):
        next(g for g in raw["gates"] if g["id"] == "G11_robustness_reruns")["thresholds"]["min_runs"] = 15
    stricter, _, _ = approved_config(d, mutate=mutate)
    inputs = passing_inputs()
    inputs["robustness"] = {"n_planned": 15, "runs": [{"information_coefficient": 0.06, "net_sharpe": 1.0}] * 15}
    _register(db, stricter, "v3", inputs=inputs)
    changes = [e for e in registry.audit_entries(db) if e["event_type"] == "threshold_change"]
    assert len(changes) == 2
    assert changes[0]["inputs"]["previous_config_sha256"] == cfg.sha256
    assert changes[0]["outcome"]["config_sha256"] == stricter.sha256
    assert changes[0]["outcome"]["thresholds"]["G11_robustness_reruns"]["min_runs"] == 15
    assert registry.verify_chain(db) == (True, None)


def test_audit_log_records_every_kind_of_event_in_order(db, cfg):
    _register(db, cfg, "v-bad", inputs=_failing_inputs())
    _three_versions(db, cfg)
    with pytest.raises(registry.PromotionBlocked):
        registry.promote(db, version_id="v-bad", actor="ops", trigger="cli", gate_config=cfg)
    registry.promote(db, version_id="v1", actor="ops", trigger="cli", gate_config=cfg)
    registry.promote(db, version_id="v2", actor="ops", trigger="cli", gate_config=cfg)
    registry.rollback(db, model_name=MODEL, actor="ops", trigger="cli", reason="x")
    entries = list(reversed(registry.audit_entries(db)))
    assert [e["event_type"] for e in entries] == [
        "threshold_change", "evaluation", "evaluation", "evaluation", "evaluation", "rejection", "promotion",
        "promotion", "rollback"]
    assert [e["seq"] for e in entries] == list(range(1, 10))
    for e in entries:                                  # who / what / when / inputs / outcome on every entry
        assert e["actor"] and e["trigger"] and e["occurred_at"] and e["entry_hash"]
        assert isinstance(e["inputs"], dict) and isinstance(e["outcome"], dict)
    with pytest.raises(registry.GovernanceError):
        registry._append(db, event_type="made_up", actor="a", trigger="t", inputs={}, outcome={})


# ── the old entry points now go through the framework ────────────────────────

def test_file_registry_can_no_longer_promote_or_roll_back(tmp_path, monkeypatch):
    from ml import model_registry as mr
    monkeypatch.setattr(mr, "REGISTRY_DIR", tmp_path)
    monkeypatch.setattr(mr, "REGISTRY_FILE", tmp_path / "registry.json")
    reg = mr.ModelRegistry()
    reg.register_model("lstm_h7", "missing.pt", {"directional_accuracy": 0.99})
    with pytest.raises(mr.PromotionNotAllowed):
        reg.promote("lstm_h7", 1, "production")
    with pytest.raises(mr.PromotionNotAllowed):
        reg.promote("lstm_h7", 1)                       # production is the default stage
    with pytest.raises(mr.PromotionNotAllowed):
        reg.rollback("lstm_h7")
    assert reg.get_version("lstm_h7", 1).stage == "staging"
    assert reg.promote("lstm_h7", 1, "archived").stage == "archived"


def test_training_pipeline_has_no_auto_promote_stage():
    import inspect
    from ml import pipeline
    src = inspect.getsource(pipeline)
    assert "model_registry.promote" not in src and '"promotion"' in src
    from app.services import ml_metadata_service as mds
    assert not hasattr(mds, "promote_model_version")


def test_only_governance_moves_the_pointer_or_writes_the_edge_key():
    """One promotion framework: nothing outside backend/ml/governance writes the
    production pointer table or the Cloudflare KV serving key (workflows and
    Lambdas included). Tests and the read-only edge worker are excluded."""
    from pathlib import Path
    repo = Path(__file__).resolve().parents[3]
    allowed = {repo / "backend/ml/governance/edge.py", repo / "backend/ml/governance/registry.py",
               repo / "backend/app/models/ml_governance.py"}
    roots = [repo / "backend/app", repo / "backend/ml", repo / "backend/scripts", repo / "infra/lambdas",
             repo / ".github/workflows"]
    offenders = []
    for root in roots:
        for p in root.rglob("*"):
            if p.suffix not in (".py", ".yml", ".yaml", ".sh") or p in allowed:
                continue
            if "tests" in p.parts or "package" in p.parts:
                continue
            src = p.read_text(errors="ignore")
            if "storage/kv/namespaces" in src or "MLProductionPointer(" in src:
                offenders.append(str(p.relative_to(repo)))
    assert offenders == []


@pytest.fixture
def api(engine, Session, monkeypatch):
    from app.api import ml_runs, mlops
    from app.api.auth import require_admin, require_auth
    monkeypatch.setenv("ML_CALLBACK_SECRET", "test-secret")
    monkeypatch.setattr(ml_runs, "_cached_callback_secret", None)
    app = FastAPI()
    app.include_router(ml_runs.internal_router, prefix="/api/v1")
    app.include_router(ml_runs.router, prefix="/api/v1")
    app.include_router(mlops.router, prefix="/api/v1")

    def _db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    admin = SimpleNamespace(id=1, username="ops-admin", email=None, is_admin=True)
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[require_auth] = lambda: admin
    app.dependency_overrides[require_admin] = lambda: admin
    with TestClient(app) as c:
        c.secret = {"X-ML-Callback-Secret": "test-secret"}
        yield c
    monkeypatch.setattr(ml_runs, "_cached_callback_secret", None)


def _run_body(version, **over):
    body = {"model_version": version, "avg_da": 0.60, "avg_ic": 0.10, "promotion_status": "production"}
    body.update(over)
    return body


def _full_body(version, **over):
    body = _run_body(version, model_name=MODEL, artifact_uri=f"s3://bucket/{version}/model.pt", artifact_sha256=SHA_A,
                     code_commit=COMMIT, data_snapshots=[{"id": "snap-1"}], config={"epochs": 20},
                     feature_list=["f1", "f2"], gate_inputs=passing_inputs())
    body.update(over)
    return body


def test_auto_promote_endpoint_does_not_promote_on_da_and_ic_alone(api, cfg, Session):
    """The old rule: DA and IC above the thresholds => production. Now those
    two numbers alone register a staging version and write a rejection."""
    r = api.post(f"/api/v1/internal/ml/runs/{uuid.uuid4()}/promote", json=_run_body("v20261203_0100"),
                 headers=api.secret)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["promoted"] is False and body["promotion_status"] == "staging"
    assert body["requested_status"] == "production" and "version record fields" in body["reason"]
    s = Session()
    assert s.get(ModelVersion, "v20261203_0100").promotion_status == "staging"
    assert s.query(MLProductionPointer).count() == 0
    assert registry.audit_entries(s)[0]["event_type"] == "rejection"
    s.close()


def test_auto_promote_endpoint_evaluates_gates_server_side(api, cfg, Session):
    run = uuid.uuid4()
    # complete version record, evidence that fails one gate: registered, evaluated, not promoted
    bad = passing_inputs()
    bad["universe"]["n_delisted"] = 0
    r = api.post(f"/api/v1/internal/ml/runs/{run}/promote", json=_full_body("v-a", gate_inputs=bad),
                 headers=api.secret).json()
    assert r["promoted"] is False and r["promotion_status"] == "staging"
    assert r["gate"]["verdict"] == "FAIL" and r["gate"]["blocking_gates"] == ["G03_survivorship_bias_control"]

    # the caller's averages are evidence too: the server uses the bundle's own metrics when given
    r = api.post(f"/api/v1/internal/ml/runs/{run}/promote", json=_full_body("v-b"), headers=api.secret).json()
    assert r["promoted"] is True and r["promotion_status"] == "production" and r["gate"]["verdict"] == "PASS"
    s = Session()
    assert s.get(MLProductionPointer, MODEL).version_id == "v-b"
    assert s.get(ModelVersion, "v-b").promotion_status == "production"
    assert s.get(ModelVersion, "v-a").promotion_status == "staging"
    # the promotion is followed by the recorded outcome of the edge-key write (no edge client in tests)
    assert [e["event_type"] for e in registry.audit_entries(s, model_name=MODEL)][:3] == [
        "edge_sync", "promotion", "evaluation"]
    assert registry.audit_entries(s, model_name=MODEL)[1]["trigger"] == "auto_promote"
    assert r["edge_sync"]["status"] == "not_configured"
    s.close()


def test_auto_promote_endpoint_ignores_a_client_supplied_verdict(api, cfg, Session):
    forged = passing_inputs()
    forged["metrics"]["directional_accuracy"] = 0.50
    body = _full_body("v-x", gate_inputs=forged)
    body["gate_report"] = {"verdict": "PASS"}            # not a field: ignored
    body["promoted"] = True
    r = api.post(f"/api/v1/internal/ml/runs/{uuid.uuid4()}/promote", json=body, headers=api.secret).json()
    assert r["promoted"] is False and r["gate"]["blocking_gates"] == ["G04_directional_accuracy"]
    assert _pointer(Session) is None


def test_auto_promote_endpoint_blocks_when_the_gate_config_is_unapproved(api, Session, monkeypatch):
    from ml.governance import config as gconfig

    def unapproved(*a, **k):
        raise gconfig.UnapprovedThresholdChange("config changed without approval")
    monkeypatch.setattr(registry, "load_config", unapproved)
    r = api.post(f"/api/v1/internal/ml/runs/{uuid.uuid4()}/promote", json=_full_body("v-y"), headers=api.secret)
    assert r.status_code == 200 and r.json()["promoted"] is False
    assert "UnapprovedThresholdChange" in r.json()["reason"] and _pointer(Session) is None


def test_auto_promote_endpoint_with_the_repo_config(api, Session):
    """Whatever the committed approval state is, the endpoint never promotes
    under a config that no reviewer has approved."""
    from ml.governance import load_config
    r = api.post(f"/api/v1/internal/ml/runs/{uuid.uuid4()}/promote", json=_full_body("v-z"),
                 headers=api.secret).json()
    assert r["gate"]["verdict"] == "PASS"
    assert r["promoted"] is load_config().approved


def test_auto_promote_endpoint_still_requires_the_callback_secret(api, cfg):
    r = api.post(f"/api/v1/internal/ml/runs/{uuid.uuid4()}/promote", json=_full_body("v1"))
    assert r.status_code == 401
    r = api.post(f"/api/v1/internal/ml/runs/{uuid.uuid4()}/promote", json=_full_body("v1", promotion_status="live"),
                 headers=api.secret)
    assert r.status_code == 400


def test_admin_promote_endpoints_refuse_a_version_without_a_passing_report(api, cfg, db, Session):
    db.add(ModelVersion(model_version="legacy-v1", promotion_status="staging"))
    db.commit()
    _register(db, cfg, "v-bad", inputs=_failing_inputs())
    for url in ("/api/v1/internal/ml/models/versions/legacy-v1/promote",
                "/api/v1/internal/ml/models/versions/v-bad/promote",
                f"/api/v1/mlops/models/{MODEL}/promote?version=v-bad",
                f"/api/v1/mlops/models/{MODEL}/promote?version=legacy-v1"):
        r = api.post(url)
        assert r.status_code == 409, (url, r.text)
    assert _pointer(Session) is None
    s = Session()
    assert s.get(ModelVersion, "legacy-v1").promotion_status == "staging"
    rejections = [e for e in registry.audit_entries(s) if e["event_type"] == "rejection"]
    assert len(rejections) == 4 and {e["actor"] for e in rejections} == {"ops-admin"}
    assert {e["trigger"] for e in rejections} == {"admin_api"}
    s.close()
    assert api.post(f"/api/v1/mlops/models/{MODEL}/promote?version=v-bad&stage=staging").status_code == 400


def test_admin_promote_and_rollback_endpoints(api, cfg, db, Session):
    _three_versions(db, cfg)
    assert api.post("/api/v1/internal/ml/models/versions/v1/promote").json()["promotion_status"] == "production"
    assert api.post(f"/api/v1/mlops/models/{MODEL}/promote?version=v2").status_code == 200
    assert _pointer(Session) == "v2"

    assert api.post(f"/api/v1/mlops/models/{MODEL}/rollback").status_code == 422          # reason is required
    r = api.post(f"/api/v1/mlops/models/{MODEL}/rollback", params={"reason": "bad live IC"})
    assert r.status_code == 200 and r.json()["model"]["version_id"] == "v1"
    assert _pointer(Session) == "v1"
    s = Session()
    sync, e = registry.audit_entries(s, model_name=MODEL)[:2]
    assert e["event_type"] == "rollback" and e["actor"] == "ops-admin" and e["inputs"]["reason"] == "bad live IC"
    assert sync["event_type"] == "edge_sync" and sync["outcome"]["version"] == "v1"
    assert r.json()["edge_sync"]["status"] == "not_configured"
    s.close()
    r = api.post(f"/api/v1/mlops/models/{MODEL}/rollback", params={"reason": "again"})
    assert r.status_code == 400 and _pointer(Session) == "v1"


# ── command line ─────────────────────────────────────────────────────────────

def test_cli_promote_rollback_and_audit(db, cfg, Session, monkeypatch, capsys):
    from ml.governance import __main__ as cli_mod
    from ml.governance import config as gconfig
    monkeypatch.setattr(cli_mod, "_session", lambda: Session())
    monkeypatch.setattr(gconfig, "load_config", lambda *a, **k: cfg)
    from governance_fakes import FakeKV
    from ml.governance import edge
    kv = FakeKV()
    monkeypatch.setattr(edge, "default_kv", lambda: kv)
    _three_versions(db, cfg)
    _register(db, cfg, "v-bad", inputs=_failing_inputs())

    assert cli_mod.main(["promote", "--version-id", "v-bad", "--actor", "ops"]) == 2
    assert "REFUSED" in capsys.readouterr().err
    assert cli_mod.main(["promote", "--version-id", "v1", "--actor", "ops", "--reason", "release"]) == 0
    assert cli_mod.main(["promote", "--version-id", "v2", "--actor", "ops"]) == 0
    assert cli_mod.main(["rollback", "--model", MODEL, "--actor", "on-call", "--reason", "regression"]) == 0
    assert _pointer(Session) == "v1"
    assert kv.store[edge.kv_key(MODEL)]["version"] == "v1"        # the edge key followed the rollback
    assert cli_mod.main(["rollback", "--model", MODEL, "--actor", "on-call", "--reason", "again"]) == 2
    capsys.readouterr()
    assert cli_mod.main(["audit", "--model", MODEL]) == 0
    out = capsys.readouterr().out
    assert "hash chain: OK" in out and '"event_type": "rollback"' in out and '"trigger": "cli"' in out
