"""Boundaries of the sources-and-evidence modules: offline only, tables only through their
script, append-only rows, and a live Alpaca script that can reach the asset endpoint only."""
from __future__ import annotations

import ast
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
NEW_MODULES = ("data.security_master.cik_link", "data.security_master.terminal_evidence",
               "data.security_master.ticker_intervals", "data.security_master.vendor_asset",
               "data.security_master.halt_quality", "data.providers.identifiers.sec_form25",
               "data.providers.identifiers.sec_issuer_facts", "data.providers.identifiers.security_class",
               "data.providers.identifiers.alpaca_assets", "data.providers.identifiers.exchange_halts")


def _loaded_after(statement: str) -> set:
    code = f"import sys\n{statement}\nprint('\\n'.join(sorted(sys.modules)))"
    out = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return set(out.stdout.split())


def test_the_evidence_modules_start_no_web_app_and_no_scheduler():
    loaded = _loaded_after("import " + ", ".join(NEW_MODULES))
    for heavy in ("app.main", "fastapi", "apscheduler", "redis", "app.services.alpaca_client", "ml.governance",
                  "ml.research_backtest", "requests"):
        assert heavy not in loaded, heavy


def test_the_web_app_never_reaches_the_evidence_modules():
    names = [m.rsplit(".", 1)[1] for m in NEW_MODULES] + ["pit_evidence"]
    offenders = []
    for p in (BACKEND / "app").rglob("*.py"):
        if p.name == "pit_evidence.py":
            continue
        text = p.read_text(encoding="utf-8")
        offenders += [f"{p.relative_to(BACKEND)}: {n}" for n in names if f".{n}" in text]
    assert offenders == []
    assert "pit_evidence" not in (BACKEND / "app" / "models" / "__init__.py").read_text(encoding="utf-8")
    assert "app.models.pit_evidence" not in _loaded_after("import app.models")


def test_the_evidence_tables_exist_only_through_their_idempotent_script():
    import importlib.util

    from sqlalchemy import create_engine, inspect

    from app.models.pit_evidence import PIT_EVIDENCE_TABLES
    from app.models.security_master import SECURITY_MASTER_TABLES

    spec = importlib.util.spec_from_file_location("create_pit_evidence_tables",
                                                  BACKEND / "scripts" / "create_pit_evidence_tables.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    engine = create_engine("sqlite://")
    for model in SECURITY_MASTER_TABLES:
        model.__table__.create(bind=engine)
    master = set(inspect(engine).get_table_names())
    script.migrate(bind=engine)
    script.migrate(bind=engine)
    names = {m.__tablename__ for m in PIT_EVIDENCE_TABLES}
    assert set(inspect(engine).get_table_names()) == master | names and all(n.startswith("pit_") for n in names)
    script.rollback(bind=engine)
    assert set(inspect(engine).get_table_names()) == master
    engine.dispose()


def test_terminal_evidence_rows_are_append_only(ev_session):
    from app.models.pit_evidence import TerminalEvidenceRow
    from app.models.security_master import ImmutableRecordError
    from data.security_master.status import HistoryStatus, TerminalReturnBasis
    from data.security_master.terminal_evidence import TerminalEvidence, TerminalEvidenceStore, Verification

    sid = make_security(ev_session, "99000910")
    ev = TerminalEvidence(sid, "manual:reviewer", TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE,
                          HistoryStatus.ACQUIRED_MERGED, Verification.MANUAL, date(2024, 4, 1), value_per_share=3.0)
    store = TerminalEvidenceStore(ev_session)
    assert store.record(ev) and not store.record(ev)
    ev_session.commit()
    row = ev_session.query(TerminalEvidenceRow).one()
    row.value_per_share = 4.0
    with pytest.raises(ImmutableRecordError):
        ev_session.flush()
    ev_session.rollback()
    ev_session.delete(ev_session.query(TerminalEvidenceRow).one())
    with pytest.raises(ImmutableRecordError):
        ev_session.flush()
    ev_session.rollback()


def test_the_live_alpaca_script_reaches_the_asset_endpoint_only():
    src = (BACKEND / "scripts" / "alpaca_asset_check.py").read_text(encoding="utf-8")
    calls = {n.func.attr for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert "fetch" in calls and not calls & {"get", "post", "put", "patch", "delete", "get_pages", "_send"}
    for word in ("/v2/orders", "/v2/positions", "/v2/account", "submit_order"):
        assert word not in src
    provider_src = (BACKEND / "data" / "providers" / "identifiers" / "alpaca_assets.py").read_text(encoding="utf-8")
    assert "self.http.get_asset(" in provider_src and "self.http.get(" not in provider_src


from evidence_fakes import ev_session, make_security  # noqa: E402,F401  (fixture)
