"""
MLOps API endpoints — model management, monitoring, and pipeline control.
"""
import logging
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session
from typing import Optional, List
from pydantic import BaseModel

from app.db.database import get_db
from app.api.auth import require_admin, require_auth
from app.models.user import User

logger = logging.getLogger(__name__)


def no_store(response: Response) -> None:
    """Per-user, auth-gated data: never let nginx/CDN microcaches keep it.

    nginx's /api/v1/ microcache only bypassed requests with an Authorization
    header, but the browser authenticates with the httpOnly cookie, so a
    logged-in user's 200 was cached by URL and replayed to anonymous callers
    (prod: unauthenticated GET /mlops/monitoring/alerts -> 200, X-Cache-Status: STALE).
    """
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(dependencies=[Depends(require_auth), Depends(no_store)])


# ── Model Registry ──────────────────────────────────────────────────────

@router.get("/mlops/models")
def list_models():
    """List all registered models."""
    try:
        from ml.model_registry import model_registry
        models = model_registry.list_models()
        result = {}
        for name in models:
            try:
                versions = model_registry.list_versions(name)
                result[name] = {
                    "total_versions": len(versions),
                    # The file registry never holds a production model: the live
                    # version is the governance pointer (/mlops/governance/summary).
                    "production_version": None,
                    "latest_version": versions[-1].version if versions else None,
                }
            except Exception as e:
                logger.warning("model_registry.list_versions(%s) failed: %s", name, e)
        return {"models": result}
    except Exception as e:
        logger.warning("model_registry unavailable: %s", e)
        return {"models": {}}


@router.get("/mlops/models/{model_name}")
def get_model_versions(model_name: str):
    """Get all versions of a model."""
    from ml.model_registry import model_registry
    from dataclasses import asdict
    versions = model_registry.list_versions(model_name)
    if not versions:
        raise HTTPException(status_code=404, detail=f"Model '{model_name}' not found")
    return {"model": model_name, "versions": [asdict(v) for v in versions]}


@router.get("/mlops/models/{model_name}/card")
def get_model_card(model_name: str, version: int = Query(None)):
    """Get model card documentation."""
    from ml.model_registry import model_registry
    from dataclasses import asdict
    if version is None:
        versions = model_registry.list_versions(model_name)
        version = versions[-1].version if versions else 1
    card = model_registry.generate_model_card(model_name, version)
    if not card:
        raise HTTPException(status_code=404, detail="Model version not found")
    return asdict(card)


@router.post("/mlops/models/{model_name}/promote", dependencies=[Depends(require_admin)])
def promote_model(
    model_name: str,
    version: str = Query(...),
    stage: str = Query("production"),
    user: User = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Promote a registered model version to production.

    Goes through ml.governance: refused (409) unless the version has a
    governance record whose 11-gate report passes under the current approved
    gate configuration. Every attempt is written to the audit log."""
    if stage != "production":
        raise HTTPException(status_code=400, detail="Only stage=production is supported here")
    from ml.governance import edge, registry
    actor = getattr(user, "username", None) or getattr(user, "email", None) or "admin"
    try:
        rec, edge_sync = edge.governed_promote(db, version_id=version, actor=actor, trigger="admin_api",
                                               kv=edge.default_kv())
    except registry.PromotionBlocked as e:
        raise HTTPException(status_code=409, detail=str(e))
    except registry.GovernanceError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if rec.model_name != model_name:
        # The version id is unique; the path name is informational. Say what was promoted.
        logger.warning("promote: version %s belongs to model %s, not %s", version, rec.model_name, model_name)
    return {"message": f"Promoted {rec.model_name} {rec.version_id} to production",
            "model": {"model_name": rec.model_name, "version_id": rec.version_id,
                      "artifact_sha256": rec.artifact_sha256, "gate_verdict": rec.gate_verdict},
            "edge_sync": edge_sync}


@router.post("/mlops/models/{model_name}/rollback", dependencies=[Depends(require_admin)])
def rollback_model(
    model_name: str,
    reason: str = Query(..., min_length=3, description="Why production is being rolled back"),
    user: User = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """Make the previously promoted version production again (ml.governance).

    One atomic operation: the audit entry and the production pointer change
    in the same transaction."""
    from ml.governance import edge, registry
    actor = getattr(user, "username", None) or getattr(user, "email", None) or "admin"
    try:
        rec, edge_sync = edge.governed_rollback(db, model_name=model_name, actor=actor, trigger="admin_api",
                                                reason=reason, kv=edge.default_kv())
    except registry.NoPreviousVersion as e:
        raise HTTPException(status_code=400, detail=str(e))
    except registry.GovernanceError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"message": f"Rolled back {model_name} to {rec.version_id}",
            "model": {"model_name": rec.model_name, "version_id": rec.version_id,
                      "artifact_sha256": rec.artifact_sha256},
            "edge_sync": edge_sync}


# ── Experiments ─────────────────────────────────────────────────────────

@router.get("/mlops/experiments")
def list_experiments(limit: int = Query(20, ge=1, le=100)):
    """List recent experiment runs."""
    from ml.experiment_tracker import experiment_tracker
    runs = experiment_tracker.list_runs(limit=limit)
    return {"experiments": runs, "total": len(runs)}


@router.get("/mlops/experiments/compare")
def compare_experiments(
    run_ids: str = Query(..., description="Comma-separated run IDs"),
    metrics: Optional[str] = Query(None, description="Comma-separated metric keys"),
):
    """Compare metrics across experiment runs."""
    from ml.experiment_tracker import experiment_tracker
    ids = [r.strip() for r in run_ids.split(",")]
    metric_keys = [m.strip() for m in metrics.split(",")] if metrics else None
    return {"comparison": experiment_tracker.compare_runs(ids, metric_keys)}


@router.get("/mlops/experiments/{run_id}")
def get_experiment(run_id: str):
    """Get details of a specific experiment run."""
    from ml.experiment_tracker import experiment_tracker
    run = experiment_tracker.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Experiment not found")
    return run


# ── Monitoring ──────────────────────────────────────────────────────────

@router.get("/mlops/monitoring/drift/{symbol}")
def get_drift_report(symbol: str):
    """Get latest drift report for a symbol."""
    from ml.drift_detector import drift_detector
    from dataclasses import asdict
    report = drift_detector.get_latest_report(symbol)
    if not report:
        return {"symbol": symbol, "status": "no_report", "message": "No drift report available. Run drift check first."}
    return asdict(report)


@router.get("/mlops/monitoring/predictions")
def get_predictions(
    symbol: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
):
    """Get recent predictions with outcomes."""
    from ml.prediction_logger import prediction_logger
    predictions = prediction_logger.get_recent_predictions(symbol=symbol, limit=limit)
    stats = prediction_logger.get_stats()
    return {"predictions": predictions, "stats": stats}


@router.get("/mlops/monitoring/performance")
def get_performance(
    model_name: str = Query("lstm_h7"),
    window_days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
):
    """Get model performance from PostgreSQL training artifacts."""
    from datetime import datetime, timezone, timedelta
    from app.models.ml_training import TrainingArtifact

    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)
    artifacts = (
        db.query(TrainingArtifact)
        .filter(TrainingArtifact.created_at >= cutoff)
        .all()
    )

    if not artifacts:
        return {
            "performance": {
                "model_name": model_name,
                "sample_size": 0,
                "directional_accuracy": 0.0,
                "avg_loss": 0.0,
                "information_coefficient": 0.0,
                "hypothetical_sharpe": 0.0,
                "evaluated_at": datetime.now(timezone.utc).isoformat(),
                "window_days": window_days,
                "status": "no_data",
                "message": "No training artifacts yet. A training run must complete before metrics appear.",
            },
            "should_retrain": True,
            "retrain_reason": "No training artifacts available",
        }

    da_vals = [a.directional_accuracy for a in artifacts if a.directional_accuracy is not None]
    ic_vals = [a.information_coefficient for a in artifacts if a.information_coefficient is not None]
    sharpe_vals = [a.hypothetical_sharpe for a in artifacts if a.hypothetical_sharpe is not None]

    avg_da = sum(da_vals) / len(da_vals) if da_vals else 0.0
    avg_ic = sum(ic_vals) / len(ic_vals) if ic_vals else 0.0
    avg_sharpe = sum(sharpe_vals) / len(sharpe_vals) if sharpe_vals else 0.0

    return {
        "performance": {
            "model_name": model_name,
            "sample_size": len(artifacts),
            "directional_accuracy": round(avg_da, 4),
            "avg_loss": 0.0,
            "information_coefficient": round(avg_ic, 4),
            "hypothetical_sharpe": round(avg_sharpe, 4),
            "evaluated_at": datetime.now(timezone.utc).isoformat(),
            "window_days": window_days,
            "status": "ok",
            "horizons_covered": sorted({a.horizon for a in artifacts}),
        },
        "should_retrain": avg_da < 0.52 if da_vals else True,
        "retrain_reason": "DA below 52% threshold" if (da_vals and avg_da < 0.52) else None,
    }


@router.get("/mlops/monitoring/alerts")
def get_alerts(level: Optional[str] = Query(None), db: Session = Depends(get_db)):
    """Get alerts from live run status in PostgreSQL, the ML gate and data freshness."""
    from datetime import datetime, timezone
    import uuid as _uuid
    from app.services import ml_metadata_service as mds
    from app.services import mlops_status

    alerts = []
    now = datetime.now(timezone.utc)

    # ML promotion gate: the served model is experimental until it passes.
    try:
        gate = mlops_status.gate_status()
        if not gate.get("promoted"):
            alerts.append({
                "id": "ml-gate-not-ready",
                "type": "gate_not_ready",
                "severity": "info",
                "message": f"ML gate {gate.get('verdict', 'NOT_READY')}: {gate.get('note', '')}".strip(),
                "model_name": gate.get("served_model"),
                "timestamp": now.isoformat(),
                "resolved": False,
            })
    except Exception as e:
        logger.warning("gate status unavailable for alerts: %s", e)

    # Stale or empty training data.
    try:
        fresh = mlops_status.data_freshness(db, now)
        for key, label in (("price_bars", "price_bars"), ("fundamentals", "fundamentals")):
            sec = fresh.get(key) or {}
            if sec.get("status") in ("stale", "empty"):
                alerts.append({
                    "id": f"data-{key}-{sec['status']}",
                    "type": f"data_{sec['status']}",
                    "severity": "warning",
                    "message": f"{label}: {sec.get('empty_reason')}",
                    "model_name": None,
                    "timestamp": now.isoformat(),
                    "resolved": False,
                })
    except Exception as e:
        logger.warning("data freshness unavailable for alerts: %s", e)
        db.rollback()

    # Stale running runs (>5 hours with no completion)
    running_runs = mds.list_runs(db, status="running", limit=10)
    for run in running_runs:
        if run.started_at:
            started = run.started_at if run.started_at.tzinfo else run.started_at.replace(tzinfo=timezone.utc)
            age_h = (now - started).total_seconds() / 3600
            if age_h > 5:
                alerts.append({
                    "id": str(_uuid.uuid5(_uuid.NAMESPACE_DNS, str(run.run_id) + "stale")),
                    "type": "stale_run",
                    "severity": "warning",
                    "message": f"Run {str(run.run_id)[:8]} has been running {age_h:.1f}h — likely timed out, check AWS Batch",
                    "model_name": None,
                    "timestamp": now.isoformat(),
                    "resolved": False,
                })

    # No completed run ever
    completed = mds.list_runs(db, status="completed", limit=1)
    if not completed:
        alerts.append({
            "id": "no-completed-run",
            "type": "no_completed_run",
            "severity": "info",
            "message": "No training runs have completed yet — trigger a run to generate production models.",
            "model_name": None,
            "timestamp": now.isoformat(),
            "resolved": False,
        })

    if level:
        alerts = [a for a in alerts if a.get("severity") == level]

    return {"alerts": alerts}


# ── Feature Store ───────────────────────────────────────────────────────

@router.get("/mlops/features/symbols")
def list_feature_symbols(db: Session = Depends(get_db)):
    """List symbols with training artifacts in PostgreSQL."""
    from app.models.ml_training import TrainingArtifact
    rows = db.query(TrainingArtifact.symbol).distinct().all()
    symbols = [r[0] for r in rows if r[0]]
    return {"symbols": symbols, "total": len(symbols), "schema_version": "v2"}


@router.get("/mlops/features/{symbol}")
def get_feature_stats(symbol: str):
    """Get feature statistics for a symbol."""
    from ml.feature_store import feature_store
    stats = feature_store.get_baseline_stats(symbol)
    if not stats:
        raise HTTPException(status_code=404, detail=f"No features for {symbol}")
    return stats


@router.post("/mlops/features/refresh", dependencies=[Depends(require_admin)])
def refresh_features(
    symbols: Optional[List[str]] = None,
    user: User = Depends(require_auth),
):
    """Trigger feature store refresh."""
    from ml.feature_store import feature_store
    from ml.constants import TIER_1_SYMBOLS
    syms = symbols or TIER_1_SYMBOLS[:5]
    results = feature_store.batch_compute(syms, force=True, max_workers=2)
    successful = sum(1 for v in results.values() if v is not None)
    return {"refreshed": successful, "total": len(syms), "symbols": list(results.keys())}


# ── Pipeline ────────────────────────────────────────────────────────────

@router.post("/mlops/pipeline/run", dependencies=[Depends(require_admin)])
def run_pipeline(
    force: bool = Query(False),
    user: User = Depends(require_auth),
):
    """Trigger the ML training pipeline (async via Celery)."""
    try:
        from app.tasks.ml_tasks import ml_run_pipeline
        task = ml_run_pipeline.delay(force=force)
        return {"message": "Pipeline started", "task_id": task.id}
    except Exception as e:
        # Run synchronously if Celery not available
        from ml.pipeline import ml_pipeline
        from dataclasses import asdict
        result = ml_pipeline.run_full_pipeline(force_retrain=force)
        return {"message": "Pipeline completed (sync)", "result": asdict(result)}


@router.get("/mlops/status")
async def mlops_status_endpoint(db: Session = Depends(get_db)):
    """What prod actually has: ML gate verdict, forecast benchmarks vs ARIMA(0,1,0),
    Postgres model registry, and price_bars / fundamentals freshness. Every
    section carries an ``empty_reason`` when it has nothing to show."""
    from app.services import mlops_status

    return await mlops_status.build_status(db)


@router.get("/mlops/overview")
def mlops_overview(db: Session = Depends(get_db)):
    """Get a high-level MLOps dashboard summary. Each service is fault-isolated."""
    result = {
        "models": {"registered": 0, "production": {}},
        "experiments": {"total_runs": 0},
        "feature_store": {"symbols": 0, "schema_version": "v1"},
        "predictions": {"total": 0},
        "alerts": 0,
        "service_errors": [],
    }

    try:
        from ml.model_registry import model_registry
        models = model_registry.list_models()
        # Production is never read from the file registry (it cannot hold one);
        # it comes from the Postgres mirror of the governance pointer below.
        result["models"] = {"registered": len(models), "production": {}}
    except Exception as e:
        logger.warning("model_registry unavailable: %s", e)
        result["service_errors"].append("model_registry")

    try:
        from ml.experiment_tracker import experiment_tracker
        result["experiments"] = {"total_runs": len(experiment_tracker.list_runs(limit=100))}
    except Exception as e:
        logger.warning("experiment_tracker unavailable: %s", e)
        result["service_errors"].append("experiment_tracker")

    try:
        from ml.feature_store import feature_store
        result["feature_store"] = {
            "symbols": len(feature_store.list_symbols()),
            "schema_version": feature_store.schema_version,
        }
    except Exception as e:
        logger.warning("feature_store unavailable: %s", e)
        result["service_errors"].append("feature_store")

    try:
        from ml.prediction_logger import prediction_logger
        result["predictions"] = prediction_logger.get_stats()
    except Exception as e:
        logger.warning("prediction_logger unavailable: %s", e)
        result["service_errors"].append("prediction_logger")

    try:
        from ml.performance_monitor import performance_monitor
        result["alerts"] = len(performance_monitor.get_alerts())
    except Exception as e:
        logger.warning("performance_monitor unavailable: %s", e)
        result["service_errors"].append("performance_monitor")

    # The file-backed registry/tracker are wiped on every deploy; fall back to
    # the durable Postgres records so the overview is not all zeros.
    try:
        from app.services import mlops_status
        reg = mlops_status.model_registry(db)
        result["registry_source"] = "file"
        # model_versions.promotion_status == "production" is written only by
        # ml.governance.registry (it mirrors the production pointer).
        prod = reg.get("production")
        production = ({prod["model_version"]: {
            "version": prod["model_version"], "stage": "production",
            "metrics": {"avg_da": prod.get("avg_da"), "avg_ic": prod.get("avg_ic"),
                        "symbols": prod.get("symbol_count")},
        }} if prod else {})
        result["models"]["production"] = production
        if not result["models"]["registered"] and reg.get("versions"):
            result["models"] = {"registered": len(reg["versions"]), "production": production}
            result["registry_source"] = "postgres"
        if not result["experiments"]["total_runs"] and reg.get("runs_total"):
            result["experiments"] = {"total_runs": reg["runs_total"], "source": "postgres"}
    except Exception as e:
        logger.warning("postgres model registry unavailable: %s", e)
        result["service_errors"].append("postgres_registry")
        db.rollback()

    return result


# ── Governance: serving, monitoring, proposals, lineage (admin only) ────────────
# Reads plus the three human decisions on a proposal. The acting identity is the
# signed-in admin; it is never taken from the request body.

governance_router = APIRouter(prefix="/mlops/governance",
                              dependencies=[Depends(require_auth), Depends(require_admin), Depends(no_store)])


class ProposalDecision(BaseModel):
    reason: str
    reference: Optional[str] = None   # execute (retrain / data_source_change): the work carried out


def _human(user: User):
    from ml.governance import proposals
    return proposals.human(getattr(user, "email", None) or getattr(user, "username", None) or "")


def _governance_call(fn):
    """Map governance refusals to HTTP: 404 unknown, 403 not a human act,
    409 refused by the state machine / gates / config lock."""
    from ml.governance import proposals, registry
    from ml.governance.config import GateConfigError
    try:
        return fn()
    except (proposals.ProposalNotFound, registry.VersionNotFound) as e:
        raise HTTPException(status_code=404, detail=str(e))
    except proposals.HumanRequired as e:
        raise HTTPException(status_code=403, detail=str(e))
    except (registry.GovernanceError, GateConfigError) as e:
        raise HTTPException(status_code=409, detail=f"{type(e).__name__}: {e}")


@governance_router.get("/summary")
def governance_summary(model: str = Query("lstm_h7"), db: Session = Depends(get_db)):
    """Everything the MLOps page shows for one model: the live version (or why
    there is none), the edge key state, the newest monitoring report and the
    proposals."""
    from ml.governance import edge, proposals, serving
    from ml.monitoring import job
    return {
        "model_name": model,
        "serving": serving.resolve(db, model).public(),
        "edge": edge.edge_status(db, model),
        "monitoring": job.latest_report(db, model),
        "proposals": proposals.list_proposals(db, model_name=model, limit=25),
    }


@governance_router.get("/monitoring/latest")
def governance_monitoring_latest(model: Optional[str] = Query(None), db: Session = Depends(get_db)):
    from ml.monitoring import job
    return {"report": job.latest_report(db, model)}


@governance_router.get("/monitoring/reports")
def governance_monitoring_reports(model: Optional[str] = Query(None), limit: int = Query(20, ge=1, le=100),
                                  db: Session = Depends(get_db)):
    from ml.monitoring import job
    return {"reports": job.list_reports(db, model, limit)}


@governance_router.get("/proposals")
def governance_proposals(model: Optional[str] = Query(None), status: Optional[str] = Query(None),
                         limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)):
    from ml.governance import proposals
    return {"proposals": proposals.list_proposals(db, model_name=model, status_in=(status,) if status else None,
                                                  limit=limit)}


@governance_router.get("/proposals/{proposal_id}")
def governance_proposal(proposal_id: str, db: Session = Depends(get_db)):
    from ml.governance import proposals
    return _governance_call(lambda: proposals.describe(db, proposal_id))


@governance_router.post("/proposals/{proposal_id}/approve")
def governance_proposal_approve(proposal_id: str, body: ProposalDecision, user: User = Depends(require_auth),
                                db: Session = Depends(get_db)):
    from ml.governance import proposals
    _governance_call(lambda: proposals.approve(db, proposal_id, actor=_human(user), reason=body.reason,
                                               trigger="admin_api"))
    return proposals.describe(db, proposal_id)


@governance_router.post("/proposals/{proposal_id}/reject")
def governance_proposal_reject(proposal_id: str, body: ProposalDecision, user: User = Depends(require_auth),
                               db: Session = Depends(get_db)):
    from ml.governance import proposals
    _governance_call(lambda: proposals.reject(db, proposal_id, actor=_human(user), reason=body.reason,
                                              trigger="admin_api"))
    return proposals.describe(db, proposal_id)


@governance_router.post("/proposals/{proposal_id}/execute")
def governance_proposal_execute(proposal_id: str, body: ProposalDecision, user: User = Depends(require_auth),
                                db: Session = Depends(get_db)):
    from ml.governance import edge, proposals
    out = _governance_call(lambda: proposals.execute(db, proposal_id, actor=_human(user), reason=body.reason,
                                                     reference=body.reference, trigger="admin_api",
                                                     kv=edge.default_kv()))
    return {**out, "proposal": proposals.describe(db, proposal_id)}


@governance_router.get("/lineage")
def governance_lineage(version_id: Optional[str] = Query(None), model: Optional[str] = Query(None),
                       db: Session = Depends(get_db)):
    """Lineage of one version (``version_id``) or of the live version of ``model``."""
    from ml.governance import lineage
    if not version_id and not model:
        raise HTTPException(status_code=400, detail="give version_id or model")
    return _governance_call(lambda: lineage.lineage(db, version_id=version_id, model_name=model))


@governance_router.post("/edge/reconcile")
def governance_edge_reconcile(repair: bool = Query(False), model: Optional[str] = Query(None),
                              user: User = Depends(require_auth), db: Session = Depends(get_db)):
    """Compare the production pointer with the edge key; ``repair=true``
    rewrites a drifted key from the pointer."""
    from ml.governance import edge
    actor = getattr(user, "email", None) or getattr(user, "username", None) or "admin"
    rows = _governance_call(lambda: edge.reconcile(db, edge.default_kv(), [model] if model else None,
                                                   repair=repair, actor=actor, trigger="admin_api"))
    return {"results": rows, "in_sync": all(r["in_sync"] or r["repaired"] for r in rows)}
