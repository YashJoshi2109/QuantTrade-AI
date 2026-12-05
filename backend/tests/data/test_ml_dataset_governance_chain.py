"""The chain from built datasets to governance gates G02 / G03 and to lineage.

Nothing here is a hand-written evidence dict: every bundle is produced by
``ml.pit_dataset.integrity.gate_evidence`` from a dataset built by
``ml.pit_dataset.adapter.build_dataset`` over a pinned snapshot of the invented
``ml_dataset_fixture`` world, and evaluated by the real ``ml.governance.gates``
under the repository's gate config (not approved, not edited: evaluation needs
no approval and registration never promotes).

G02 needs a placebo IC, which is measured on a model's predictions. A dataset
has none, so a dataset alone leaves G02 ``not_evaluated`` and says why. Where a
test needs G02 to run on the dataset's timing audit, it merges a placebo value
as a caller with predictions would; that value is a stand-in and is named as
such, the timing counts always come from the built dataset.
"""
from __future__ import annotations

import ast
import subprocess
import sys
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

import ml_dataset_fixture as fx
from ml.governance import adapters as gov
from ml.governance import gates
from ml.pit_dataset.adapter import build_dataset
from ml.pit_dataset.integrity import (PLACEBO_IC_ABSENT, evaluate_dataset_integrity, gate_evidence,
                                      timing_audit_rows)
from ml.pit_dataset.manifest import LINEAGE_ID_PREFIX, DatasetManifestStore

D = date
BACKEND = Path(__file__).resolve().parents[2]
CLEAN_NAMES = ("DIVI", "PLAIN", "HALT", "FAIL", "LATE")
DATES = [D(2024, 5, 13), D(2024, 5, 17), D(2024, 5, 20), D(2024, 5, 22), D(2024, 5, 23)]
G02, G03 = "G02_leakage_prevention", "G03_survivorship_bias_control"
CALLER_PLACEBO = {"leakage": {"placebo_ic": 0.0}}     # stand-in for a caller's measured placebo IC


def build(md, dates=DATES, **kw):
    return build_dataset(md, dates, config=fx.CONFIG, git_commit=fx.GIT_COMMIT, git_dirty=False, **kw)


@pytest.fixture(scope="module")
def env():
    session, engine = fx.make_session()
    world = fx.build_world(session)
    md = fx.service(session, world, CLEAN_NAMES)
    survivors = fx.service(session, world, ("DIVI", "PLAIN", "HALT"))
    e = SimpleNamespace(session=session, world=world, md=md, ds=build(md), survivors=survivors,
                        survivors_ds=build(survivors))
    yield e
    session.close()
    engine.dispose()


def gate(report: dict, gate_id: str) -> dict:
    return next(g for g in report["gates"] if g["id"] == gate_id)


# ---------------------------------------------------------------------------
# G02 / G03 from built datasets
# ---------------------------------------------------------------------------

def test_g03_passes_on_a_universe_that_holds_a_member_that_later_delisted(env):
    bundle = gate_evidence(env.ds, env.md)
    u = bundle["universe"]
    assert (u["point_in_time"], u["n_delisted"]) == (True, 1)
    assert u["n_securities"] == 5 and u["n_targeted"] == 5 and u["status_as_of"] == "2024-07-02"
    assert u["membership_dates"] == [d.isoformat() for d in DATES]
    assert u["status_counts"]["delisted"] == 1 and u["status_counts"]["active"] == 4
    report = gates.evaluate(bundle)
    assert gate(report, G03)["status"] == "pass"
    assert gate(report, G03)["evidence"]["source"].startswith("ml.pit_dataset:pit_identified_tradable@")
    # The integrity gate reads the same bundle.
    integrity = evaluate_dataset_integrity(env.ds, env.ds.manifest, env.md)
    assert integrity.check("survivorship").status == "pass"
    assert integrity.evidence["universe"] == u


def test_g03_fails_on_a_survivor_only_universe_and_on_rows_outside_the_universe(env):
    survivors = gates.evaluate(gate_evidence(env.survivors_ds, env.survivors))
    g = gate(survivors, G03)
    assert g["status"] == "fail" and "survivor-biased" in g["reason"] and g["evidence"]["n_delisted"] == 0

    # A row whose security was not a member on its date (LATE on 05-13: not known yet).
    table, availability = env.ds.table.copy(), env.ds.availability.copy()
    table.loc[0, "security_id"] = availability.loc[0, "security_id"] = env.world.sid("LATE")
    tampered = replace(env.ds, table=table, availability=availability)
    bundle = gate_evidence(tampered, env.md)
    assert bundle["universe"]["point_in_time"] is False
    assert any("not universe members" in n for n in bundle["data_flags"]["notes"])
    g = gate(gates.evaluate(bundle), G03)
    assert g["status"] == "fail" and "not point-in-time" in g["reason"]


def test_g02_from_a_dataset_alone_is_not_evaluated_because_the_placebo_ic_is_explicitly_absent(env):
    bundle = gate_evidence(env.ds, env.md)
    leak = bundle["leakage"]
    assert "placebo_ic" not in leak and PLACEBO_IC_ABSENT in bundle["data_flags"]["notes"]
    assert leak["rows_checked"] == len(timing_audit_rows(env.ds, env.md)) >= len(env.ds.table)
    with_values = [f for f in env.ds.feature_names if env.ds.table[f].notna().any()]
    assert leak["features_checked"] == len(with_values) >= 10 and leak["feature_timing_violations"] == 0
    assert leak["label_timing_violations"] == 0
    g = gate(gates.evaluate(bundle), G02)
    assert g["status"] == "not_evaluated" and "placebo_ic" in g["reason"]


def test_g02_runs_on_the_dataset_timing_audit_once_a_caller_supplies_the_placebo_ic(env):
    passing = gates.evaluate(gov.merge(gate_evidence(env.ds, env.md), CALLER_PLACEBO))
    g = gate(passing, G02)
    assert g["status"] == "pass"
    assert (g["evidence"]["feature_timing_violations"], g["evidence"]["label_timing_violations"]) == (0, 0)

    # A feature that became known after the close of its signal date ...
    late = env.ds.availability.copy()
    late.loc[0, "momentum_20d"] = "2024-05-14T20:00:00+00:00"
    # ... and a label whose window starts at the signal close.
    early = env.ds.table.copy()
    early.loc[1, "entry_session"] = early.loc[1, "signal_date"]
    tampered = replace(env.ds, table=early, availability=late)
    g = gate(gates.evaluate(gov.merge(gate_evidence(tampered, env.md), CALLER_PLACEBO)), G02)
    assert g["status"] == "fail"
    assert (g["evidence"]["feature_timing_violations"], g["evidence"]["label_timing_violations"]) == (1, 1)


# ---------------------------------------------------------------------------
# The manifest in lineage (the real ml.governance.registry / lineage)
# ---------------------------------------------------------------------------

@pytest.fixture
def gov_db(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base
    from app.models.ml_governance import ML_GOVERNANCE_TABLES, install_governance_guards
    from app.models.ml_training import ModelVersion, TrainingRun

    eng = create_engine(f"sqlite:///{tmp_path}/gov.db")
    Base.metadata.create_all(bind=eng, tables=[m.__table__ for m in ML_GOVERNANCE_TABLES]
                             + [TrainingRun.__table__, ModelVersion.__table__])
    install_governance_guards(eng)
    s = sessionmaker(bind=eng, autoflush=False)()
    yield s
    s.close()
    eng.dispose()


def test_the_manifest_is_a_lineage_entry_the_governance_registry_accepts(env, gov_db):
    from ml.governance import lineage, registry

    manifest = env.ds.manifest
    entry = manifest.lineage_entry()
    assert entry == {"id": LINEAGE_ID_PREFIX + manifest.manifest_hash, "kind": registry.DATASET_MANIFEST_KIND,
                     "sha256": manifest.manifest_hash}
    # The stored manifest gives the same entry.
    store = DatasetManifestStore(env.session)
    store.save(manifest)
    assert store.load(manifest.manifest_hash).lineage_entry() == entry

    common = dict(model_name="pit_dataset_test", artifact_uri="s3://test-bucket/models/v1.bin",
                  artifact_sha256="a" * 64, code_commit=fx.GIT_COMMIT, config={"model": "none"},
                  feature_list=list(env.ds.feature_names), actor="test", trigger="test")
    assert registry.validate_version_fields(version_id="v1", data_snapshots=[entry],
                                            **{k: common[k] for k in ("model_name", "artifact_uri",
                                                                      "artifact_sha256", "code_commit", "config",
                                                                      "feature_list")}) == []
    rec = registry.register_version(gov_db, version_id="v1", data_snapshots=[entry],
                                    gate_inputs=gate_evidence(env.ds, env.md), **common)
    gov_db.commit()
    assert rec.gate_verdict == "FAIL"                  # registration never promotes; most gates have no input
    L = lineage.lineage(gov_db, version_id="v1")
    assert L["dataset_manifest"] == {"status": "recorded", "id": entry["id"], "sha256": manifest.manifest_hash}
    assert L["record_intact"] is True
    assert L["gate_report"]["gates"][G03] == "pass" and L["gate_report"]["gates"][G02] == "not_evaluated"

    with pytest.raises(registry.InvalidVersionRecord, match="dataset_manifest"):
        registry.register_version(gov_db, version_id="v2", data_snapshots=[dict(entry, sha256=entry["sha256"][:12])],
                                  gate_inputs=None, **common)


# ---------------------------------------------------------------------------
# Import boundaries
# ---------------------------------------------------------------------------

def _imports(path: Path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module


def test_the_web_app_never_imports_the_dataset_package():
    offenders = [f"{p.relative_to(BACKEND)}: {n}" for p in (BACKEND / "app").rglob("*.py") for n in _imports(p)
                 if n == "ml.pit_dataset" or n.startswith("ml.pit_dataset.")]
    offenders += [str(p.relative_to(BACKEND)) for p in (BACKEND / "app").rglob("*.py")
                  if "pit_dataset" in p.read_text(encoding="utf-8")]
    assert offenders == []
    init = (BACKEND / "app" / "models" / "__init__.py").read_text(encoding="utf-8")
    assert "pit_dataset" not in init and "ml_dataset_manifests" not in init


def test_the_dataset_package_starts_no_web_app_scheduler_or_network_client():
    code = ("import sys\nimport ml.pit_dataset.adapter, ml.pit_dataset.integrity, ml.pit_dataset.training, "
            "ml.pit_dataset.models\nprint('\\n'.join(sorted(sys.modules)))")
    out = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    loaded = set(out.stdout.split())
    # (``requests`` is loaded by ``app.config`` through the shared model base; nothing here calls it.)
    for heavy in ("app.main", "fastapi", "apscheduler", "redis", "httpx", "yfinance",
                  "app.services.alpaca_client", "ml.train", "torch"):
        assert heavy not in loaded, heavy
    for path in (BACKEND / "ml" / "pit_dataset").glob("*.py"):
        bad = [n for n in _imports(path) if n.split(".")[0] in ("requests", "httpx", "yfinance", "apscheduler")
               or n.startswith("app.api") or n.startswith("app.services")]
        assert bad == [], path.name


def test_the_manifest_table_exists_only_through_its_script():
    import importlib.util

    from sqlalchemy import create_engine, inspect

    loaded = subprocess.run([sys.executable, "-c", "import sys, app.models\nprint('\\n'.join(sys.modules))"],
                            cwd=BACKEND, capture_output=True, text=True, timeout=120)
    assert loaded.returncode == 0 and "ml.pit_dataset.models" not in loaded.stdout.split()
    spec = importlib.util.spec_from_file_location("create_ml_dataset_tables",
                                                  BACKEND / "scripts" / "create_ml_dataset_tables.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    engine = create_engine("sqlite://")
    script.migrate(bind=engine)
    script.migrate(bind=engine)
    assert set(inspect(engine).get_table_names()) == {"ml_dataset_manifests"}
    script.rollback(bind=engine)
    assert inspect(engine).get_table_names() == []
    engine.dispose()
