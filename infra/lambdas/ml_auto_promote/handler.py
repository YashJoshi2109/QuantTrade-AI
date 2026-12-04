"""Lambda: ml-auto-promote
Reads a run's artifact metrics and asks the backend to register the model.

This function decides nothing. The backend evaluates the 11-gate promotion
framework (backend/ml/governance, thresholds in
backend/configs/promotion_gates.yaml) and answers whether the version became
production.

This function does not write the Cloudflare KV key the edge worker reads. The
backend writes it as part of the same governed operation that moves the
registry's production pointer (backend/ml/governance/edge.py) and returns the
outcome as ``edge_sync``; this function logs and returns that outcome. One
writer means the key cannot disagree with the pointer because two callers
raced or one of them failed halfway.

The PROMOTE_DA_THRESHOLD / PROMOTE_IC_THRESHOLD environment variables are no
longer read: thresholds live in one place, the gate config.
"""
import json
import logging
import os
from datetime import datetime, timezone
import requests

logger = logging.getLogger()
logger.setLevel(logging.INFO)

API_BASE = os.environ.get("FASTAPI_INTERNAL_URL", "https://www.quanttrade.us")
CALLBACK_SECRET = os.environ.get("ML_CALLBACK_SECRET", "")


def handler(event, context):
    """Event: {"run_id": "..."}"""
    run_id = event.get("run_id")
    if not run_id:
        logger.error("No run_id in event")
        return {"promoted": False, "reason": "no run_id"}

    logger.info("Auto-promote check for run %s", run_id[:8])

    try:
        resp = requests.get(
            f"{API_BASE}/api/v1/internal/ml/runs/{run_id}/artifacts",
            headers={"X-ML-Callback-Secret": CALLBACK_SECRET},
            timeout=15,
        )
        resp.raise_for_status()
        artifacts = resp.json().get("artifacts", [])
    except Exception as e:
        logger.error("Failed to fetch artifacts: %s", e)
        return {"promoted": False, "reason": f"artifact fetch failed: {e}"}

    if not artifacts:
        return {"promoted": False, "reason": "no artifacts"}

    das = [a["directional_accuracy"] for a in artifacts if a.get("directional_accuracy") is not None]
    ics = [a["information_coefficient"] for a in artifacts if a.get("information_coefficient") is not None]

    if not das or not ics:
        return {"promoted": False, "reason": "no metric data"}

    avg_da = sum(das) / len(das)
    avg_ic = sum(ics) / len(ics)
    logger.info("avg_DA=%.3f avg_IC=%.3f: asking the backend for a promotion decision", avg_da, avg_ic)

    version = f"v{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}"
    try:
        resp = requests.post(
            f"{API_BASE}/api/v1/internal/ml/runs/{run_id}/promote",
            json={"model_version": version, "avg_da": avg_da, "avg_ic": avg_ic, "promotion_status": "production"},
            headers={"X-ML-Callback-Secret": CALLBACK_SECRET},
            timeout=15,
        )
        resp.raise_for_status()
        decision = resp.json()
    except Exception as e:
        logger.error("DB registration failed: %s", e)
        return {"promoted": False, "reason": f"register failed: {e}"}

    # Only an explicit "promoted": true from the backend counts. Anything else is staging.
    promoted = isinstance(decision, dict) and decision.get("promoted") is True
    reason = decision.get("reason") if isinstance(decision, dict) else None
    logger.info("Registered version %s: promoted=%s (%s)", version, promoted, reason)

    edge_sync = decision.get("edge_sync") if isinstance(decision, dict) else None
    if promoted and not (isinstance(edge_sync, dict) and edge_sync.get("status") == "ok"):
        # The pointer moved but the backend did not confirm the edge key. Not fixed here:
        # `python -m ml.governance edge-reconcile --repair` (or the admin API) rewrites it.
        logger.error("Promoted %s but the edge key was not confirmed: %s", version, json.dumps(edge_sync))

    return {"promoted": promoted, "staged": not promoted, "version": version, "avg_da": avg_da, "avg_ic": avg_ic,
            "reason": reason, "edge_sync": edge_sync}
