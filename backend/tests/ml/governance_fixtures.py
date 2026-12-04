"""Fixtures shared by the serving / edge / proposal / monitoring / lineage
tests: a SQLite database with every governance table and the production
guards, an approved copy of the gate config, and helpers to register versions.

Import the fixtures by name into a test module. Identities used here are
obviously fake ("test-reviewer", "test-owner@example.invalid").
"""
from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.models.ml_governance import ML_GOVERNANCE_TABLES, MLProductionPointer, install_governance_guards
from app.models.ml_training import ModelVersion, TrainingRun
from governance_fakes import COMMIT, SHA_C, approved_config, passing_inputs
from ml.governance import proposals, registry

MODEL = "lstm_h7"
OWNER = proposals.human("test-owner@example.invalid")
BOT = proposals.automated("monitoring-job")


@pytest.fixture
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path}/gov.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng, tables=[m.__table__ for m in ML_GOVERNANCE_TABLES]
                             + [TrainingRun.__table__, ModelVersion.__table__])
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
    """The repo gate config with a recorded TEST approval (in tmp_path only)."""
    c, _, _ = approved_config(tmp_path)
    monkeypatch.setattr(registry, "load_config", lambda *a, **k: c)
    monkeypatch.setattr(proposals, "load_config", lambda *a, **k: c)
    return c


def failing_inputs() -> dict:
    i = passing_inputs()
    i["universe"]["n_delisted"] = 0
    return i


def artifact_bytes(version_id: str) -> bytes:
    return f"fake-model-artifact:{version_id}".encode()


def register(db, cfg, version_id, *, inputs=None, model=MODEL, content: bytes | None = None, **over):
    """Register a version whose artifact is ``<version_id>.pt`` with the
    sha256 of ``artifact_bytes(version_id)`` (or of ``content``)."""
    body = artifact_bytes(version_id) if content is None else content
    kw = dict(model_name=model, version_id=version_id, artifact_uri=f"s3://test-bucket/models/{version_id}.pt",
              artifact_sha256=hashlib.sha256(body).hexdigest(), code_commit=COMMIT,
              data_snapshots=[{"id": "panel-20261128", "sha256": SHA_C, "kind": "pit_panel"}],
              config={"model": "lstm", "seed": 42}, feature_list=["momentum_20d", "sue"],
              gate_inputs=passing_inputs() if inputs is None else inputs, actor="ci-bot", trigger="workflow",
              gate_config=cfg)
    kw.update(over)
    return registry.register_version(db, **kw)


def pointer(Session, model=MODEL):
    s = Session()
    try:
        p = s.get(MLProductionPointer, model)
        return (p.version_id, p.revision) if p else None
    finally:
        s.close()


def events(db, model=MODEL):
    return [e["event_type"] for e in reversed(registry.audit_entries(db, model_name=model, limit=500))]
