"""The research database is never the production database. No server, no network.

Each refusal of ``data.research_db`` has a test here:

* the URL comparison (host, port, database name after normalisation)
* the settings: no fallback to DATABASE_URL, SQLite only when asked for, no in-memory file
* the engine factory refuses the production database and the production login
* the connected database must not hold production tables (alias / tunnel case)
* the research session refuses non-research tables
* every research store refuses a session bound to the production database
* every research create script refuses the production database
* the PostgreSQL connection settings (pool, timeouts, application name), as pure functions
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, inspect, select, text
from sqlalchemy.orm import sessionmaker

from data.research_db import guard
from data.research_db.config import ResearchDatabaseConfigError, load_settings, production_url
from data.research_db.guard import CrossDatabaseError
from data.research_db.identity import identity_of, same_database, same_server
from data.research_db.session import (ResearchSessionFactory, build_engine, check_settings, engine_kwargs,
                                      postgres_connect_args)

BACKEND = Path(__file__).resolve().parents[2]
PG_PROD = "postgresql://app:prodpw@db.example.internal:5432/quanttrade"
PG_RESEARCH = "postgresql://research:respw@db.example.internal:5432/quanttrade_research"


# ---------------------------------------------------------------------------
# Identity of a URL
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("other", [
    "postgresql+psycopg://other:pw2@DB.Example.Internal.:5432/quanttrade?sslmode=require",
    "postgres://app:prodpw@db.example.internal/quanttrade",                     # default port, old scheme
    "postgresql+psycopg2://x@db.example.internal:5432/quanttrade",
    "postgresql://app:pw@/quanttrade?host=db.example.internal&port=5432",         # libpq query form
])
def test_the_same_database_is_recognised_whatever_the_user_driver_case_or_form(other):
    assert same_database(PG_PROD, other)


@pytest.mark.parametrize("other", [
    PG_RESEARCH,                                                   # other database on the same server
    "postgresql://app:prodpw@db.example.internal:5433/quanttrade",  # other port
    "postgresql://app:prodpw@db2.example.internal:5432/quanttrade",  # other host
])
def test_a_different_database_is_not_the_same(other):
    assert not same_database(PG_PROD, other)


def test_loopback_names_are_one_host_and_the_same_server_check_ignores_the_database():
    assert same_database("postgresql://a@localhost/x", "postgresql://b@127.0.0.1:5432/x")
    assert same_server(PG_PROD, PG_RESEARCH) and not same_database(PG_PROD, PG_RESEARCH)


def test_sqlite_identity_is_the_resolved_file_and_memory_is_never_equal(tmp_path):
    f = tmp_path / "a.db"
    assert same_database(f"sqlite:///{f}", f"sqlite:///{tmp_path}/./a.db")
    assert not same_database("sqlite://", "sqlite://")


def test_an_unparseable_url_does_not_echo_its_text():
    with pytest.raises(ValueError) as e:
        identity_of("not a url with secretpw")
    assert "secretpw" not in str(e.value)


def test_a_label_carries_database_and_host_never_the_credentials():
    label = identity_of(PG_RESEARCH).label()
    assert "quanttrade_research" in label and "db.example.internal" in label
    assert "respw" not in label and "research:" not in label


# ---------------------------------------------------------------------------
# Settings: fail closed
# ---------------------------------------------------------------------------

def test_no_research_url_is_an_error_and_there_is_no_fallback_to_database_url():
    with pytest.raises(ResearchDatabaseConfigError, match="no fallback to DATABASE_URL"):
        load_settings({"DATABASE_URL": PG_PROD})


def test_sqlite_only_when_explicitly_requested_and_never_in_memory(tmp_path):
    url = f"sqlite:///{tmp_path}/r.db"
    with pytest.raises(ResearchDatabaseConfigError, match="RESEARCH_DB_ALLOW_SQLITE"):
        load_settings({"RESEARCH_DATABASE_URL": url})
    assert load_settings({"RESEARCH_DATABASE_URL": url, "RESEARCH_DB_ALLOW_SQLITE": "1"}).identity.backend == "sqlite"
    with pytest.raises(ResearchDatabaseConfigError, match="in-memory"):
        load_settings({"RESEARCH_DATABASE_URL": "sqlite://", "RESEARCH_DB_ALLOW_SQLITE": "1"})


def test_other_backends_and_bad_numbers_are_refused_and_messages_hold_no_secret():
    with pytest.raises(ResearchDatabaseConfigError):
        load_settings({"RESEARCH_DATABASE_URL": "mysql://u:respw@h/db"})
    with pytest.raises(ResearchDatabaseConfigError, match="whole number") as e:
        load_settings({"RESEARCH_DATABASE_URL": PG_RESEARCH, "RESEARCH_DB_STATEMENT_TIMEOUT_MS": "30s"})
    assert "respw" not in str(e.value)
    with pytest.raises(ResearchDatabaseConfigError, match="outside"):
        load_settings({"RESEARCH_DATABASE_URL": PG_RESEARCH, "RESEARCH_DB_POOL_SIZE": "50"})


def test_settings_repr_and_describe_never_show_the_url_or_user():
    s = load_settings({"RESEARCH_DATABASE_URL": PG_RESEARCH})
    shown = repr(s) + json.dumps(s.describe())
    assert "respw" not in shown and "research:" not in shown
    assert s.describe()["database"] == "quanttrade_research"


# ---------------------------------------------------------------------------
# Engine factory: never the production database, never the production login
# ---------------------------------------------------------------------------

def test_the_factory_refuses_the_production_database_before_an_engine_exists():
    s = load_settings({"RESEARCH_DATABASE_URL": PG_PROD.replace("app:prodpw", "research:respw")})
    with pytest.raises(CrossDatabaseError, match="both point at"):
        build_engine(s, production=PG_PROD)


def test_the_factory_refuses_the_production_login_on_the_same_server():
    s = load_settings({"RESEARCH_DATABASE_URL": "postgresql://app:prodpw@db.example.internal/quanttrade_research"})
    with pytest.raises(ResearchDatabaseConfigError, match="same user"):
        check_settings(s, PG_PROD)
    s = load_settings({"RESEARCH_DATABASE_URL": "postgresql://app:prodpw@db.example.internal/quanttrade_research",
                       "RESEARCH_DB_ALLOW_SHARED_ROLE": "1"})
    check_settings(s, PG_PROD)                         # local Postgres only, explicitly


def test_the_factory_refuses_a_sqlite_file_that_is_the_production_database(tmp_path):
    url = f"sqlite:///{tmp_path}/same.db"
    s = load_settings({"RESEARCH_DATABASE_URL": url, "RESEARCH_DB_ALLOW_SQLITE": "1"})
    with pytest.raises(CrossDatabaseError):
        build_engine(s, production=url)


def test_an_unparseable_production_url_is_a_refusal_not_a_pass():
    s = load_settings({"RESEARCH_DATABASE_URL": PG_RESEARCH})
    with pytest.raises(CrossDatabaseError, match="cannot be parsed"):
        check_settings(s, "::not a url::")


def _with_users_table(path: Path):
    eng = create_engine(f"sqlite:///{path}")
    Table("users", MetaData(), Column("id", Integer, primary_key=True)).create(eng)
    return eng


def test_a_database_holding_production_tables_is_refused_at_the_first_session(tmp_path):
    """The alias / tunnel case: the URL looks different, the content gives it away."""
    eng = _with_users_table(tmp_path / "alias.db")
    factory = ResearchSessionFactory(eng)
    with pytest.raises(CrossDatabaseError, match="contains production tables"):
        factory()
    eng.dispose()


def test_the_research_session_refuses_tables_that_are_not_research_tables(tmp_path):
    from app.models.security_master import Security

    eng = _with_users_table(tmp_path / "r.db")
    factory = ResearchSessionFactory(eng, verify=False)
    Security.__table__.create(eng)
    users = Table("users", MetaData(), Column("id", Integer, primary_key=True))
    s = factory()
    s.query(Security).count()                                     # a research table: allowed
    with pytest.raises(CrossDatabaseError, match="not a registered research table"):
        s.execute(select(users.c.id))
    s.close()

    from app.models.user import User

    s = factory()
    s.add(User(email="x@example.com", username="x", hashed_password="h"))
    with pytest.raises(CrossDatabaseError, match="refused to write"):
        s.flush()
    s.close()
    eng.dispose()


# ---------------------------------------------------------------------------
# Every research store refuses a session on the production database
# ---------------------------------------------------------------------------

def _stores():
    from data.backfill.plan import PlanStore
    from data.security_master.corporate_actions import CorporateActionStore
    from data.security_master.fingerprint import FingerprintStore
    from data.security_master.quality import QualityStore
    from data.security_master.raw_prices import RawPriceStore
    from data.security_master.registry import SecurityRegistry
    from data.security_master.snapshot import SnapshotStore
    from data.security_master.status import StatusStore
    from data.security_master.cik_link import CikLinkStore
    from data.security_master.terminal_evidence import TerminalEvidenceStore
    from data.security_master.halt_quality import apply_halts, record_listing_evidence
    from data.security_master.ticker_intervals import apply_ticker_intervals
    from data.security_master.vendor_asset import attach_asset_observation
    from ml.pit_dataset.manifest import DatasetManifestStore

    return [RawPriceStore, SecurityRegistry, CorporateActionStore, FingerprintStore, StatusStore, QualityStore,
            SnapshotStore, lambda s: PlanStore(s, "default"), CikLinkStore, TerminalEvidenceStore,
            DatasetManifestStore, lambda s: apply_halts(s, []), lambda s: record_listing_evidence(s, []),
            lambda s: apply_ticker_intervals(s, None), lambda s: attach_asset_observation(s, None)]


@pytest.mark.parametrize("make", _stores())
def test_every_research_store_refuses_a_session_on_the_production_database(make, tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path}/prod.db"
    monkeypatch.setenv("DATABASE_URL", url)
    eng = create_engine(url)
    s = sessionmaker(bind=eng)()
    with pytest.raises(CrossDatabaseError, match="production database"):
        make(s)
    s.close()
    other = create_engine(f"sqlite:///{tmp_path}/research.db")
    s = sessionmaker(bind=other)()
    try:
        make(s)                                               # a different database: the guard lets it pass
    except CrossDatabaseError:
        raise
    except Exception:  # noqa: BLE001 - a write function given a placeholder argument fails after the guard
        pass
    s.close()
    eng.dispose()
    other.dispose()


def test_production_url_reads_only_the_given_mapping():
    assert production_url({"DATABASE_URL": f" {PG_PROD} "}) == PG_PROD
    assert production_url({}) == ""


# ---------------------------------------------------------------------------
# Every research create script refuses the production database
# ---------------------------------------------------------------------------

SCRIPTS = ["create_security_master_tables", "create_security_lifecycle_tables", "create_pit_data_tables",
           "create_pit_evidence_tables", "create_ml_dataset_tables"]


def _script(name):
    spec = importlib.util.spec_from_file_location(name, BACKEND / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("name", SCRIPTS)
def test_each_create_script_refuses_the_production_database_by_url(name, tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path}/prod.db"
    monkeypatch.setenv("DATABASE_URL", url)
    eng = create_engine(url)
    with pytest.raises(CrossDatabaseError):
        _script(name).migrate(bind=eng)
    with pytest.raises(CrossDatabaseError):
        _script(name).rollback(bind=eng)
    assert inspect(eng).get_table_names() == []
    eng.dispose()


@pytest.mark.parametrize("name", SCRIPTS)
def test_each_create_script_refuses_a_database_holding_production_tables(name, tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr("data.research_db.config.production_url", lambda env=None: "")
    monkeypatch.setattr("data.research_db.schema.production_url", lambda env=None: "")
    eng = _with_users_table(tmp_path / "alias.db")
    with pytest.raises(CrossDatabaseError, match="production tables"):
        _script(name).migrate(bind=eng)
    assert inspect(eng).get_table_names() == ["users"]
    eng.dispose()


def _run(args, env_extra, cwd=BACKEND):
    # A clean environment: nothing another test left in os.environ may change the outcome.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "PYTHONPATH", "SYSTEMROOT", "TMPDIR") if k in os.environ}
    env.update({"APP_ENV": "test"}, **env_extra)
    return subprocess.run([sys.executable] + args, cwd=cwd, env=env, capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize("name", SCRIPTS)
def test_each_create_script_run_without_a_research_url_refuses_and_creates_nothing(name):
    out = _run([f"scripts/{name}.py"], {})
    assert out.returncode != 0
    assert "REFUSED" in out.stderr and "RESEARCH_DATABASE_URL is not set" in out.stderr


def test_a_create_script_run_against_the_production_url_refuses(tmp_path):
    url = f"sqlite:///{tmp_path}/prod.db"
    out = _run(["scripts/create_security_master_tables.py"],
               {"RESEARCH_DATABASE_URL": url, "RESEARCH_DB_ALLOW_SQLITE": "1", "DATABASE_URL": url})
    assert out.returncode != 0 and "REFUSED" in out.stderr and "both point at" in out.stderr
    assert not (tmp_path / "prod.db").exists() or inspect(create_engine(url)).get_table_names() == []


def test_the_research_cli_refuses_without_a_url_and_check_prints_no_credentials(tmp_path):
    out = _run(["-m", "data.research_db", "check"], {})
    assert out.returncode == 2 and "RESEARCH_DATABASE_URL is not set" in out.stderr
    out = _run(["-m", "data.research_db", "check"], {"RESEARCH_DATABASE_URL": PG_RESEARCH})
    assert out.returncode == 0, out.stderr
    info = json.loads(out.stdout[out.stdout.index("{"):])      # app.config may print its own warnings first
    assert info["database"] == "quanttrade_research" and "respw" not in out.stdout + out.stderr
    out = _run(["-m", "data.research_db", "check"],
               {"RESEARCH_DATABASE_URL": PG_PROD.replace("app:prodpw", "research:respw"), "DATABASE_URL": PG_PROD})
    assert out.returncode == 2 and "both point at" in out.stderr and "prodpw" not in out.stderr


# ---------------------------------------------------------------------------
# PostgreSQL connection settings (unit-tested; no server)
# ---------------------------------------------------------------------------

def test_postgres_engine_is_a_small_bounded_pool_with_server_side_timeouts_and_a_name():
    s = load_settings({"RESEARCH_DATABASE_URL": PG_RESEARCH})
    kw = engine_kwargs(s)
    assert (kw["pool_size"], kw["max_overflow"], kw["pool_pre_ping"], kw["hide_parameters"]) == (2, 0, True, True)
    ca = postgres_connect_args(s)
    assert ca["application_name"] == "quanttrade-research-worker" and ca["connect_timeout"] == 10
    assert ca["options"] == ("-c statement_timeout=30000 -c lock_timeout=5000 "
                             "-c idle_in_transaction_session_timeout=60000")
    assert s.url.startswith("postgresql+psycopg://")          # psycopg 3, as the app


def test_good_neighbour_settings_are_configurable_and_validated():
    s = load_settings({"RESEARCH_DATABASE_URL": PG_RESEARCH, "RESEARCH_DB_POOL_SIZE": "1",
                       "RESEARCH_DB_STATEMENT_TIMEOUT_MS": "15000", "RESEARCH_DB_LOCK_TIMEOUT_MS": "1000",
                       "RESEARCH_DB_APPLICATION_NAME": "qt-research-laptop"})
    assert engine_kwargs(s)["pool_size"] == 1
    assert "statement_timeout=15000" in postgres_connect_args(s)["options"]
    assert postgres_connect_args(s)["application_name"] == "qt-research-laptop"
    with pytest.raises(ResearchDatabaseConfigError):
        load_settings({"RESEARCH_DATABASE_URL": PG_RESEARCH, "RESEARCH_DB_APPLICATION_NAME": "bad name; drop"})


def test_a_managed_credential_comes_only_from_an_explicit_secret_id_never_from_endpoint_discovery():
    """The RDS endpoint lookup would find the MASTER secret: the research engine never does it."""
    from data.research_db import session as rs

    s = load_settings({"RESEARCH_DATABASE_URL": PG_RESEARCH})
    eng = type("E", (), {"dialect": type("D", (), {"name": "postgresql"})()})()
    assert rs._attach_credentials(eng, s, {}) is False         # no secret id: static, no AWS client built
    calls = []
    s = load_settings({"RESEARCH_DATABASE_URL": PG_RESEARCH,
                       "RESEARCH_DB_CREDENTIALS_SECRET_ID": "arn:aws:secretsmanager:us-east-1:000000000000:secret:x"})
    import app.db.credentials as cred

    seen = {}

    def fake_install(engine, provider):
        seen["host"], seen["secret"], seen["user"] = provider._host, provider._secret_id, provider._expected_user
        return True

    orig = cred.install_dynamic_credentials
    cred.install_dynamic_credentials = fake_install
    try:
        assert rs._attach_credentials(eng, s, {}, client_factory=lambda svc: calls.append(svc)) is True
    finally:
        cred.install_dynamic_credentials = orig
    assert seen == {"host": "", "secret": "arn:aws:secretsmanager:us-east-1:000000000000:secret:x",
                    "user": "research"}
    assert calls == []                                         # nothing fetched while building


def test_guard_text_statements_are_not_parsed_and_that_limit_is_documented():
    assert "text(" in guard.__doc__ and "not parsed" in guard.__doc__
    assert guard._statement_tables(text("SELECT 1")) == set()
