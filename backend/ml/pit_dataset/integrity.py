"""End-to-end integrity and leakage gate for a built dataset, and its governance evidence.

``evaluate_dataset_integrity(dataset, manifest, md)`` re-derives every rule from
the pinned stores (it does not trust the builder that produced the dataset) and
returns, per check, ``pass`` / ``fail`` / ``not_evaluated`` with reasons:

    key_integrity                 unique, non-null (security_id, signal_date); signal dates are sessions
    universe_membership           every row is a point-in-time universe member on its signal date
    feature_timing                every feature value has an availability time no later than its cutoff
    label_timing                  every label window starts after its signal and ends by the knowledge date
    snapshot_consistency          manifest, dataset and stores describe the same pinned snapshot and rows
    quality_exclusion_compliance  no row touches an open blocking quality event
    survivorship                  the universe provably contains members that later ended
    terminal_outcomes_resolved    no row was dropped because a delisting outcome is unavailable
    reproducible_code             the manifest names a clean git commit of the algorithms

A check that could not be run (no market-data service, no manifest) is
``not_evaluated``, which never authorizes anything.

Informational, never blocking: ``unconfirmed_action_labels`` reports how many
labels (and what share) rest on reported dividends the prices cannot confirm,
and the largest error bound among them.

Two authorization levels, the second strictly stronger:

    authorized_for_research   the first six checks pass
    authorized_for_training   all nine pass

Why the last three are training-only: research may look at a short window that
happens to hold no delisting, or at a working tree; a model must not be fitted
to labels from which failed companies were dropped (``terminal_outcomes_resolved``),
on a universe that cannot show it holds them (``survivorship``), by code nobody
can name (``reproducible_code``).

Governance evidence (``gate_evidence``)
---------------------------------------
* ``leakage`` for gate G02: ``ml.governance.adapters.timing_audit`` over the
  dataset's own availability times and label windows. ``placebo_ic`` is
  EXPLICITLY ABSENT: a placebo IC is measured on a model's predictions (see
  ``ml.gate_pipeline.placebo_ic``) and a dataset has none, so it cannot be
  computed honestly here. The bundle says so in ``data_flags.notes``
  (``PLACEBO_IC_ABSENT``), and G02 stays ``not_evaluated`` until a caller with
  predictions merges a measured ``leakage.placebo_ic``.
* ``universe`` for gate G03: ``universe_from_snapshots`` over the point-in-time
  universe of every signal date, with the rows of the dataset as the targets
  and each member's status read on the snapshot's knowledge date.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd

from data.security_master.market_data import PointInTimeMarketData
from data.security_master.snapshot import SnapshotIntegrityError, SnapshotStore
from ml.governance import adapters as gov
from ml.pit_dataset import timing
from ml.pit_dataset.adapter import (CHECK_FEATURES, CHECK_KEYS, CHECK_LABELS, CHECK_QUALITY, CHECK_UNIVERSE,
                                    ROW_CHECKS, BuiltDataset, find_violations)
from ml.pit_dataset.features import feature_specs
from ml.pit_dataset.labels import FLAGGED_REASONS
from ml.pit_dataset.manifest import DatasetManifest
from ml.pit_dataset.universe import PointInTimeUniverse, SecurityClassifier

PASS, FAIL, NOT_EVALUATED = "pass", "fail", "not_evaluated"

PLACEBO_IC_ABSENT = ("leakage.placebo_ic is absent: a placebo IC is measured on a model's predictions and a "
                     "dataset has none; G02 needs it from the caller that has predictions")

CHECK_SNAPSHOT = "snapshot_consistency"
CHECK_SURVIVORSHIP = "survivorship"
CHECK_TERMINAL = "terminal_outcomes_resolved"
CHECK_CODE = "reproducible_code"

RESEARCH_CHECKS: Tuple[str, ...] = (CHECK_KEYS, CHECK_UNIVERSE, CHECK_FEATURES, CHECK_LABELS, CHECK_SNAPSHOT,
                                    CHECK_QUALITY)
TRAINING_CHECKS: Tuple[str, ...] = RESEARCH_CHECKS + (CHECK_SURVIVORSHIP, CHECK_TERMINAL, CHECK_CODE)

LEVEL_NONE, LEVEL_RESEARCH, LEVEL_TRAINING = "none", "research", "training"


@dataclass(frozen=True)
class Check:
    id: str
    status: str
    reasons: Tuple[str, ...]
    observed: Dict[str, Any]


@dataclass(frozen=True)
class IntegrityReport:
    checks: Tuple[Check, ...]
    manifest_hash: Optional[str]
    content_hash: str
    evidence: Dict[str, Any]              # governance sections that could be produced
    informational: Dict[str, Any]         # reported, never blocking

    def check(self, check_id: str) -> Check:
        return next(c for c in self.checks if c.id == check_id)

    def _all_pass(self, ids: Sequence[str]) -> bool:
        return all(self.check(i).status == PASS for i in ids)

    @property
    def authorized_for_research(self) -> bool:
        return self._all_pass(RESEARCH_CHECKS)

    @property
    def authorized_for_training(self) -> bool:
        return self._all_pass(TRAINING_CHECKS)

    @property
    def level(self) -> str:
        if self.authorized_for_training:
            return LEVEL_TRAINING
        return LEVEL_RESEARCH if self.authorized_for_research else LEVEL_NONE

    def blocking(self, level: str = LEVEL_TRAINING) -> List[str]:
        ids = TRAINING_CHECKS if level == LEVEL_TRAINING else RESEARCH_CHECKS
        return [f"{c.id}: {c.status}" + (f" ({c.reasons[0]})" if c.reasons else "")
                for c in self.checks if c.id in ids and c.status != PASS]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "manifest_hash": self.manifest_hash, "content_hash": self.content_hash, "level": self.level,
            "authorized_for_research": self.authorized_for_research,
            "authorized_for_training": self.authorized_for_training,
            "research_checks": list(RESEARCH_CHECKS), "training_checks": list(TRAINING_CHECKS),
            "checks": [{"id": c.id, "status": c.status, "reasons": list(c.reasons), "observed": c.observed}
                       for c in self.checks],
            "informational": self.informational,
        }


# ---------------------------------------------------------------------------
# Governance evidence
# ---------------------------------------------------------------------------

def timing_audit_rows(dataset: BuiltDataset, md: PointInTimeMarketData) -> List[Dict[str, Any]]:
    """The dataset as rows for ``ml.governance.adapters.timing_audit``.

    One audit row per (dataset row, cutoff kind): features that must be known
    by the close of the signal session are compared with that close, features
    that must be known before the open (SEC filings) with 09:30 ET. Each audit
    row carries the label window's start, the close of the entry session."""
    cal = md.calendar
    kinds: Dict[str, List[str]] = {}
    for spec in feature_specs(list(dataset.feature_names)):
        kinds.setdefault(spec.cutoff, []).append(spec.name)
    table = dataset.table.to_dict("records")
    avail = dataset.availability.to_dict("records")
    rows: List[Dict[str, Any]] = []
    for row, times in zip(table, avail):
        t, entry = row["signal_date"], row["entry_session"]
        label_start = None
        if isinstance(entry, date) and cal.is_session(entry):
            label_start = timing.iso(timing.session_close(cal, entry))
        for kind, names in kinds.items():
            present = {n: times[n] for n in names if not pd.isna(row[n])}
            if kind != timing.CUTOFF_SESSION_CLOSE and not present:
                continue
            rows.append({"decision_time": timing.iso(timing.cutoff_time(cal, t, kind)),
                         "feature_available_at": {n: (None if pd.isna(v) else v) for n, v in present.items()},
                         "label_start": label_start})
    return rows


def leakage_evidence(dataset: BuiltDataset, md: PointInTimeMarketData) -> Dict[str, Any]:
    """The ``leakage`` section, with ``placebo_ic`` explicitly absent (see the module docstring)."""
    return {"leakage": gov.timing_audit(timing_audit_rows(dataset, md)),
            "data_flags": {"notes": [PLACEBO_IC_ABSENT]}}


def universe_evidence(dataset: BuiltDataset, md: PointInTimeMarketData, *,
                      classifier: Optional[SecurityClassifier] = None) -> Dict[str, Any]:
    """The ``universe`` section (and its data flags), recomputed from the pinned stores."""
    universe = PointInTimeUniverse(md, dataset.config.universe, classifier=classifier)
    dates = sorted(set(dataset.table["signal_date"])) or list(dataset.signal_dates)
    targets: Dict[date, List[str]] = {t: [] for t in dates}
    for sid, t in dataset.keys:
        targets[t].append(sid)
    snapshots = [universe.outcome_snapshot(t) for t in dates]
    source = (f"ml.pit_dataset:{dataset.config.universe.name}@{dataset.config.universe.version}"
              f"/snapshot:{md.snapshot_id[:12]}")
    return gov.universe_from_snapshots(snapshots, targets_by_date=targets, source=source)


def gate_evidence(dataset: BuiltDataset, md: PointInTimeMarketData, *,
                  classifier: Optional[SecurityClassifier] = None) -> Dict[str, Any]:
    """Evidence bundle for governance gates G02 (leakage) and G03 (survivorship / universe)."""
    return gov.merge(leakage_evidence(dataset, md), universe_evidence(dataset, md, classifier=classifier))


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------

def _row_checks(dataset: BuiltDataset, md: Optional[PointInTimeMarketData],
                classifier: Optional[SecurityClassifier]) -> Dict[str, Check]:
    if md is None:
        why = ("no point-in-time market data service was supplied: the rule cannot be re-derived",)
        return {c: Check(c, NOT_EVALUATED, why, {}) for c in ROW_CHECKS}
    violations = find_violations(dataset.table, dataset.availability, md=md, config=dataset.config,
                                 feature_names=dataset.feature_names, label_column=dataset.label_column,
                                 classifier=classifier)
    by_check: Dict[str, List[str]] = {c: [] for c in ROW_CHECKS}
    for v in violations:
        by_check[v.check].append(f"[{v.code}] {v.detail}")
    out: Dict[str, Check] = {}
    blocked = bool(by_check[CHECK_KEYS])
    for c in ROW_CHECKS:
        if by_check[c]:
            out[c] = Check(c, FAIL, tuple(by_check[c]), {"violations": len(by_check[c])})
        elif blocked and c != CHECK_KEYS:
            out[c] = Check(c, NOT_EVALUATED, ("the keys are not sound, so rows cannot be checked",), {})
        else:
            out[c] = Check(c, PASS, (), {"rows": int(len(dataset.table)), "violations": 0})
    return out


def _snapshot_check(dataset: BuiltDataset, manifest: Optional[DatasetManifest],
                    md: Optional[PointInTimeMarketData]) -> Check:
    if manifest is None or md is None:
        return Check(CHECK_SNAPSHOT, NOT_EVALUATED, ("a manifest and the market data service are both needed",), {})
    body, problems = manifest.body, []
    if manifest.snapshot_id != md.snapshot_id:
        problems.append(f"the manifest pins snapshot {manifest.snapshot_id[:12]}, the service reads "
                        f"{md.snapshot_id[:12]}")
    if dataset.snapshot_id != manifest.snapshot_id:
        problems.append("the dataset was built from another snapshot than its manifest names")
    if body["snapshot"]["knowledge_date"] != md.knowledge_date.isoformat():
        problems.append("the manifest's knowledge date is not the snapshot's")
    if body["snapshot"]["calendar_version"] != md.manifest.calendar_version:
        problems.append("the manifest's calendar version is not the snapshot's")
    if dataset.content_hash != manifest.content_hash:
        problems.append(f"the dataset's rows hash to {dataset.content_hash[:12]}, the manifest records "
                        f"{manifest.content_hash[:12]}: the table was changed after it was built")
    if body["rows"]["n_rows"] != len(dataset.table):
        problems.append(f"the manifest records {body['rows']['n_rows']} rows, the table has {len(dataset.table)}")
    if body["config_hash"] != dataset.config.config_hash():
        problems.append("the dataset's config is not the one its manifest records")
    try:
        SnapshotStore(md.pinned.session, calendar=md.calendar).verify(md.manifest)
    except SnapshotIntegrityError as e:
        problems.append(f"the stores no longer reproduce the snapshot: {e}")
    observed = {"snapshot_id": md.snapshot_id, "content_hash": dataset.content_hash}
    return Check(CHECK_SNAPSHOT, FAIL if problems else PASS, tuple(problems), observed)


def evaluate_dataset_integrity(dataset: BuiltDataset, manifest: Optional[DatasetManifest],
                               md: Optional[PointInTimeMarketData] = None, *,
                               classifier: Optional[SecurityClassifier] = None) -> IntegrityReport:
    """Run every check and state the two authorization levels. See the module docstring."""
    checks = _row_checks(dataset, md, classifier)
    checks[CHECK_SNAPSHOT] = _snapshot_check(dataset, manifest, md)
    evidence: Dict[str, Any] = {}

    # Feature timing must have something to check, and agree with the governance audit.
    if md is not None and checks[CHECK_KEYS].status == PASS:
        audit = gov.timing_audit(timing_audit_rows(dataset, md))
        evidence = gov.merge(evidence, {"leakage": audit, "data_flags": {"notes": [PLACEBO_IC_ABSENT]}})
        feat, lab = checks[CHECK_FEATURES], checks[CHECK_LABELS]
        if audit["features_checked"] < 1 and feat.status == PASS:
            checks[CHECK_FEATURES] = Check(CHECK_FEATURES, NOT_EVALUATED,
                                           ("no feature value was present to check",), dict(audit))
        elif feat.status == PASS and audit["feature_timing_violations"]:
            checks[CHECK_FEATURES] = Check(
                CHECK_FEATURES, FAIL, (f"the timing audit counts {audit['feature_timing_violations']} feature "
                                       "value(s) available after the decision time",), dict(audit))
        elif feat.status == PASS:
            checks[CHECK_FEATURES] = Check(CHECK_FEATURES, PASS, (), dict(audit))
        if lab.status == PASS and audit["label_timing_violations"]:
            checks[CHECK_LABELS] = Check(
                CHECK_LABELS, FAIL, (f"the timing audit counts {audit['label_timing_violations']} label window(s) "
                                     "starting at or before the decision time",), dict(audit))
        elif lab.status == PASS:
            checks[CHECK_LABELS] = Check(CHECK_LABELS, PASS, (), dict(audit))

    # Survivorship: the universe must show members that later ended.
    if md is None or checks[CHECK_KEYS].status != PASS:
        checks[CHECK_SURVIVORSHIP] = Check(CHECK_SURVIVORSHIP, NOT_EVALUATED,
                                           ("the universe cannot be re-derived",), {})
    else:
        bundle = universe_evidence(dataset, md, classifier=classifier)
        evidence = gov.merge(evidence, bundle)
        u = bundle["universe"]
        observed = {k: u[k] for k in ("point_in_time", "n_securities", "n_delisted", "status_counts")}
        reasons = []
        if not u["point_in_time"]:
            reasons.append("rows are not all point-in-time universe members: "
                           + "; ".join((bundle.get("data_flags") or {}).get("notes") or []))
        if u["n_delisted"] < 1:
            reasons.append(f"none of the {u['n_securities']} universe member(s) is delisted, acquired or bankrupt "
                           f"as of {u['status_as_of']}: it cannot be shown that inactive members are included")
        checks[CHECK_SURVIVORSHIP] = Check(CHECK_SURVIVORSHIP, FAIL if reasons else PASS, tuple(reasons), observed)

    flagged = [e for e in dataset.excluded if e.flagged]
    checks[CHECK_TERMINAL] = Check(
        CHECK_TERMINAL, FAIL if flagged else PASS,
        tuple(f"({e.security_id}, {e.signal_date}) has no label: {e.reason} ({e.detail})" for e in flagged[:50]),
        {"flagged_rows": len(flagged), "reasons": sorted(FLAGGED_REASONS)})

    if manifest is None:
        checks[CHECK_CODE] = Check(CHECK_CODE, NOT_EVALUATED, ("no manifest",), {})
    else:
        algo = manifest.body["algorithms"]
        commit, dirty = algo.get("git_commit"), algo.get("git_dirty")
        reasons = []
        if not (isinstance(commit, str) and len(commit) == 40 and all(c in "0123456789abcdef" for c in commit)):
            reasons.append(f"the manifest names no git commit of the algorithms ({commit!r})")
        if dirty is not False:
            reasons.append("the working tree was not clean (or its state is unknown) when the dataset was built")
        checks[CHECK_CODE] = Check(CHECK_CODE, FAIL if reasons else PASS, tuple(reasons),
                                   {"git_commit": commit, "git_dirty": dirty})

    ordered = tuple(checks[c] for c in TRAINING_CHECKS)
    return IntegrityReport(ordered, manifest.manifest_hash if manifest is not None else None,
                           dataset.content_hash, evidence, {"unconfirmed_action_labels": unconfirmed_labels(dataset)})


def unconfirmed_labels(dataset: BuiltDataset) -> Dict[str, Any]:
    """How many labels rest on reported dividends the prices cannot confirm. Informational."""
    t = dataset.table
    n = int(len(t))
    flag = t["label_rests_on_unconfirmed_actions"].astype(bool) if n else pd.Series(dtype=bool)
    k = int(flag.sum()) if n else 0
    bounds = t.loc[flag, "label_unconfirmed_error_bound"].astype(float) if k else pd.Series(dtype=float)
    return {"n_labels": n, "n_on_unconfirmed_actions": k, "share": (k / n) if n else None,
            "max_error_bound": float(bounds.max()) if k else None, "blocking": False}


__all__ = ["CHECK_CODE", "CHECK_SNAPSHOT", "CHECK_SURVIVORSHIP", "CHECK_TERMINAL", "Check", "FAIL",
           "IntegrityReport", "LEVEL_NONE", "LEVEL_RESEARCH", "LEVEL_TRAINING", "NOT_EVALUATED", "PASS",
           "PLACEBO_IC_ABSENT", "RESEARCH_CHECKS", "TRAINING_CHECKS", "evaluate_dataset_integrity",
           "gate_evidence", "leakage_evidence", "timing_audit_rows", "universe_evidence", "unconfirmed_labels"]
