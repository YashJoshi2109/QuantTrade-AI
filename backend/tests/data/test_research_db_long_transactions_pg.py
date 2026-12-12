"""No transaction stays open across a long compute step on a real PostgreSQL.

The research role has ``idle_in_transaction_session_timeout = 60s`` (scripts/sql/research_db_provision.sql,
data/research_db/config.py). Zone 07 trains many models between its reads, and zone 06 builds a dataset
for hours on full data: a read transaction left open across that work is ended by the server and the
next query fails with "terminating connection due to idle-in-transaction timeout".

These tests use a throwaway database and role on a LOCAL PostgreSQL with a 1 s idle timeout and a
compute step that sleeps longer than that. They run only when ``QT_TEST_PG_ADMIN_URL`` names a
superuser URL of such a server (for example postgresql+psycopg://postgres@127.0.0.1:55439/postgres);
otherwise they are skipped. Never point it at a shared or production server.
"""
from __future__ import annotations

import os
import time
import uuid
from datetime import date

import pytest

ADMIN_URL = os.getenv("QT_TEST_PG_ADMIN_URL", "")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="QT_TEST_PG_ADMIN_URL is not set (local PostgreSQL only)")

IDLE_TIMEOUT_MS = 1000
SLEEP_S = 2.5


@pytest.fixture
def pg_url():
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    suffix = uuid.uuid4().hex[:8]
    db, role = f"qt_longtx_{suffix}", f"qt_longtx_rw_{suffix}"
    admin = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD 'x'"))
        # the same kind of role-level timeouts as research_db_provision.sql, with a short idle timeout
        c.execute(text(f"ALTER ROLE {role} SET statement_timeout = '30s'"))
        c.execute(text(f"ALTER ROLE {role} SET idle_in_transaction_session_timeout = '{IDLE_TIMEOUT_MS}ms'"))
        c.execute(text(f"CREATE DATABASE {db} OWNER {role}"))
    url = make_url(ADMIN_URL).set(username=role, password="x", database=db)
    try:
        yield url.render_as_string(hide_password=False)
    finally:
        with admin.connect() as c:
            c.execute(text(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{db}'"))
            c.execute(text(f"DROP DATABASE IF EXISTS {db}"))
            c.execute(text(f"DROP ROLE IF EXISTS {role}"))
        admin.dispose()


@pytest.fixture
def world(pg_url):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import ml_dataset_fixture as fx
    from data.research_db.schema import create_research_schema

    engine = create_engine(pg_url)
    create_research_schema(engine, production="", out=lambda _l: None)
    s = sessionmaker(bind=engine)()
    w = fx.build_world(s)
    s.commit()
    s.close()
    yield engine, w
    engine.dispose()


def slow(fn):
    calls = []

    def wrapper(*a, **k):
        if not calls:                    # once is enough to outlive the idle timeout
            time.sleep(SLEEP_S)
        calls.append(1)
        return fn(*a, **k)
    return wrapper, calls


def test_the_server_really_ends_a_session_left_idle_in_a_transaction(world):
    """The control: without the fix's pattern the timeout does fire on this server."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.orm import Session

    engine, _ = world
    s = Session(bind=engine)
    s.execute(text("SELECT 1"))
    time.sleep(SLEEP_S)
    with pytest.raises(DBAPIError, match="idle-in-transaction"):
        s.execute(text("SELECT 1"))
    s.close()


def test_zone07_trains_with_no_transaction_open(world, monkeypatch, tmp_path):
    from sqlalchemy.orm import sessionmaker

    import ml_dataset_fixture as fx
    from ml.pit_dataset.adapter import build_dataset
    from ml.pit_dataset.manifest import DatasetManifestStore
    from ml.research_eval import pipeline
    from test_ml_research_eval import CONFIG, END, NAMES, START

    engine, w = world
    s = sessionmaker(bind=engine)()
    md = fx.service(s, w, NAMES)
    ds = build_dataset(md, fx.CAL.sessions(START, END), config=fx.CONFIG, git_commit=fx.GIT_COMMIT, git_dirty=False)
    DatasetManifestStore(s).save(ds.manifest)
    s.commit()
    s.close()

    wrapped, calls = slow(pipeline.walk_forward)
    monkeypatch.setattr(pipeline, "walk_forward", wrapped)
    s = sessionmaker(bind=engine)()           # an ordinary session, as the CLI and ci_gate open it
    result = pipeline.evaluate_stored_dataset(s, ds.manifest.manifest_hash, config=CONFIG)
    s.close()
    assert calls and result.report["gates"]


def test_pit_dataset_build_holds_no_transaction_while_it_builds(world, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import ml_dataset_fixture as fx
    from ml.pit_dataset import adapter
    from ml.pit_dataset.__main__ import build
    from ml.pit_dataset.manifest import DatasetManifestStore

    engine, _ = world
    wrapped, calls = slow(adapter.build_dataset)
    monkeypatch.setattr(adapter, "build_dataset", wrapped)
    s = sessionmaker(bind=engine)()
    out = build(s, knowledge_date=None, start=date(2024, 5, 13), end=date(2024, 5, 24), every=1,
                price_source=fx.SOURCE, config_path=None, universe_name="fixture", save=True,
                progress=lambda _m: None)
    s.close()
    assert calls and out["rows"] > 0 and out["stored"] is True
    s = sessionmaker(bind=engine)()
    assert DatasetManifestStore(s).load(out["manifest_hash"]).manifest_hash == out["manifest_hash"]
    s.close()
