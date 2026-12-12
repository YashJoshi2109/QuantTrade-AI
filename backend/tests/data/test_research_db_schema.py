"""``create_research_schema``: every research table set, in dependency order, idempotent;
dry run and status; the registry's consistency rules; the web app's boundary. SQLite only."""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect

from data.research_db.registry import TABLE_SETS, TableSet, TableSetError, research_table_names, resolve
from data.research_db.schema import create_research_schema, format_status, schema_status

BACKEND = Path(__file__).resolve().parents[2]
ORDER = ["security_master", "security_lifecycle", "pit_data", "pit_evidence", "pit_sector", "dataset_manifests",
         "backfill"]


@pytest.fixture
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path}/research.db")
    yield eng
    eng.dispose()


def _all_models():
    return [m for rs in resolve() for m in rs.models]


def test_the_registered_sets_are_in_dependency_order_and_include_the_pit_tables():
    order = [rs.name for rs in resolve()]
    assert order == ORDER
    names = research_table_names()
    assert {"security_master", "security_raw_price_bars", "security_corporate_actions",
            "security_alias_transitions", "pit_coverage_intervals", "pit_snapshots",
            "pit_cik_security_links", "pit_terminal_evidence", "ml_dataset_manifests",
            "pit_issuer_sic_observations", "pit_security_sic_history",
            "research_backfill_units", "research_backfill_attempts", "research_backfill_control"} <= set(names)
    assert len(names) == len(set(names))


def test_create_makes_every_table_and_index_and_a_second_run_changes_nothing(engine):
    lines = []
    first = create_research_schema(engine, production="", out=lines.append)
    have = set(inspect(engine).get_table_names())
    assert set(research_table_names()) == have
    assert first.order == ORDER
    for m in _all_models():
        got = {ix["name"] for ix in inspect(engine).get_indexes(m.__tablename__)}
        assert {ix.name for ix in m.__table__.indexes} <= got, m.__tablename__
    second = create_research_schema(engine, production="", out=lambda _l: None)
    assert second.created == [] and set(second.existing) == have and second.indexes_created == []


def test_dry_run_creates_nothing_and_names_only_database_and_host(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path}/r.db")
    lines = []
    report = create_research_schema(eng, dry_run=True, production="", out=lines.append)
    assert inspect(eng).get_table_names() == []
    assert set(report.created) == set(research_table_names())
    assert lines[0].startswith("research schema DRY RUN (nothing is created): sqlite database ")
    assert all("would create" in ln for ln in lines[1:])
    eng.dispose()


def test_status_lists_every_table_with_row_counts_and_names_the_missing(engine):
    create_research_schema(engine, production="", out=lambda _l: None)
    with engine.begin() as c:
        c.exec_driver_sql("INSERT INTO research_backfill_control(key, value, updated_at) "
                          "VALUES ('pause', '0', '2026-12-04 00:00:00')")
    st = schema_status(engine, production="")
    rows = {t["table"]: t for t in st["tables"]}
    assert rows["research_backfill_control"]["rows"] == 1 and rows["security_master"]["rows"] == 0
    assert all(t["exists"] and t["rows_basis"] == "exact" for t in st["tables"]) and st["missing"] == []
    text = format_status(st)
    assert "research_backfill_control" in text and "missing tables" not in text
    with engine.begin() as c:
        c.exec_driver_sql("DROP TABLE research_backfill_attempts")
    st = schema_status(engine, production="")
    assert st["missing"] == ["research_backfill_attempts"]
    assert "python -m data.research_db create" in format_status(st)


def test_create_and_status_refuse_the_production_database(tmp_path):
    from data.research_db.guard import CrossDatabaseError

    url = f"sqlite:///{tmp_path}/prod.db"
    eng = create_engine(url)
    with pytest.raises(CrossDatabaseError):
        create_research_schema(eng, production=url, out=lambda _l: None)
    with pytest.raises(CrossDatabaseError):
        schema_status(eng, production=url)
    assert inspect(eng).get_table_names() == []
    eng.dispose()


def test_the_registry_refuses_unknown_dependencies_cycles_and_duplicate_tables():
    with pytest.raises(TableSetError, match="unknown set"):
        resolve([TableSet("a", "app.models.pit_data:PIT_DATA_TABLES", depends_on=("nope",))])
    with pytest.raises(TableSetError, match="cycle"):
        resolve([TableSet("a", "app.models.pit_data:PIT_DATA_TABLES", depends_on=("b",)),
                 TableSet("b", "app.models.security_master:SECURITY_MASTER_TABLES", depends_on=("a",))])
    with pytest.raises(TableSetError, match="in both"):
        resolve([TableSet("a", "app.models.pit_data:PIT_DATA_TABLES"),
                 TableSet("b", "app.models.pit_data:PIT_DATA_TABLES")])
    with pytest.raises(TableSetError, match="registered twice"):
        resolve([TableSet("a", "app.models.pit_data:PIT_DATA_TABLES")] * 2)


def test_a_later_set_joins_with_one_line_and_an_optional_set_not_yet_merged_is_skipped(engine):
    later = TABLE_SETS + (TableSet("later_set", "ml.not_merged_yet.models:TABLES",
                                   depends_on=("security_master",), optional=True),)
    report = create_research_schema(engine, production="", table_sets=later, out=lambda _l: None)
    assert report.skipped_sets == {"later_set": "module ml.not_merged_yet.models is not in this checkout"}
    with pytest.raises(TableSetError, match="cannot import"):
        resolve(TABLE_SETS + (TableSet("x", "ml.not_merged_yet.models:TABLES"),))


# ---------------------------------------------------------------------------
# The web application never reaches the research database
# ---------------------------------------------------------------------------

def _imports(path: Path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module


def test_the_web_app_never_imports_the_research_session_factory_or_the_backfill():
    offenders = []
    for path in (BACKEND / "app").rglob("*.py"):
        src = path.read_text(encoding="utf-8")
        for name in _imports(path):
            if name.startswith("data.research_db") or name.startswith("data.backfill"):
                offenders.append(f"{path.relative_to(BACKEND)}: {name}")
        if "research_db" in src or "RESEARCH_DATABASE_URL" in src or "data.backfill" in src:
            offenders.append(f"{path.relative_to(BACKEND)}: mentions the research database")
    assert offenders == []


def test_research_models_are_not_registered_with_the_app_and_use_their_own_base():
    from app.db.database import Base
    from data.backfill.models import BACKFILL_TABLES, ResearchBase

    init = (BACKEND / "app" / "models" / "__init__.py").read_text(encoding="utf-8")
    for word in ("security_master", "security_lifecycle", "pit_data", "pit_evidence", "pit_dataset",
                 "ml_dataset_manifests", "backfill", "research"):
        assert word not in init, word
    assert ResearchBase is not Base
    assert not any(m.__tablename__ in Base.metadata.tables for m in BACKFILL_TABLES)


def test_importing_the_app_models_loads_no_research_module():
    code = "import sys, app.models\nprint('\\n'.join(sorted(sys.modules)))"
    out = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    loaded = set(out.stdout.split())
    for mod in ("data.research_db", "data.research_db.session", "data.backfill", "data.backfill.models",
                "app.models.security_master", "app.models.pit_data", "app.models.security_lifecycle",
                "app.models.pit_evidence", "app.models.pit_sector", "ml.pit_dataset.models"):
        assert mod not in loaded, mod


def test_the_research_package_imports_nothing_until_a_submodule_is_asked_for():
    code = "import sys, data.research_db, data.backfill\nprint('\\n'.join(sorted(sys.modules)))"
    out = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=120)
    loaded = set(out.stdout.split())
    assert "sqlalchemy" not in loaded and "app.config" not in loaded and "pandas" not in loaded


def test_the_evidence_and_dataset_manifest_sets_are_created_after_what_they_depend_on():
    order = [rs.name for rs in resolve()]
    assert order.index("pit_evidence") > order.index("security_master")
    assert order.index("dataset_manifests") > order.index("pit_data")
    by_set = {rs.name: set(rs.table_names) for rs in resolve()}
    assert by_set["pit_evidence"] == {"pit_cik_security_links", "pit_terminal_evidence"}
    assert order.index("pit_sector") > order.index("security_master")
    assert by_set["pit_sector"] == {"pit_issuer_sic_observations", "pit_security_sic_history"}
    assert by_set["dataset_manifests"] == {"ml_dataset_manifests"}


def test_the_research_session_reads_and_writes_the_evidence_and_manifest_tables(tmp_path):
    from app.models.pit_evidence import CikSecurityLink
    from data.research_db.session import ResearchSessionFactory
    from ml.pit_dataset.models import DatasetManifestRecord

    eng = create_engine(f"sqlite:///{tmp_path}/r.db")
    create_research_schema(eng, production="", out=lambda _l: None)
    s = ResearchSessionFactory(eng)()
    assert s.query(CikSecurityLink).count() == 0 and s.query(DatasetManifestRecord).count() == 0
    st = {t["table"]: t for t in schema_status(eng, production="")["tables"]}
    assert st["pit_terminal_evidence"]["exists"] and st["ml_dataset_manifests"]["rows"] == 0
    s.close()
    eng.dispose()
