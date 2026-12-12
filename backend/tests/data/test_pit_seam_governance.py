"""Seams into the 11-gate framework (#235), real classes on both sides:

* research backtest (#233): the real ``BacktestReport.gate_payload()`` ->
  ``from_backtest_gate_payload`` -> ``gates.evaluate``
* security master (#234): real ``universe_as_of`` snapshots ->
  ``universe_from_snapshots`` -> ``gates.evaluate``

Plus the import boundaries of the modules that join the pieces.
"""
from __future__ import annotations

import ast
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import identifier_fakes as fk
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.registry import SecurityRegistry
from data.security_master.status import HistoryStatus, StatusEvidence, StatusStore, universe_as_of
from ml.governance import adapters as gov
from ml.governance import gates
from ml.research_backtest import (Bar, InMemoryBarSource, InMemoryEvidenceProvider, InMemoryStatusProvider,
                                  SecurityStatus, TradingCalendar, run_backtest)
from ml.research_backtest import terminal as bt

BACKEND = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 3)


def gate(report: dict, prefix: str) -> dict:
    return next(g for g in report["gates"] if g["id"].startswith(prefix))


# ---------------------------------------------------------------------------
# #233 -> #235: gate_payload() into the cost gate
# ---------------------------------------------------------------------------

def days(n: int):
    out, d = [], date(2024, 1, 2)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def backtest_payload(*, dead_status=None):
    """A real backtest: A rises steadily; B stops trading half way."""
    ds = days(40)
    bars = InMemoryBarSource({
        "A": {d: Bar(close=100.0 * 1.002 ** i * (1.0 + 0.001 * (i % 3)), open=100.0 * 1.002 ** i, volume=1e6)
              for i, d in enumerate(ds)},
        "B": {d: Bar(close=50.0, open=50.0, volume=1e6) for d in ds[:20]},
    })
    statuses = {"B": dead_status} if dead_status else {}
    report = run_backtest(signals={ds[0]: {"A": 0.6, "B": 0.3}}, bars=bars, calendar=TradingCalendar(ds),
                          status_provider=InMemoryStatusProvider(statuses),
                          evidence_provider=InMemoryEvidenceProvider({}))
    return report.gate_payload()


def test_the_real_gate_payload_feeds_the_cost_gate_field_for_field():
    payload = backtest_payload()
    bundle = gov.from_backtest_gate_payload(payload)
    cost = bundle["cost"]
    assert cost["execution"] == payload["base"]["execution_mode"] == "next_close"
    assert cost["base_cost_bps_per_side"] == payload["base"]["cost_bps_per_side"] == 10.0
    assert cost["net_cumulative_return"] == payload["base"]["net_total_return"]
    assert cost["net_sharpe"] == payload["base"]["net_sharpe"]
    assert cost["gross_cumulative_return"] == payload["base"]["gross_total_return"]
    by_bps = {r["cost_bps_per_side"]: r for r in payload["cost_sensitivity"]}
    assert cost["sensitivity"] == {
        k: {"net_cumulative_return": by_bps[float(k)]["net_total_return"], "net_sharpe": by_bps[float(k)]["net_sharpe"]}
        for k in ("5", "25", "50")}
    assert cost["cost_model_id"] == f"{payload['schema']}:{payload['config_version']}:{payload['config_hash']}"

    g07 = gate(gates.evaluate(bundle, now=NOW), "G07")
    assert g07["status"] in ("pass", "fail") and g07["evidence"]["execution"] == "next_close"   # it was evaluated
    assert set(g07["evidence"]["sensitivity"]) == {"5", "25", "50"}


def test_the_estimated_flag_travels_from_the_backtest_into_the_gate_report():
    # B has no classification at all: the engine holds it at its last mark and flags the run.
    payload = backtest_payload()
    assert payload["estimated"] is True
    assert payload["estimated_reasons"] == ["unconfirmed_or_unresolved_held_at_last_mark"]
    report = gates.evaluate(gov.from_backtest_gate_payload(payload), now=NOW)
    assert gate(report, "G07")["estimated"] is True
    assert (report["estimated_data"], report["estimated_sections"]) == (True, ["cost"])
    assert report["estimated_fields"] == ["unconfirmed_or_unresolved_held_at_last_mark"]
    assert gates.summary(report)["estimated_data"] is True

    # A confirmed failure with no outcome: the assumed-loss scenarios ran, and that is flagged too.
    failed = backtest_payload(dead_status=SecurityStatus("B", bt.HistoryStatus.BANKRUPT))
    assert len(failed["failure_loss_sensitivity"]) == 4 and failed["base"]["failure_loss_assumption"] == -1.0
    report = gates.evaluate(gov.from_backtest_gate_payload(failed), now=NOW)
    assert gate(report, "G07")["estimated"] is True
    assert report["estimated_fields"] == ["confirmed_failure_outcome_unavailable"]


def test_a_run_with_no_estimate_is_reported_as_not_estimated():
    ds = days(10)
    bars = InMemoryBarSource({"A": {d: Bar(close=100.0 + i, open=100.0 + i, volume=1e6) for i, d in enumerate(ds)}})
    payload = run_backtest(signals={ds[0]: {"A": 1.0}}, bars=bars, calendar=TradingCalendar(ds)).gate_payload()
    report = gates.evaluate(gov.from_backtest_gate_payload(payload), now=NOW)
    assert payload["estimated"] is False and gate(report, "G07")["estimated"] is False
    assert report["estimated_data"] is False and gate(report, "G07")["status"] == "pass"
    assert report["verdict"] == "FAIL"                              # one gate of eleven


def test_the_backtest_payload_has_no_benchmark_so_the_benchmark_gate_is_not_evaluated():
    payload = backtest_payload()
    alone = gates.evaluate(gov.from_backtest_gate_payload(payload), now=NOW)
    assert (gate(alone, "G08")["status"], gate(alone, "G08")["reason"]) == (
        "not_evaluated", "missing input section 'benchmark'")

    side = gov.benchmark_strategy_side(payload)["benchmark"]
    assert side == {"strategy_net_cumulative_return": payload["base"]["net_total_return"],
                    "strategy_net_sharpe": payload["base"]["net_sharpe"],
                    "strategy_max_drawdown": payload["base"]["net_max_drawdown"], "estimated": True}
    assert gov.BENCHMARK_INPUTS_NOT_IN_BACKTEST_PAYLOAD == (
        "benchmark_cumulative_return", "benchmark_sharpe", "benchmark_max_drawdown", "naive_benchmark")
    assert not set(gov.BENCHMARK_INPUTS_NOT_IN_BACKTEST_PAYLOAD) & set(side)
    assert not any("benchmark" in str(k).lower() for k in payload) and "benchmark" not in str(payload["base"])

    half = gates.evaluate(gov.merge(gov.from_backtest_gate_payload(payload), gov.benchmark_strategy_side(payload)), now=NOW)
    assert (gate(half, "G08")["status"], gate(half, "G08")["reason"]) == (
        "not_evaluated", "missing input 'benchmark_cumulative_return'")
    assert gov.benchmark_strategy_side({}) == {}

    # Each missing input in turn keeps the gate not evaluated; only all four let it be judged.
    # The benchmark numbers below are test inputs that stand for a benchmark run nobody has built.
    supplied = {"benchmark_cumulative_return": 0.01, "benchmark_sharpe": 0.5, "benchmark_max_drawdown": -0.2,
                "naive_benchmark": {"name": "random walk", "edge": False}}
    for missing in gov.BENCHMARK_INPUTS_NOT_IN_BACKTEST_PAYLOAD:
        partial = {"benchmark": {k: v for k, v in supplied.items() if k != missing}}
        r = gates.evaluate(gov.merge(gov.benchmark_strategy_side(payload), partial), now=NOW)
        assert gate(r, "G08")["status"] == "not_evaluated" and missing in gate(r, "G08")["reason"]
    full = gates.evaluate(gov.merge(gov.benchmark_strategy_side(payload), {"benchmark": supplied}), now=NOW)
    assert gate(full, "G08")["status"] == "fail" and "naive benchmark" in gate(full, "G08")["reason"]
    assert gate(full, "G08")["estimated"] is True


# ---------------------------------------------------------------------------
# #234 -> #235: universe_as_of into the survivorship gate
# ---------------------------------------------------------------------------

D1, D2, END = date(2024, 1, 3), date(2024, 5, 2), date(2024, 6, 28)
_CUSIPS = [fk.cusip(b) for b in ("99001110", "99001210", "99001310")]


@pytest.fixture
def universe(sm_session):
    """Three securities with dated tickers: AAA all year, BBB until April (then delisted), CCC from May."""
    reg, V = SecurityRegistry(sm_session), ValidationStatus.VALIDATED
    spans = {"AAA": (date(2024, 1, 2), None), "BBB": (date(2024, 1, 2), date(2024, 4, 30)), "CCC": (date(2024, 5, 1), None)}
    rows = []
    for cusip, (sym, (start, end)) in zip(_CUSIPS, spans.items()):
        rows += [IdentifierMapping(sym, IdentifierType.CUSIP, cusip, date(2024, 1, 2), "test", V),
                 IdentifierMapping(sym, IdentifierType.TICKER, sym, date(2024, 1, 2), "test", V, start, end)]
    return dict(reg.ingest(rows).created)


def snapshots(session, *dates):
    return [universe_as_of(session, d, status_as_of=END) for d in dates]


def test_real_universe_snapshots_feed_the_survivorship_gate(sm_session, universe):
    store = StatusStore(sm_session)
    store.record(universe["AAA"], StatusEvidence(HistoryStatus.ACTIVE, "bars", END))
    store.record(universe["CCC"], StatusEvidence(HistoryStatus.ACTIVE, "bars", END))
    store.record(universe["BBB"], StatusEvidence(HistoryStatus.DELISTED, "form-25", date(2024, 5, 1),
                                                 effective_date=date(2024, 4, 30)))
    snaps = snapshots(sm_session, D1, D2)
    assert [s.n_total for s in snaps] == [2, 2]
    targets = {D1: [universe["AAA"], universe["BBB"]], D2: [universe["AAA"], universe["CCC"]]}
    bundle = gov.universe_from_snapshots(snaps, targets_by_date=targets, source="security_master")
    assert bundle == {"universe": {
        "point_in_time": True, "n_securities": 3, "n_delisted": 1, "source": "security_master",
        "status_counts": {"acquired_merged": 0, "active": 2, "bankrupt": 0, "delisted": 1, "missing_data": 0,
                          "unresolved": 0},
        "membership_dates": ["2024-01-03", "2024-05-02"], "status_as_of": "2024-06-28", "n_targeted": 3}}
    g03 = gate(gates.evaluate(bundle, now=NOW), "G03")
    assert (g03["status"], g03["estimated"]) == ("pass", False)
    assert g03["evidence"] == {"point_in_time": True, "n_securities": 3, "n_delisted": 1, "source": "security_master"}


def test_a_universe_with_no_delisted_member_fails_as_survivor_biased(sm_session, universe):
    for sid in universe.values():
        StatusStore(sm_session).record(sid, StatusEvidence(HistoryStatus.ACTIVE, "bars", END))
    bundle = gov.universe_from_snapshots(snapshots(sm_session, D1), targets_by_date={D1: [universe["AAA"]]},
                                         source="security_master")
    g03 = gate(gates.evaluate(bundle, now=NOW), "G03")
    assert g03["status"] == "fail" and "survivor-biased" in g03["reason"]


def test_unresolved_or_missing_history_is_counted_but_never_as_delisted_and_marks_the_gate_estimated(sm_session, universe):
    store = StatusStore(sm_session)
    store.record(universe["BBB"], StatusEvidence(HistoryStatus.MISSING_DATA, "bars-stopped", date(2024, 5, 3)))
    bundle = gov.universe_from_snapshots(snapshots(sm_session, D1), source="security_master",
                                         targets_by_date={D1: [universe["AAA"], universe["BBB"]]})
    assert (bundle["universe"]["n_securities"], bundle["universe"]["n_delisted"]) == (2, 0)
    assert bundle["data_flags"]["estimated_fields"] == ["history_status:missing_data", "history_status:unresolved"]
    report = gates.evaluate(bundle, now=NOW)
    assert (gate(report, "G03")["status"], gate(report, "G03")["estimated"]) == ("fail", True)


def test_a_target_that_was_not_a_member_on_its_signal_date_is_not_point_in_time(sm_session, universe):
    StatusStore(sm_session).record(universe["BBB"], StatusEvidence(
        HistoryStatus.DELISTED, "form-25", date(2024, 5, 1), effective_date=date(2024, 4, 30)))
    snaps = snapshots(sm_session, D1, D2)
    # CCC only got its ticker in May; holding it in January is a look-ahead universe.
    early = gov.universe_from_snapshots(snaps, source="sm", targets_by_date={D1: [universe["CCC"]], D2: [universe["AAA"]]})
    assert early["universe"]["point_in_time"] is False
    assert early["data_flags"]["notes"] == ["1 targeted securities were not universe members on their signal date"]
    g03 = gate(gates.evaluate(early, now=NOW), "G03")
    assert (g03["status"], g03["reason"]) == ("fail", "universe is not point-in-time")

    no_snapshot = gov.universe_from_snapshots(snaps[:1], source="sm",
                                              targets_by_date={D1: [universe["AAA"]], D2: [universe["AAA"]]})
    assert no_snapshot["universe"]["point_in_time"] is False
    assert no_snapshot["data_flags"]["notes"] == ["1 signal date(s) have no universe snapshot"]
    nothing = gov.universe_from_snapshots(snaps, source="sm", targets_by_date={})
    assert nothing["universe"]["point_in_time"] is False


def test_snapshots_that_are_not_evidence_are_refused(sm_session, universe):
    snap = snapshots(sm_session, D1)[0]
    ok = dict(targets_by_date={D1: [universe["AAA"]]}, source="sm")

    def like(**changes):
        base = dict(membership_date=snap.membership_date, status_as_of=snap.status_as_of,
                    status_counts=dict(snap.status_counts), members=snap.members)
        base.update(changes)
        return SimpleNamespace(**base)

    with pytest.raises(ValueError, match="no universe snapshot"):
        gov.universe_from_snapshots([], **ok)
    with pytest.raises(ValueError, match="do not describe its members"):
        gov.universe_from_snapshots([like(status_counts={**snap.status_counts, "delisted": 5})], **ok)
    with pytest.raises(ValueError, match="unknown history status"):
        gov.universe_from_snapshots([like(status_counts={**snap.status_counts, "zombie": 0})], **ok)
    with pytest.raises(ValueError, match="before its membership date"):
        gov.universe_from_snapshots([like(status_as_of=date(2023, 12, 29))], **ok)
    with pytest.raises(ValueError, match="different dates"):
        gov.universe_from_snapshots([snap, universe_as_of(sm_session, D2, status_as_of=date(2024, 6, 27))], **ok)
    with pytest.raises(ValueError, match="two snapshots"):
        gov.universe_from_snapshots([snap, snap], **ok)


# ---------------------------------------------------------------------------
# Import boundaries of the joining modules
# ---------------------------------------------------------------------------

def _imports(path: Path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module


def _loaded_after(statement: str) -> set:
    code = f"import sys\n{statement}\nprint('\\n'.join(sorted(sys.modules)))"
    out = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return set(out.stdout.split())


def test_the_web_app_imports_no_offline_pipeline_module():
    """``app/`` may use ``ml.governance`` (gate evaluation runs in API handlers).
    It must not import the data pipeline, the research backtest or the
    security-master and rename-lifecycle models (those tables are not created at startup)."""
    offline_models = {"security_master.py", "security_lifecycle.py", "pit_data.py",
                      "pit_evidence.py", "pit_sector.py"}   # the offline model files themselves
    offenders = []
    for path in (BACKEND / "app").rglob("*.py"):
        if path.parent.name == "models" and path.name in offline_models:
            continue
        for name in _imports(path):
            if (name == "data" or name.startswith("data.") or name.startswith("ml.research_backtest")
                    or name in ("app.models.security_master", "app.models.security_lifecycle",
                                "app.models.pit_data", "app.models.pit_evidence", "app.models.pit_sector")):
                offenders.append(f"{path.relative_to(BACKEND)}: {name}")
    assert offenders == []


def test_governance_stays_importable_in_the_web_process_without_the_offline_packages():
    for path in (BACKEND / "ml" / "governance").glob("*.py"):
        bad = [n for n in _imports(path)
               if n.split(".")[0] in ("data", "pandas", "numpy") or n.startswith("ml.research_backtest")
               or n == "app.models.security_master"]
        assert bad == [], path.name
    loaded = _loaded_after("import ml.governance.adapters, ml.governance.gates")
    for heavy in ("pandas", "numpy", "sqlalchemy", "data", "data.security_master", "ml.research_backtest",
                  "app.models.security_master"):
        assert heavy not in loaded, heavy


def test_the_research_backtest_does_not_depend_on_the_data_pipeline():
    for path in (BACKEND / "ml" / "research_backtest").glob("*.py"):
        bad = [n for n in _imports(path) if n.split(".")[0] in ("data", "app", "pandas", "numpy", "sqlalchemy")
               or n.startswith("ml.governance")]
        assert bad == [], path.name
    loaded = _loaded_after("import ml.research_backtest")
    for heavy in ("pandas", "sqlalchemy", "data", "app", "ml.governance"):
        assert heavy not in loaded, heavy


def test_the_bridge_is_the_only_data_module_that_imports_the_backtest_and_it_starts_no_web_app():
    importers = sorted(
        str(p.relative_to(BACKEND)) for p in (BACKEND / "data").rglob("*.py")
        if any(n.startswith("ml.") or n == "ml" for n in _imports(p)))
    assert importers == ["data/security_master/research_bridge.py"]
    loaded = _loaded_after("import data.security_master.research_bridge")
    for heavy in ("app.main", "fastapi", "apscheduler", "redis", "app.services.alpaca_client", "ml.governance"):
        assert heavy not in loaded, heavy
    assert "ml.research_backtest.terminal" in loaded


def test_the_point_in_time_tables_exist_only_through_their_script():
    """``app.models.pit_data`` is not registered at app startup; the idempotent script creates
    exactly its tables, twice without error, and drops only them."""
    import importlib.util

    from sqlalchemy import create_engine, inspect

    from app.models.pit_data import PIT_DATA_TABLES
    from app.models.security_master import SECURITY_MASTER_TABLES

    init = (BACKEND / "app" / "models" / "__init__.py").read_text(encoding="utf-8")
    assert "pit_data" not in init
    loaded = _loaded_after("import app.models")
    assert "app.models.pit_data" not in loaded and "app.models.security_master" not in loaded

    spec = importlib.util.spec_from_file_location("create_pit_data_tables",
                                                  BACKEND / "scripts" / "create_pit_data_tables.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    engine = create_engine("sqlite://")
    for model in SECURITY_MASTER_TABLES:
        model.__table__.create(bind=engine)
    master = set(inspect(engine).get_table_names())
    script.migrate(bind=engine)
    script.migrate(bind=engine)
    names = {m.__tablename__ for m in PIT_DATA_TABLES}
    assert set(inspect(engine).get_table_names()) == master | names and all(n.startswith("pit_") for n in names)
    script.rollback(bind=engine)
    assert set(inspect(engine).get_table_names()) == master
    engine.dispose()


def test_the_point_in_time_service_starts_no_web_app_and_the_web_app_never_reaches_it():
    loaded = _loaded_after("import data.security_master.market_data, data.security_master.action_reconcile")
    for heavy in ("app.main", "fastapi", "apscheduler", "redis", "app.services.alpaca_client", "ml.governance",
                  "ml.research_backtest"):
        assert heavy not in loaded, heavy
    pipeline = ("market_data", "snapshot", "quality", "action_reconcile", "alpaca_adjusted_evidence")
    offenders = [str(p.relative_to(BACKEND)) for p in (BACKEND / "app").rglob("*.py")
                 if p.name != "pit_data.py" and any(f"security_master.{m}" in p.read_text(encoding="utf-8") or
                                                    "alpaca_adjusted_evidence" in p.read_text(encoding="utf-8")
                                                    for m in pipeline)]
    assert offenders == []
