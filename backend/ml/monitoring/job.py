"""The monitoring job: one immutable report per run for the live version.

Checks (each is ``ok`` / ``warn`` / ``breach`` / ``not_evaluated`` with its
evidence and thresholds):

* ``freshness``, ``coverage``, ``data_quality``  from a ``DataHealthSource``.
* ``input_drift``       per-feature PSI + two-sample KS, training snapshot vs
                        recent serving inputs (``ml.drift_detector``).
* ``prediction_drift``  the same statistics on the score distribution.
* ``realized_quality``  rolling IC, IC hit rate and directional accuracy once
                        outcomes are known, computed with the code the gate
                        evidence comes from (``ml.phase9_ic.daily_spearman``,
                        ``ml.evaluate.compute_metrics``) and judged by the
                        promotion gates' own evaluators and thresholds.
* ``operational``       prediction latency and error rate.

Report status: ``breach`` if any check breaches; else ``warn`` if any check
warns or could not be evaluated (missing evidence is never ``ok``); else
``ok``. With no governed live version the status is ``no_live_model``.

A breach opens a change proposal (or adds the report as evidence to the one
this job already has open) as an automated actor. It cannot approve or
execute it, and this module never writes the production pointer.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import yaml
from sqlalchemy.orm import Session

from app.models.ml_governance import MLMonitoringReport
from ml.governance import gates, lineage, proposals, registry, serving
from ml.governance.config import GateConfig, sha256_json
from ml.monitoring.interfaces import DataHealthSource, OperationalSource

OK, WARN, BREACH, NOT_EVALUATED, NO_LIVE_MODEL = "ok", "warn", "breach", "not_evaluated", "no_live_model"
CONFIG_PATH = Path(__file__).resolve().parents[2] / "configs" / "monitoring_thresholds.yaml"
ACTOR = proposals.automated("monitoring-job")
CHECKS = ("freshness", "coverage", "data_quality", "input_drift", "prediction_drift", "realized_quality",
          "operational")
_REQUIRED = {
    "freshness": ("warn_age_days", "breach_age_days"),
    "coverage": ("warn_below", "breach_below"),
    "data_quality": ("warn_open_events", "breach_open_events", "warn_quarantined", "breach_quarantined"),
    "input_drift": ("psi_warn", "psi_breach", "ks_alpha", "min_samples", "breach_feature_share"),
    "prediction_drift": ("psi_warn", "psi_breach", "ks_alpha", "min_samples"),
    "realized_quality": ("min_days", "min_names_per_day"),
    "operational": ("warn_p95_ms", "breach_p95_ms", "warn_error_rate", "breach_error_rate", "min_requests"),
}


class MonitoringConfigError(ValueError):
    pass


@dataclass(frozen=True)
class MonitoringConfig:
    thresholds: dict
    sha256: str
    status: str


def load_monitoring_config(path: Path | str = CONFIG_PATH) -> MonitoringConfig:
    """Load and validate the thresholds. Nothing is defaulted in code."""
    raw = yaml.safe_load(Path(path).read_text())
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise MonitoringConfigError("monitoring config: schema_version must be 1")
    th = {}
    for section, keys in _REQUIRED.items():
        sec = raw.get(section)
        if not isinstance(sec, dict) or set(sec) != set(keys):
            raise MonitoringConfigError(f"monitoring config: {section} must define exactly {sorted(keys)}")
        for k, v in sec.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
                raise MonitoringConfigError(f"monitoring config: {section}.{k} must be a non-negative number")
        th[section] = dict(sec)
    return MonitoringConfig(thresholds=th, sha256=sha256_json(raw), status=str(raw.get("status") or "provisional"))


@dataclass
class MonitoringInputs:
    """Evidence for one run. Anything left None makes its check ``not_evaluated``."""
    data_health: Optional[DataHealthSource] = None
    training_features: Optional[Mapping[str, Sequence[float]]] = None    # the training snapshot
    serving_features: Optional[Mapping[str, Sequence[float]]] = None     # recent serving inputs
    reference_scores: Optional[Sequence[float]] = None
    recent_scores: Optional[Sequence[float]] = None
    # Rows {"date", "symbol", "score", "realized"}: scores whose outcome is now known.
    scored_outcomes: Optional[Sequence[Mapping[str, Any]]] = None
    # Or daily IC already computed by the shadow scorer: rows {"score_date", "ic", "n_names"}.
    daily_ic: Optional[Sequence[Mapping[str, Any]]] = None
    operational: Optional[OperationalSource] = None
    dataset_ref: Optional[dict] = None           # {"id", "sha256", "kind"}: what the inputs were read from
    notes: list = field(default_factory=list)


def _not_evaluated(reason: str, **extra: Any) -> dict:
    return {"status": NOT_EVALUATED, "reason": reason, **extra}


def _band(value: float, warn: float, breach: float, *, higher_is_worse: bool = True) -> str:
    if higher_is_worse:
        return BREACH if value >= breach else WARN if value >= warn else OK
    return BREACH if value < breach else WARN if value < warn else OK


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def check_freshness(src: Optional[DataHealthSource], th: dict, now: datetime) -> dict:
    if src is None:
        return _not_evaluated("no data-health source")
    newest = src.newest_input_at()
    if not newest:
        return _not_evaluated("the data-health source lists no inputs")
    ages, worst = {}, OK
    for name, ts in sorted(newest.items()):
        if ts is None:
            ages[name] = {"newest_at": None, "age_days": None, "status": BREACH}
            worst = BREACH
            continue
        age = (now - _aware(ts)).total_seconds() / 86400
        st = _band(age, th["warn_age_days"], th["breach_age_days"])
        ages[name] = {"newest_at": _aware(ts).isoformat(), "age_days": round(age, 3), "status": st}
        worst = max(worst, st, key=(OK, WARN, BREACH).index)
    bad = [f"{n} ({'empty' if a['age_days'] is None else str(a['age_days']) + 'd old'})"
           for n, a in ages.items() if a["status"] != OK]
    return {"status": worst, "inputs": ages,
            "reason": "all inputs are fresh" if not bad else "stale inputs: " + ", ".join(bad)}


def check_coverage(src: Optional[DataHealthSource], th: dict) -> dict:
    if src is None:
        return _not_evaluated("no data-health source")
    universe = set(src.expected_universe())
    if not universe:
        return _not_evaluated("the expected universe is empty")
    covered = universe & set(src.covered())
    share = len(covered) / len(universe)
    st = _band(share, th["warn_below"], th["breach_below"], higher_is_worse=False)
    return {"status": st, "expected": len(universe), "covered": len(covered), "share": round(share, 4),
            "missing_sample": sorted(universe - covered)[:20],
            "reason": f"{len(covered)} of {len(universe)} expected identifiers have data ({share:.1%})"}


def check_data_quality(src: Optional[DataHealthSource], th: dict) -> dict:
    if src is None:
        return _not_evaluated("no data-health source")
    events, quarantined = src.open_quality_events(), src.quarantined_items()
    out = {"open_quality_events": events if events is not None else "not_exposed",
           "quarantined_items": quarantined if quarantined is not None else "not_exposed"}
    if events is None and quarantined is None:
        return _not_evaluated("the data layer exposes neither quality events nor quarantine counts", **out)
    states = []
    if events is not None:
        states.append(_band(events, th["warn_open_events"], th["breach_open_events"]))
    if quarantined is not None:
        states.append(_band(quarantined, th["warn_quarantined"], th["breach_quarantined"]))
    st = max(states, key=(OK, WARN, BREACH).index)
    if st == OK and None in (events, quarantined):
        st = WARN                                  # half the evidence is missing: not "ok"
    return {"status": st, **out,
            "reason": f"open quality events: {out['open_quality_events']}; quarantined: {out['quarantined_items']}"}


def _shift(expected: Sequence[float], actual: Sequence[float], th: dict) -> Optional[dict]:
    """PSI + KS for one distribution pair, or None with too few samples."""
    import numpy as np
    from ml.drift_detector import _ks_test, _psi

    e = np.asarray(expected, dtype=float)
    a = np.asarray(actual, dtype=float)
    e, a = e[np.isfinite(e)], a[np.isfinite(a)]
    if len(e) < th["min_samples"] or len(a) < th["min_samples"]:
        return None
    psi = _psi(e, a)
    ks, p = _ks_test(e, a)
    significant = p < th["ks_alpha"]
    st = OK
    if significant and psi >= th["psi_breach"]:
        st = BREACH
    elif significant and psi >= th["psi_warn"]:
        st = WARN
    return {"psi": round(psi, 6), "ks_statistic": round(ks, 6), "ks_p_value": float(f"{p:.6g}"),
            "n_reference": int(len(e)), "n_recent": int(len(a)), "status": st}


def check_input_drift(train: Optional[Mapping], recent: Optional[Mapping], feature_list: Sequence[str],
                      th: dict) -> dict:
    if not train or not recent:
        return _not_evaluated("no training snapshot or no recent serving inputs")
    features, skipped = {}, []
    for name in feature_list:
        if name not in train or name not in recent:
            skipped.append(name)
            continue
        r = _shift(train[name], recent[name], th)
        if r is None:
            skipped.append(name)
        else:
            features[name] = r
    if not features:
        return _not_evaluated("no feature of the live version has enough samples on both sides",
                              features_not_evaluated=skipped)
    n_breach = sum(1 for r in features.values() if r["status"] == BREACH)
    n_warn = sum(1 for r in features.values() if r["status"] == WARN)
    share = n_breach / len(features)
    st = BREACH if share >= th["breach_feature_share"] and n_breach else WARN if (n_breach or n_warn or skipped) else OK
    return {"status": st, "features": features, "features_not_evaluated": skipped,
            "breach_feature_share": round(share, 4),
            "reason": f"{n_breach} of {len(features)} features at the breach band, {n_warn} at the warn band"
                      + (f", {len(skipped)} not evaluated" if skipped else "")}


def check_prediction_drift(reference: Optional[Sequence[float]], recent: Optional[Sequence[float]], th: dict) -> dict:
    if reference is None or recent is None:
        return _not_evaluated("no reference or no recent score distribution")
    r = _shift(reference, recent, th)
    if r is None:
        return _not_evaluated(f"fewer than {th['min_samples']} scores on one side")
    import numpy as np
    rec = np.asarray(recent, dtype=float)
    rec = rec[np.isfinite(rec)]
    return {**r, "recent_mean": float(rec.mean()), "recent_std": float(rec.std()),
            "reason": f"score PSI {r['psi']:.4f}, KS p {r['ks_p_value']:.3g}"}


def check_realized_quality(rows: Optional[Sequence[Mapping]], daily_ic: Optional[Sequence[Mapping]], th: dict,
                           gate_cfg: Optional[GateConfig]) -> dict:
    """Rolling IC / hit rate / directional accuracy, judged by the gates'
    own evaluators (G04, G05, G06) under the gate config."""
    if gate_cfg is None:
        return _not_evaluated("the gate config could not be loaded, so the gate minimums are unknown")
    metrics: dict = {}
    n_days = 0
    if rows:
        import pandas as pd
        from ml import phase9_ic as p9
        from ml.evaluate import compute_metrics

        df = pd.DataFrame(list(rows))[["date", "symbol", "score", "realized"]].dropna()
        ic = p9.daily_spearman(df, "score", "realized", min_names=int(th["min_names_per_day"]))
        n_days = int(len(ic))
        if n_days:
            metrics["information_coefficient"] = float(ic.mean())
            metrics["ic_hit_rate"] = float((ic > 0).mean())
            metrics["directional_accuracy"] = float(
                compute_metrics(df["score"].to_numpy(), df["realized"].to_numpy()).directional_accuracy)
    elif daily_ic:
        vals = [float(r["ic"]) for r in daily_ic
                if r.get("ic") is not None and math.isfinite(float(r["ic"]))
                and int(r.get("n_names") or 0) >= th["min_names_per_day"]]
        n_days = len(vals)
        if vals:
            metrics["information_coefficient"] = sum(vals) / len(vals)
            metrics["ic_hit_rate"] = sum(1 for v in vals if v > 0) / len(vals)
    else:
        return _not_evaluated("no outcomes are known yet")
    if n_days < th["min_days"]:
        return _not_evaluated(f"{n_days} scored days with outcomes < {int(th['min_days'])} required",
                              n_days=n_days, metrics=metrics)
    judged, failures, missing = {}, [], []
    for gid in ("G04_directional_accuracy", "G05_information_coefficient", "G06_ic_consistency"):
        spec = gate_cfg.gate(gid)
        try:
            st, observed, reason = gates._EVALUATORS[gid](metrics, spec.thresholds, gate_cfg)
        except gates._NotEvaluated as e:
            st, observed, reason = gates.NOT_EVALUATED, {}, str(e)
            missing.append(gid)
        judged[gid] = {"status": st, "thresholds": dict(spec.thresholds), "observed": observed, "reason": reason}
        if st == gates.FAIL:
            failures.append(reason)
    st = BREACH if failures else WARN if missing else OK
    return {"status": st, "n_days": n_days, "metrics": metrics, "gates": judged,
            "definitions": "ml.phase9_ic.daily_spearman, ml.evaluate.compute_metrics; ml.governance.gates G04-G06",
            "reason": "; ".join(failures) if failures else
                      ("rolling metrics meet the gate minimums" if not missing
                       else "not evaluated: " + ", ".join(missing))}


def check_operational(src: Optional[OperationalSource], th: dict) -> dict:
    stats = src.prediction_stats() if src is not None else None
    if not stats:
        return _not_evaluated("the app records no prediction latency or error counts for this window")
    n, errors, p95 = stats.get("requests"), stats.get("errors"), stats.get("p95_ms")
    out = {"requests": n, "errors": errors if errors is not None else "not_recorded",
           "p95_ms": p95 if p95 is not None else "not_recorded", "source": stats.get("source")}
    if not n or n < th["min_requests"]:
        return _not_evaluated(f"{n or 0} requests < {int(th['min_requests'])} required", **out)
    states = []
    if p95 is not None:
        states.append(_band(float(p95), th["warn_p95_ms"], th["breach_p95_ms"]))
    if errors is not None:
        out["error_rate"] = round(errors / n, 6)
        states.append(_band(errors / n, th["warn_error_rate"], th["breach_error_rate"]))
    if not states:
        return _not_evaluated("neither latency nor errors are recorded", **out)
    st = max(states, key=(OK, WARN, BREACH).index)
    if st == OK and len(states) < 2:
        st = WARN
    return {"status": st, **out, "reason": f"p95 {out['p95_ms']} ms, errors {out['errors']} of {n} requests"}


# Which proposal a breached check asks for, most serious first.
_PROPOSAL_FOR = (("realized_quality", "rollback"), ("operational", "rollback"), ("input_drift", "retrain"),
                 ("prediction_drift", "retrain"), ("freshness", "data_source_change"),
                 ("coverage", "data_source_change"), ("data_quality", "data_source_change"))


def _proposal_kind(db: Session, model_name: str, breached: list) -> tuple:
    for check, kind in _PROPOSAL_FOR:
        if check in breached:
            if kind == "rollback" and len(registry.promotion_stack(db, model_name)) < 2:
                return check, "retrain"            # nothing to roll back to
            return check, kind
    raise AssertionError("no breached check")


def run(db: Session, model_name: str, inputs: MonitoringInputs, *, trigger: str = "cli",
        config: Optional[MonitoringConfig] = None, gate_config: Optional[GateConfig] = None,
        now: Optional[datetime] = None, open_proposals: bool = True) -> dict:
    """Run every check for the live version of ``model_name``, store the
    report and its audit entry, and open a proposal on a breach. Returns
    {"report": {...}, "proposal": {...} | None}."""
    cfg = config or load_monitoring_config()
    now = now or datetime.now(timezone.utc)
    if gate_config is None:
        try:
            from ml.governance.config import load_config
            gate_config = load_config()
        except Exception:  # noqa: BLE001  (the realized-quality check then says why it did not run)
            gate_config = None
    decision = serving.resolve(db, model_name)
    th = cfg.thresholds
    checks: dict = {}
    dataset_ref = ({"status": "recorded", **inputs.dataset_ref} if inputs.dataset_ref
                   else dict(lineage.NOT_RECORDED))
    if not decision.servable:
        status = NO_LIVE_MODEL
        reasons = [f"no governed live version: {decision.status} ({decision.reason})"]
        version_id, training_ref = decision.version_id, dict(lineage.NOT_RECORDED)
    else:
        from app.models.ml_governance import MLModelVersionRecord
        rec = db.get(MLModelVersionRecord, decision.version_id)
        version_id = rec.version_id
        training_ref = lineage.dataset_manifest(rec.data_snapshots)
        checks = {
            "freshness": check_freshness(inputs.data_health, th["freshness"], now),
            "coverage": check_coverage(inputs.data_health, th["coverage"]),
            "data_quality": check_data_quality(inputs.data_health, th["data_quality"]),
            "input_drift": check_input_drift(inputs.training_features, inputs.serving_features,
                                             list(rec.feature_list or []), th["input_drift"]),
            "prediction_drift": check_prediction_drift(inputs.reference_scores, inputs.recent_scores,
                                                       th["prediction_drift"]),
            "realized_quality": check_realized_quality(inputs.scored_outcomes, inputs.daily_ic,
                                                       th["realized_quality"], gate_config),
            "operational": check_operational(inputs.operational, th["operational"]),
        }
        breached = [k for k in CHECKS if checks[k]["status"] == BREACH]
        soft = [k for k in CHECKS if checks[k]["status"] in (WARN, NOT_EVALUATED)]
        status = BREACH if breached else WARN if soft else OK
        reasons = [f"{k}: {checks[k]['status']}: {checks[k]['reason']}" for k in CHECKS if checks[k]["status"] != OK]
        reasons = reasons or ["every check is ok"]

    metrics = gates._normalise({"checks": checks, "serving": decision.public(),
                                "training_dataset_manifest": training_ref, "notes": list(inputs.notes)})
    thresholds = gates._normalise({"monitoring": th, "monitoring_config_status": cfg.status,
                                   "gate_minimums": ({g: gate_config.gate(g).thresholds for g in (
                                       "G04_directional_accuracy", "G05_information_coefficient",
                                       "G06_ic_consistency")} if gate_config else None)})
    fields = {"model_name": model_name, "version_id": version_id, "created_at": registry._iso(now),
              "created_by": ACTOR.id, "trigger": trigger, "status": status, "dataset_ref": dataset_ref,
              "monitoring_config_sha256": cfg.sha256,
              "gate_config_sha256": gate_config.sha256 if gate_config else None, "metrics": metrics,
              "thresholds": thresholds, "reasons": reasons}
    digest = sha256_json(fields)
    report_id = f"mon-{now.strftime('%Y%m%dT%H%M%S')}-{digest[:10]}"
    try:
        entry = registry._append(
            db, event_type="monitoring_report", model_name=model_name, version_id=version_id, actor=ACTOR.id,
            trigger=trigger, inputs={"report_id": report_id, "dataset_ref": dataset_ref,
                                     "monitoring_config_sha256": cfg.sha256},
            outcome={"status": status, "reasons": reasons, "report_sha256": digest})
        db.add(MLMonitoringReport(report_id=report_id, **{**fields, "created_at": now}, audit_seq=entry.seq,
                                  report_sha256=digest))
        db.commit()
    except Exception:
        db.rollback()
        raise

    proposal = None
    if status == BREACH and open_proposals:
        check, kind = _proposal_kind(db, model_name, breached)
        existing = proposals.open_for(db, model_name=model_name, kind=kind, opened_by=ACTOR.id)
        if existing is None:
            prop = proposals.open_proposal(
                db, kind=kind, model_name=model_name, actor=ACTOR, trigger=trigger,
                summary=f"Monitoring breach on {model_name} {version_id}: {check}",
                reason="; ".join(r for r in reasons if ": breach: " in r)[:2000],
                payload={"breached_checks": breached, "live_version": version_id},
                monitoring_report_id=report_id)
            pid, opened = prop.proposal_id, True
        else:
            pid, opened = existing.proposal_id, False
        attached = False
        if proposals.status(db, pid) in (proposals.OPENED, proposals.EVIDENCE):
            proposals.attach_evidence(db, pid, actor=ACTOR, trigger=trigger, kind="justification",
                                      reference=f"monitoring_report:{report_id}",
                                      details={"report_status": status, "breached_checks": breached})
            attached = True
        proposal = {"proposal_id": pid, "kind": kind, "opened": opened, "evidence_attached": attached,
                    "status": proposals.status(db, pid)}
    return {"report": report_dict(db.get(MLMonitoringReport, report_id)), "proposal": proposal}


def report_dict(r: MLMonitoringReport) -> dict:
    return {"report_id": r.report_id, "model_name": r.model_name, "version_id": r.version_id,
            "created_at": registry._iso(r.created_at), "created_by": r.created_by, "trigger": r.trigger,
            "status": r.status, "dataset_ref": r.dataset_ref,
            "monitoring_config_sha256": r.monitoring_config_sha256, "gate_config_sha256": r.gate_config_sha256,
            "metrics": r.metrics, "thresholds": r.thresholds, "reasons": r.reasons, "audit_seq": r.audit_seq,
            "report_sha256": r.report_sha256}


def latest_report(db: Session, model_name: Optional[str] = None) -> Optional[dict]:
    q = db.query(MLMonitoringReport)
    if model_name:
        q = q.filter(MLMonitoringReport.model_name == model_name)
    r = q.order_by(MLMonitoringReport.created_at.desc(), MLMonitoringReport.audit_seq.desc()).first()
    return report_dict(r) if r else None


def list_reports(db: Session, model_name: Optional[str] = None, limit: int = 20) -> list:
    q = db.query(MLMonitoringReport)
    if model_name:
        q = q.filter(MLMonitoringReport.model_name == model_name)
    rows = q.order_by(MLMonitoringReport.created_at.desc(), MLMonitoringReport.audit_seq.desc()).limit(limit).all()
    return [{k: v for k, v in report_dict(r).items() if k not in ("metrics", "thresholds")} for r in rows]


def inputs_from_shadow_history(history_dir: Path | str, *, recent_days: int = 5) -> dict:
    """Score distributions and realized daily IC from the shadow scorer's
    history files (``ml.shadow_scorer`` writes one JSON per score date, and
    fills in ``ic`` once the forward window has closed). Returns keyword
    arguments for ``MonitoringInputs``."""
    import json
    recs = [json.loads(f.read_text()) for f in sorted(Path(history_dir).glob("*.json"))]
    recs.sort(key=lambda r: r["score_date"])
    def scores(rs):
        return [float(s["score"]) for r in rs for s in r.get("scores") or [] if s.get("score") is not None]
    out: dict = {"daily_ic": [r["ic"] for r in recs if isinstance(r.get("ic"), dict)]}
    if len(recs) > recent_days:
        out["reference_scores"], out["recent_scores"] = scores(recs[:-recent_days]), scores(recs[-recent_days:])
    panels = sorted({r.get("panel_sha256") for r in recs if r.get("panel_sha256")})
    if recs and len(panels) == 1:
        out["dataset_ref"] = {"id": f"shadow_history:{recs[-1].get('model_id')}", "sha256": panels[0],
                              "kind": "pit_panel"}
    return out
