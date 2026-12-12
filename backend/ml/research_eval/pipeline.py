"""One evaluation of a candidate on a canonical dataset: evidence for all 11 gates.

``evaluate_candidate(dataset, md, config=...)`` runs, in order:

1. ``WalkForwardInput.from_dataset``: the dataset only through ``training_frame``
   (refused unless ``authorized_for_training``);
2. walk-forward folds and the candidate model; every comparator (ridge is
   mandatory) on the same folds;
3. point-in-time regimes of the OOS dates and the OOS metrics;
4. the placebo: the candidate retrained on labels permuted within each signal
   date, one run per configured seed, same folds;
5. the strategy, the equal-weight benchmark and the no-skill Monte Carlo test
   through one research backtest engine config; concentration from the engine;
6. robustness re-runs: ``n_planned`` is the gate config's G11 ``min_runs``; re-run
   ``i`` uses seed ``seed_base + i`` and moves the first test block
   ``fold_offsets[i % len(fold_offsets)]`` signal dates later;
7. the evidence bundle in the shape ``ml.governance.gates`` reads, and the gate report.

Gate sections and where each value comes from:

    walk_forward   the folds actually used (units: trading sessions)
    leakage        the dataset's timing audit (``ml.pit_dataset.integrity.gate_evidence``)
                   + ``placebo_ic`` = the placebo run with the largest |IC| (worst case)
    universe       ``gate_evidence`` (point-in-time snapshots, delisted members)
    metrics        ``ml.research_eval.evaluation.oos_metrics`` of the candidate
    cost           ``ml.governance.adapters.from_backtest_gate_payload`` of the strategy run
    benchmark      ``benchmark_strategy_side`` of the strategy run + the equal-weight run
                   + the no-skill test
    concentration  engine attribution; the sector share from the snapshot's point-in-time SIC
                   history (``ml.pit_dataset.sectors``), unknown sectors at their worst case;
                   not evaluated (reason recorded) when there is no sector history
    regimes        per-regime mean IC; ``correction_ic`` only when an OOS date was a correction
    robustness     the re-runs that actually ran
    data_flags     labels resting on unconfirmed actions, backtest estimates, notes

A value that cannot be computed is left out, so its gate is ``not_evaluated``
with the reason; nothing is filled in to make a gate pass.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from ml.governance import adapters as gov
from ml.governance import gates
from ml.governance.config import GateConfig, load_config
from ml.research_backtest.report import compute_metrics
from ml.research_eval import evaluation as ev
from ml.research_eval import portfolio as pf
from ml.research_eval.config import ResearchConfig, load_research_config
from ml.research_eval.models import model_spec
from ml.research_eval.regimes import DEFINITION as REGIME_DEFINITION
from ml.research_eval.regimes import regimes_by_date
from ml.research_eval.walk_forward import (InsufficientHistory, WalkForwardInput, make_folds, walk_forward)

RECORD_SCHEMA = "ml-research-eval/1"
G11 = "G11_robustness_reruns"


def jsonable(o: Any) -> Any:
    if isinstance(o, dict):
        return {str(k.isoformat() if isinstance(k, (date, datetime)) else k): jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [jsonable(v) for v in o]
    if isinstance(o, (datetime, date, pd.Timestamp)):
        return o.isoformat()
    if isinstance(o, (np.floating, float)):
        return float(o) if math.isfinite(float(o)) else None
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.bool_):
        return bool(o)
    return o


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


@dataclass
class EvaluationResult:
    bundle: Dict[str, Any]
    report: Dict[str, Any]
    record: Dict[str, Any]
    predictions: pd.DataFrame
    feature_names: List[str] = field(default_factory=list)
    manifest: Any = None

    def summary(self) -> Dict[str, Any]:
        return gates.summary(self.report)


def dataset_flags(unconfirmed: Dict[str, Any], notes: List[str]) -> Dict[str, Any]:
    """``data_flags`` from the dataset: labels resting on reported dividends the prices cannot
    confirm are estimates within an error bound, so they mark the evaluation as estimated."""
    flags: Dict[str, Any] = {"notes": list(notes)}
    k = unconfirmed.get("n_on_unconfirmed_actions") or 0
    if k:
        flags.update({"estimated": True, "estimated_fields": [
            f"dataset:labels_on_unconfirmed_actions={k}/{unconfirmed.get('n_labels')}"
            f"(max_error_bound={unconfirmed.get('max_error_bound')})"]})
    return flags


def _mean_ic(preds: pd.DataFrame, min_names: int) -> Optional[float]:
    ic = ev.daily_ic(preds, min_names=min_names)
    return float(ic.mean()) if len(ic) else None


def _strategy_run(md, dataset, inp: WalkForwardInput, preds: pd.DataFrame, cfg: ResearchConfig):
    every = cfg.portfolio.rebalance_every_sessions or inp.horizon
    dates = pf.rebalance_dates(sorted(set(preds["signal_date"])), inp.sessions, every)
    signals = pf.strategy_signals(preds, dates, top_fraction=cfg.portfolio.top_fraction,
                                  min_names=cfg.portfolio.min_names)
    oos_keys = set(zip(preds["security_id"], preds["signal_date"]))
    last = max(e for (sid, d), e in inp.exit_session.items() if (sid, d) in oos_keys)
    engine = pf.engine_inputs(md, dataset.execution, dates[0], last)
    return dates, signals, engine


def evaluate_candidate(dataset, md, *, config: Optional[ResearchConfig] = None, manifest=None,
                       gate_config: Optional[GateConfig] = None, classifier=None, sectors=None,
                       progress: Optional[Callable[[str], None]] = None) -> EvaluationResult:
    """``sectors``: a ``ml.pit_dataset.sectors.PointInTimeSectors``; by default the snapshot's own
    sector history (``PointInTimeSectors.for_market_data(md)``), or none when its database has no
    sector tables (the sector share is then not evaluated, with the reason)."""
    cfg = config or load_research_config()
    gcfg = gate_config or load_config()
    say = progress or (lambda _m: None)
    manifest = manifest if manifest is not None else dataset.manifest
    inp = WalkForwardInput.from_dataset(dataset, manifest, md, classifier=classifier)
    h = inp.horizon
    purge = cfg.walk_forward.purge_for(h)
    embargo = cfg.walk_forward.embargo_sessions
    min_names = cfg.evaluation.min_names_per_date

    def folds_for(offset: int):
        return make_folds(inp.signal_dates, inp.sessions, n_folds=cfg.walk_forward.n_folds,
                          min_train_signal_dates=cfg.walk_forward.min_train_signal_dates,
                          purge_sessions=purge, embargo_sessions=embargo, offset=offset)

    folds = folds_for(0)
    candidate = model_spec(cfg.models.candidate, ridge_alpha=cfg.models.ridge_alpha)
    run = walk_forward(inp, folds, candidate, seed=cfg.models.seed)
    preds = run.predictions
    say(f"walk-forward {candidate.name}: {len(folds)} folds, {len(preds)} OOS predictions")

    regimes = regimes_by_date(md, dataset, sorted(set(preds["signal_date"])))
    metrics = ev.oos_metrics(preds, horizon=h, min_names=min_names, regimes=regimes)
    comparators = {}
    for name in cfg.models.comparators:
        crun = run if name == candidate.name else walk_forward(
            inp, folds, model_spec(name, ridge_alpha=cfg.models.ridge_alpha), seed=cfg.models.seed)
        cm = ev.oos_metrics(crun.predictions, horizon=h, min_names=min_names)
        comparators[name] = {k: cm.get(k) for k in ("directional_accuracy", "information_coefficient",
                                                    "ic_hit_rate", "icir", "n_ic_dates", "n_predictions")}

    placebo_runs = []
    for seed in cfg.placebo.seeds:
        prun = walk_forward(inp, folds, candidate, seed=cfg.models.seed, permutation_seed=seed)
        placebo_runs.append({"permutation_seed": seed, "model_seed": cfg.models.seed,
                             "information_coefficient": _mean_ic(prun.predictions, min_names)})
    measured = [r["information_coefficient"] for r in placebo_runs]
    placebo_ic = max(measured, key=abs) if measured and all(x is not None for x in measured) else None
    say(f"placebo IC runs: {measured}")

    dates, signals, engine = _strategy_run(md, dataset, inp, preds, cfg)
    strategy_report = engine.run(signals)
    benchmark_report = engine.run(pf.equal_weight_signals(preds, dates))
    s_payload, b_payload = strategy_report.gate_payload(), benchmark_report.gate_payload()
    naive = pf.naive_benchmark_test(preds, signals, engine, strategy_report.base_cell.headline.net["total_return"],
                                    n_draws=cfg.naive_benchmark.n_draws, alpha=cfg.naive_benchmark.alpha,
                                    seed=cfg.naive_benchmark.seed)
    if sectors is None:
        from ml.pit_dataset.sectors import PointInTimeSectors

        sectors = PointInTimeSectors.for_market_data(md)
    conc = pf.concentration(signals, engine, sectors=sectors)
    say(f"backtests: {len(signals)} rebalances; naive p={naive['p_value']:.3f}")

    n_planned = int(gcfg.threshold(G11, "min_runs"))
    rob_runs, rob_plan = [], []
    for i in range(n_planned):
        seed = cfg.robustness.seed_base + i
        offset = cfg.robustness.fold_offsets[i % len(cfg.robustness.fold_offsets)]
        plan = {"run": i, "seed": seed, "fold_offset_signal_dates": offset}
        try:
            rfolds = folds_for(offset)
            rrun = walk_forward(inp, rfolds, candidate, seed=seed)
            _, rsig, reng = _strategy_run(md, dataset, inp, rrun.predictions, cfg)
            sim = reng.simulate_base(rsig)
            m = compute_metrics(sim.nav, reng.config.periods_per_year, reng.config.risk_free_rate)
            row = _drop_none({"information_coefficient": _mean_ic(rrun.predictions, min_names),
                              "net_sharpe": m["sharpe"]})
            rob_plan.append({**plan, "status": "ran", "first_test_start": rfolds[0].test_start.isoformat(), **row})
            rob_runs.append(row)
        except InsufficientHistory as e:
            rob_plan.append({**plan, "status": "not_run", "reason": str(e)})
    say(f"robustness: {len(rob_runs)} of {n_planned} re-runs ran")

    # ── evidence bundle ──────────────────────────────────────────────────────
    from ml.pit_dataset.integrity import PLACEBO_IC_ABSENT, gate_evidence, unconfirmed_labels

    bundle = gate_evidence(dataset, md, classifier=classifier)
    notes: List[str] = []
    wf_section = {"out_of_sample": True, "horizon_days": h, "purge_days": purge, "embargo_days": embargo,
                  "units": "trading_sessions", "window": "expanding",
                  "folds": [f.to_dict() for f in folds]}
    leakage = {"placebo_method": "candidate retrained on labels permuted within each signal date, same folds; "
                                 "IC against the true labels; worst |IC| over the seeds",
               "placebo_runs": placebo_runs,
               "prediction_shuffle_placebo_ic": ev.prediction_shuffle_placebo(preds, min_names=min_names,
                                                                              seed=cfg.placebo.seeds[0])}
    if placebo_ic is not None:
        leakage["placebo_ic"] = placebo_ic
    else:
        notes.append("placebo IC not measured: a placebo run produced no date with an IC")
    metrics_section = _drop_none({
        "directional_accuracy": metrics["directional_accuracy"],
        "information_coefficient": metrics["information_coefficient"],
        "ic_hit_rate": metrics["ic_hit_rate"], "icir": metrics["icir"],
        "ic_tstat_nonoverlap": metrics["ic_tstat_nonoverlap"], "n_ic_dates": metrics["n_ic_dates"],
        "n_predictions": metrics["n_predictions"], "model": candidate.describe(),
        "information_coefficient_fold_mean": metrics["information_coefficient_fold_mean"],
        "per_fold": metrics["per_fold"], "comparators": comparators,
        "definitions": "DA: ml.evaluate.compute_metrics (pooled); IC: mean over OOS dates of "
                       "ml.phase9_ic.daily_spearman; hit rate: share of those dates with IC > 0"})
    regime_sec = ev.regimes_section(metrics.get("per_regime") or {})
    if regime_sec:
        regime_sec["definition"] = REGIME_DEFINITION
        if "correction_ic" not in regime_sec:
            notes.append("no out-of-sample date fell in the correction regime: correction_ic is not measured")
    conc_sec = {k: v for k, v in conc.items()}
    if "max_sector_return_contribution" not in conc_sec:
        notes.append(conc_sec["sector"]["reason"])
    elif conc_sec["sector"]["n_unknown"]:
        notes.append(f"sector: {conc_sec['sector']['n_unknown']} of {conc_sec['sector']['n_securities']} held "
                     "securities have no known point-in-time sector and count at their worst case")
    if len(rob_runs) < n_planned:
        notes.append(f"robustness: {n_planned - len(rob_runs)} planned re-run(s) could not run")

    unconf = unconfirmed_labels(dataset)
    flags = dataset_flags(unconf, notes)

    bundle = gov.merge(
        bundle,
        {"walk_forward": wf_section, "leakage": leakage, "metrics": metrics_section},
        gov.from_backtest_gate_payload(s_payload),
        pf.benchmark_section(s_payload, b_payload, naive),
        {"concentration": conc_sec},
        {"regimes": regime_sec} if regime_sec else {},
        {"robustness": {"n_planned": n_planned, "runs": rob_runs, "plan": rob_plan}},
        {"data_flags": flags},
    )
    if placebo_ic is not None:
        flags_now = bundle["data_flags"]
        flags_now["notes"] = [n for n in flags_now.get("notes", []) if n != PLACEBO_IC_ABSENT]
    bundle = jsonable(bundle)
    report = gates.evaluate(bundle, gcfg)

    from ml.pit_dataset.manifest import resolve_git_commit
    commit, dirty = resolve_git_commit()
    record = jsonable({
        "schema": RECORD_SCHEMA,
        "research_config": cfg.to_dict(), "research_config_hash": cfg.config_hash(),
        "dataset": {"manifest_hash": inp.manifest_hash, "lineage": inp.lineage, "level": inp.level,
                    "unconfirmed_action_labels": unconf},
        "code": {"git_commit": commit, "git_dirty": dirty},
        "gate_config": {"sha256": gcfg.sha256, "approved": gcfg.approved,
                        "framework_version": gcfg.framework_version},
        "backtest_config": {"version": dataset.execution.config_version,
                            "hash": dataset.execution.config_hash()},
        "walk_forward": {"folds": run.folds, "purge_sessions": purge, "embargo_sessions": embargo,
                         "model": run.model, "seed": run.seed},
        "metrics": metrics, "comparators": comparators, "placebo": leakage,
        "regimes_by_date": regimes,
        "portfolio": {"rule": cfg.to_dict()["portfolio"], "rebalance_dates": dates,
                      "strategy_signals": signals, "strategy": strategy_report.to_dict(),
                      "equal_weight_benchmark": benchmark_report.to_dict(), "naive_benchmark": naive,
                      "concentration": conc},
        "robustness": {"n_planned": n_planned, "plan": rob_plan},
        "gate_report": report,
    })
    return EvaluationResult(bundle, report, record, preds, list(dataset.feature_names), manifest)


def evaluate_stored_dataset(session, manifest_hash: str, *, config: Optional[ResearchConfig] = None,
                            gate_config: Optional[GateConfig] = None,
                            progress: Optional[Callable[[str], None]] = None) -> EvaluationResult:
    """Evaluate a dataset recorded in ``ml_dataset_manifests``: the manifest is loaded and
    verified, the dataset is rebuilt from it (both hashes must match) over its pinned
    snapshot, and evaluated. Datasets built with SEC filing frames need those frames and
    are refused here.

    Only reads, and holds no transaction while it trains: the whole evaluation runs inside
    ``reads_outside_transactions`` (autocommit), because the research role ends a session
    left idle in a transaction for 60 s and training between reads takes far longer. The
    session must have no pending writes; its open transaction, if any, is committed first."""
    from data.research_db.session import reads_outside_transactions
    from data.security_master.market_data import PointInTimeMarketData
    from data.security_master.snapshot import SnapshotStore
    from ml.pit_dataset.adapter import rebuild_from_manifest
    from ml.pit_dataset.manifest import DatasetManifestStore

    with reads_outside_transactions(session):
        manifest = DatasetManifestStore(session).load(manifest_hash)
        if manifest.body["external_inputs"]["sec_filings_sha256"] is not None:
            raise ValueError("this dataset was built with SEC filing frames; rebuild it with them and call "
                             "evaluate_candidate directly")
        dataset = rebuild_from_manifest(session, manifest)
        md = PointInTimeMarketData(session, SnapshotStore(session).load(manifest.snapshot_id))
        return evaluate_candidate(dataset, md, config=config, manifest=manifest, gate_config=gate_config,
                                  progress=progress)


# ── local registration ───────────────────────────────────────────────────────

def write_evaluation_record(result: EvaluationResult, out_dir) -> tuple:
    """Write the evaluation record (JSON) and the OOS predictions (CSV) to a LOCAL directory.
    Returns (record path, its sha256). Nothing is uploaded."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / "research_evaluation.json"
    path.write_text(json.dumps(result.record, indent=2, sort_keys=True))
    result.predictions.assign(signal_date=result.predictions["signal_date"].astype(str)).to_csv(
        out / "oos_predictions.csv", index=False)
    (out / "gate_report.json").write_text(json.dumps(result.report, indent=2, sort_keys=True))
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def open_local_registry(path):
    """A session on a LOCAL SQLite governance registry (tables created if absent). Any other
    database URL is refused: research candidates are never written to a shared database here."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base
    from app.models.ml_governance import ML_GOVERNANCE_TABLES, install_governance_guards
    from app.models.ml_training import ModelVersion, TrainingRun

    text = str(path)
    if "://" in text and not text.startswith("sqlite:///"):
        raise ValueError("only a local SQLite registry is allowed (sqlite:///<path> or a file path)")
    url = text if text.startswith("sqlite:///") else f"sqlite:///{Path(text).resolve()}"
    engine = create_engine(url)
    Base.metadata.create_all(bind=engine, tables=[m.__table__ for m in ML_GOVERNANCE_TABLES]
                             + [TrainingRun.__table__, ModelVersion.__table__])
    install_governance_guards(engine)
    return sessionmaker(bind=engine, autoflush=False)(), engine


def register_candidate(db, result: EvaluationResult, *, model_name: str, version_id: str, artifact_path,
                       artifact_sha256: str, actor: str, trigger: str = "research_eval",
                       gate_config: Optional[GateConfig] = None):
    """Register the evaluated candidate as an immutable version record with lineage (dataset
    manifest entry, code commit, configs, gate report). Registration never promotes."""
    from ml.governance import registry

    rec = result.record
    config = {"research_config": rec["research_config"], "research_config_hash": rec["research_config_hash"],
              "model": rec["walk_forward"]["model"], "seed": rec["walk_forward"]["seed"],
              "backtest_config": rec["backtest_config"], "dataset_lineage": rec["dataset"]["lineage"],
              "git_dirty": rec["code"]["git_dirty"], "artifact_kind": "research_evaluation_record",
              "note": "a research evaluation, not a deployable model artifact"}
    return registry.register_version(
        db, model_name=model_name, version_id=version_id,
        artifact_uri=Path(artifact_path).resolve().as_uri(), artifact_sha256=artifact_sha256,
        code_commit=rec["code"]["git_commit"], data_snapshots=[result.manifest.lineage_entry()],
        config=config, feature_list=list(result.feature_names), gate_inputs=result.bundle, actor=actor,
        trigger=trigger, gate_config=gate_config)


__all__ = ["EvaluationResult", "RECORD_SCHEMA", "evaluate_candidate", "evaluate_stored_dataset", "jsonable",
           "open_local_registry",
           "register_candidate", "write_evaluation_record"]
