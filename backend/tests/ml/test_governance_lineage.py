"""Lineage: one query answers what produced a version and what watched it."""
from __future__ import annotations

import json

import pytest

from governance_fakes import COMMIT, SHA_B, FakeKV
from governance_fixtures import BOT, MODEL, OWNER, Session, cfg, db, engine, pointer, register  # noqa: F401
from ml.governance import lineage, proposals, registry
from ml.monitoring import job

NO_WAIT = {"retry_delays": (0, 0), "sleep": lambda s: None}


def _promote_via_proposal(db, cfg, version):
    pid = proposals.open_proposal(db, kind="promote", model_name=MODEL, summary="release", reason="test",
                                  actor=BOT, trigger="test", target_version_id=version).proposal_id
    proposals.attach_evidence(db, pid, actor=BOT, trigger="test", kind="gate_report", reference=version)
    proposals.approve(db, pid, actor=OWNER, reason="reviewed the gate report")
    proposals.execute(db, pid, actor=OWNER, reason="release", gate_config=cfg, kv=FakeKV(), **NO_WAIT)
    return pid


def test_lineage_of_the_live_version_answers_every_question(db, cfg):
    manifest = lineage.dataset_manifest_snapshot("dataset-2026-11-28", SHA_B)
    register(db, cfg, "v1", data_snapshots=[{"id": "panel-20261128", "kind": "pit_panel"}, manifest])
    pid = _promote_via_proposal(db, cfg, "v1")
    rep = job.run(db, MODEL, job.MonitoringInputs(), trigger="test", gate_config=cfg)["report"]

    L = lineage.lineage(db, model_name=MODEL)
    assert L["version_id"] == "v1" and L["is_live"] is True and L["record_intact"] is True
    assert L["code_commit"] == {"status": "recorded", "value": COMMIT}
    assert L["config"]["value"] == {"model": "lstm", "seed": 42}
    assert L["feature_list"]["value"] == ["momentum_20d", "sue"]
    assert L["dataset_manifest"] == {"status": "recorded", "id": "dataset-2026-11-28", "sha256": SHA_B}
    assert len(L["data_snapshots"]["value"]) == 2
    assert L["gate_report"]["verdict"] == "PASS" and L["gate_report"]["gates_passed"] == 11
    assert L["gate_config"]["sha256"] == cfg.sha256
    assert L["gate_config"]["approval"]["value"]["approved_by"] == "test-reviewer"
    assert [m["event_type"] for m in L["promotions"]] == ["promotion"] and L["promotions"][0]["proposal_id"] == pid
    assert [p["proposal_id"] for p in L["proposals"]] == [pid] and L["proposals"][0]["status"] == "executed"
    assert L["approvals"] == [{"approved_by": OWNER.id, "approved_at": L["approvals"][0]["approved_at"],
                               "reason": "reviewed the gate report", "proposal_id": pid}]
    assert [e["status"] for e in L["edge_writes"]] == ["ok"]
    assert [r["report_id"] for r in L["monitoring_reports"]] == [rep["report_id"]]
    json.dumps(L)                                             # one plain JSON document


def test_past_version_and_missing_references_are_explicit(db, cfg):
    register(db, cfg, "v1")                                   # no dataset manifest was recorded
    register(db, cfg, "v2")
    registry.promote(db, version_id="v1", actor="test-reviewer", trigger="cli", gate_config=cfg)
    registry.promote(db, version_id="v2", actor="test-reviewer", trigger="cli", gate_config=cfg)
    L = lineage.lineage(db, version_id="v1")
    assert L["is_live"] is False
    assert L["dataset_manifest"] == {"status": "not_recorded"}     # stated, not guessed
    assert L["proposals"] == [] and L["approvals"] == [] and L["monitoring_reports"] == []
    assert L["promotions"][0]["proposal_id"] is None
    with pytest.raises(registry.VersionNotFound):
        lineage.lineage(db, version_id="v-unknown")
    with pytest.raises(registry.VersionNotFound):
        lineage.lineage(db, model_name="lstm_h1")


def test_a_dataset_manifest_entry_must_carry_its_hash(db, cfg):
    with pytest.raises(registry.InvalidVersionRecord, match="dataset_manifest"):
        register(db, cfg, "v1", data_snapshots=[{"id": "m1", "kind": "dataset_manifest"}])
    with pytest.raises(registry.InvalidVersionRecord, match="dataset_manifest"):
        register(db, cfg, "v1", data_snapshots=[{"id": "m1", "kind": "dataset_manifest", "sha256": "abc"}])


def test_lineage_cli_and_api_route(db, cfg, Session, monkeypatch, capsys):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import auth, mlops
    from app.db.database import get_db
    from ml.governance import __main__ as cli
    from ml.governance import config as gconfig
    monkeypatch.setattr(cli, "_session", lambda: Session())
    monkeypatch.setattr(gconfig, "load_config", lambda *a, **k: cfg)
    register(db, cfg, "v1")
    registry.promote(db, version_id="v1", actor="test-reviewer", trigger="cli", gate_config=cfg)

    assert cli.main(["lineage", "--model", MODEL]) == 0
    assert json.loads(capsys.readouterr().out)["version_id"] == "v1"
    assert cli.main(["lineage", "--version-id", "v-nope"]) == 2

    app = FastAPI()
    app.include_router(mlops.governance_router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: Session()
    app.dependency_overrides[auth.require_auth] = lambda: object()
    app.dependency_overrides[auth.require_admin] = lambda: object()
    c = TestClient(app)
    assert c.get("/api/v1/mlops/governance/lineage", params={"model": MODEL}).json()["version_id"] == "v1"
    assert c.get("/api/v1/mlops/governance/lineage", params={"version_id": "v1"}).json()["is_live"] is True
    assert c.get("/api/v1/mlops/governance/lineage", params={"version_id": "nope"}).status_code == 404
    assert c.get("/api/v1/mlops/governance/lineage").status_code == 400
