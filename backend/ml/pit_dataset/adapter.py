"""The strict canonical dataset adapter: one modelling table keyed by (security_id, signal_date).

``build_dataset(md, signal_dates, ...)`` is the only way the canonical table is
produced. For each signal date ``t`` (a session, decided at its close):

1. the point-in-time universe of ``t`` (``PointInTimeUniverse.on``);
2. for each member, the predictive view at ``t`` -> price/volume features, and
   (when a ``SecFilingSource`` is given) the SEC-filing features joined through
   the member's security ID with ``available_at`` no later than the feature's cutoff;
3. the label from the realized view for the entry and exit sessions of ``t``.

Every join is an as-of join with an explicit knowledge cutoff, by security ID:
bars dated ``<= t``; corporate actions, identifier mappings and status evidence
known ``<= t``; filings available ``<= 09:30 ET`` on ``t``. No join is made on a
ticker and none can pull a later row. The label is the one place that reads
later data, and it does so only through the realized view.

Nothing is dropped silently. A candidate that does not become a row is recorded
in ``BuiltDataset.excluded`` with its stage and reason:

    universe   the reasons of ``ml.pit_dataset.universe``
    quality    open_quality_exclusion (an open blocking event overlaps the feature
               window) | feature_window_not_covered (a session of the window has
               no raw-bar coverage; unknown is not covered)
    label      the reasons of ``ml.pit_dataset.labels``

Strict
------
``assert_strict`` re-derives every rule from the stores and RAISES
``StrictDatasetError`` instead of tolerating: a duplicate or null key, a signal
date that is not a session, a row outside the universe of its date, a feature
value whose availability time is missing or later than its cutoff, a label
whose window does not start after the signal or is not fully in the past
relative to the snapshot's knowledge date, a label value (or its unconfirmed-action
columns) that the realized view does not reproduce for that row, and any row
touching an open quality exclusion. ``build_dataset`` runs it on its own output before returning, and it
can be run on any table that claims to be canonical.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd
from sqlalchemy.orm import Session

from data.security_master.market_data import PointInTimeMarketData
from data.security_master.quality import CoverageKind
from data.security_master.snapshot import SnapshotStore
from data.security_master.trading_calendar import RULESET
from ml.pit_dataset import timing
from ml.pit_dataset.config import DatasetConfig, load_dataset_config
from ml.pit_dataset.features import (FEATURE_SET_VERSION, PRICE_VOLUME_FEATURES, FeatureValues, SecFilingSource,
                                     feature_specs, price_volume_features, sec_filing_features)
from ml.pit_dataset.labels import (FLAGGED_REASONS, execution_convention, execution_record, label_sessions,
                                   next_close_label)
from ml.pit_dataset.manifest import (MANIFEST_SCHEMA, DatasetManifest, dataset_content_hash, resolve_git_commit,
                                     source_hashes)
from ml.pit_dataset.universe import PointInTimeUniverse, SecurityClassifier, UniverseOnDate
from ml.research_backtest.config import BacktestConfig

KEY_COLUMNS = ["security_id", "signal_date"]
META_COLUMNS = ["entry_session", "exit_session", "exit_bar_date", "label_includes_terminal",
                "label_terminal_basis", "label_rests_on_unconfirmed_actions", "label_unconfirmed_error_bound",
                "feature_window_start"]
# Relative tolerance when the strict check recomputes a label from the realized view.
LABEL_RECOMPUTE_RTOL = 1e-9

STAGE_UNIVERSE, STAGE_QUALITY, STAGE_LABEL = "universe", "quality", "label"

CHECK_KEYS = "key_integrity"
CHECK_UNIVERSE = "universe_membership"
CHECK_FEATURES = "feature_timing"
CHECK_LABELS = "label_timing"
CHECK_QUALITY = "quality_exclusion_compliance"
ROW_CHECKS = (CHECK_KEYS, CHECK_UNIVERSE, CHECK_FEATURES, CHECK_LABELS, CHECK_QUALITY)


class StrictDatasetError(RuntimeError):
    """A table is not a canonical point-in-time dataset. ``violations`` lists every finding."""

    def __init__(self, violations: Sequence["Violation"]) -> None:
        self.violations: Tuple[Violation, ...] = tuple(violations)
        first = self.violations[0]
        super().__init__(f"{len(self.violations)} violation(s); first: [{first.code}] {first.detail}")

    @property
    def codes(self) -> Tuple[str, ...]:
        return tuple(dict.fromkeys(v.code for v in self.violations))


class ManifestMismatch(RuntimeError):
    """A rebuild did not reproduce the manifest it was asked to reproduce."""


@dataclass(frozen=True)
class Violation:
    check: str          # one of ROW_CHECKS
    code: str
    detail: str


@dataclass(frozen=True)
class ExcludedRow:
    security_id: str
    signal_date: date
    stage: str
    reason: str
    detail: str

    @property
    def flagged(self) -> bool:
        return self.stage == STAGE_LABEL and self.reason in FLAGGED_REASONS


@dataclass(frozen=True)
class BuiltDataset:
    table: pd.DataFrame                    # KEY + META + label + features, sorted by (signal_date, security_id)
    availability: pd.DataFrame             # KEY + one ISO-8601 UTC time (or None) per feature
    feature_names: Tuple[str, ...]
    label_column: str
    horizon: int
    signal_dates: Tuple[date, ...]
    excluded: Tuple[ExcludedRow, ...]
    universe: Dict[date, UniverseOnDate]
    notes: Dict[str, int]
    config: DatasetConfig
    execution: BacktestConfig
    snapshot_id: str
    knowledge_date: date
    sec_source_hash: Optional[str]
    manifest: Optional[DatasetManifest] = None

    @property
    def content_hash(self) -> str:
        return dataset_content_hash(self.table, self.availability,
                                    ((e.security_id, e.signal_date, e.stage, e.reason) for e in self.excluded))

    @property
    def keys(self) -> List[Tuple[str, date]]:
        return list(zip(self.table["security_id"], self.table["signal_date"]))

    def exclusion_counts(self) -> Dict[str, Dict[str, int]]:
        out: Dict[str, Dict[str, int]] = {}
        for e in self.excluded:
            stage = out.setdefault(e.stage, {})
            stage[e.reason] = stage.get(e.reason, 0) + 1
        return {s: dict(sorted(r.items())) for s, r in sorted(out.items())}

    def excluded_for(self, reason: str) -> List[ExcludedRow]:
        return [e for e in self.excluded if e.reason == reason]

    @property
    def flagged(self) -> List[ExcludedRow]:
        return [e for e in self.excluded if e.flagged]


# ---------------------------------------------------------------------------
# Quality exclusions
# ---------------------------------------------------------------------------

def feature_window_problems(md: PointInTimeMarketData, security_id: str, window_start: Optional[date],
                            signal_date: date, *, require_coverage: bool) -> List[Tuple[str, str]]:
    """Open blocking events (and, when required, uncovered sessions) of the look-back
    window [window_start, signal_date], as the snapshot knows them."""
    start = window_start or signal_date
    answer = md.quality(security_id, start, signal_date)
    out = [("open_quality_exclusion", f"{e.event_type.value} {e.start}..{e.end} (event {e.id}) overlaps the "
                                      f"feature window {start}..{signal_date}: {e.reason}")
           for e in answer.blocking_events]
    if require_coverage and answer.uncovered_sessions:
        days = sorted(d for _, d in answer.uncovered_sessions)
        out.append(("feature_window_not_covered", f"{len(days)} session(s) of {start}..{signal_date} without "
                                                  f"raw-bar coverage (first {days[0]})"))
    return out


def label_window_events(md: PointInTimeMarketData, security_id: str, entry: date, last: date) -> List[str]:
    answer = md.pinned.quality.query(security_id, md.manifest.price_source, entry, last, as_of=md.knowledge_date,
                                     kinds=(CoverageKind.RAW_BARS, CoverageKind.ACTION_RECONCILIATION))
    return [f"{e.event_type.value} {e.start}..{e.end} (event {e.id}) overlaps the holding period {entry}..{last}"
            for e in answer.blocking_events]


def open_quality_exclusions(md: PointInTimeMarketData) -> List[Dict[str, Any]]:
    """Every open blocking quality event of the snapshot's securities, as of its knowledge date."""
    out: List[Dict[str, Any]] = []
    for sid in md.manifest.universe.security_ids:
        for e in md.pinned.quality.events(sid, source=md.manifest.price_source, as_of=md.knowledge_date,
                                          open_only=True):
            if e.blocking:
                out.append({"event_id": e.id, "security_id": sid, "event_type": e.event_type.value,
                            "start": e.start.isoformat(), "end": e.end.isoformat(),
                            "known_at": e.known_at.isoformat(), "reason": e.reason})
    return sorted(out, key=lambda r: (r["security_id"], r["start"], r["event_id"]))


# ---------------------------------------------------------------------------
# Strict verification
# ---------------------------------------------------------------------------

def _is_null(v: Any) -> bool:
    try:
        return v is None or bool(pd.isna(v))
    except (TypeError, ValueError):
        return False


def find_violations(table: pd.DataFrame, availability: pd.DataFrame, *, md: PointInTimeMarketData,
                    config: DatasetConfig, feature_names: Sequence[str], label_column: str,
                    classifier: Optional[SecurityClassifier] = None, limit: int = 200) -> List[Violation]:
    """Every way ``table`` breaks the canonical rules, re-derived from the pinned stores."""
    out: List[Violation] = []

    def add(check: str, code: str, detail: str) -> None:
        if len(out) < limit:
            out.append(Violation(check, code, detail))

    cal, known, horizon = md.calendar, md.knowledge_date, config.label.horizon_sessions
    specs = {s.name: s for s in feature_specs(list(feature_names))}
    required = KEY_COLUMNS + META_COLUMNS + [label_column] + list(feature_names)
    missing = [c for c in required if c not in table.columns]
    if missing:
        return [Violation(CHECK_KEYS, "missing_column", f"table has no column(s) {missing}")]
    if list(availability.columns) != KEY_COLUMNS + list(feature_names):
        return [Violation(CHECK_KEYS, "availability_shape", "availability columns are not KEY + features")]

    keys = list(zip(table["security_id"], table["signal_date"]))
    if keys != list(zip(availability["security_id"], availability["signal_date"])):
        add(CHECK_KEYS, "availability_keys", "availability rows are not keyed like the table rows")
    seen: set = set()
    for sid, t in keys:
        if _is_null(sid) or _is_null(t):
            add(CHECK_KEYS, "null_key", f"null key ({sid!r}, {t!r})")
        elif (sid, t) in seen:
            add(CHECK_KEYS, "duplicate_key", f"duplicate key ({sid}, {t})")
        seen.add((sid, t))
    if any(v.code in ("null_key", "availability_keys") for v in out):
        return out
    for t in sorted({t for _, t in keys}):
        if not isinstance(t, date) or not cal.is_session(t):
            add(CHECK_KEYS, "non_session_signal_date", f"{t!r} is not a trading session")
        elif t > known:
            add(CHECK_KEYS, "signal_after_knowledge_date", f"signal date {t} is after the knowledge date {known}")
    if any(v.check == CHECK_KEYS for v in out):
        return out

    universe = PointInTimeUniverse(md, config.universe, classifier=classifier)
    cutoffs: Dict[Tuple[date, str], str] = {}
    avail_rows = availability.to_dict("records")
    for i, row in enumerate(table.to_dict("records")):
        sid, t = row["security_id"], row["signal_date"]
        on = universe.on(t)
        if sid not in on.member_ids:
            why = on.reason_for(sid) or "not a candidate of the snapshot"
            add(CHECK_UNIVERSE, "outside_universe", f"({sid}, {t}) is not a universe member on its date: {why}")
            continue

        for name in feature_names:
            if _is_null(row[name]):
                continue
            when = avail_rows[i][name]
            kind = specs[name].cutoff
            limit_iso = cutoffs.setdefault((t, kind), timing.iso(timing.cutoff_time(cal, t, kind)))
            if _is_null(when):
                add(CHECK_FEATURES, "feature_without_availability",
                    f"({sid}, {t}) {name} has a value and no availability time")
            elif str(when) > limit_iso:
                add(CHECK_FEATURES, "feature_after_cutoff",
                    f"({sid}, {t}) {name} became available {when}, after its cutoff {limit_iso} ({kind})")

        entry, exit_, value = row["entry_session"], row["exit_session"], row[label_column]
        want_entry, want_exit = label_sessions(md, t, horizon)
        if _is_null(value) or not math.isfinite(float(value)):
            add(CHECK_LABELS, "label_missing", f"({sid}, {t}) has no finite label")
        if _is_null(entry) or _is_null(exit_) or not entry > t:
            add(CHECK_LABELS, "label_not_after_signal",
                f"({sid}, {t}) label window starts {entry}, not after the signal date")
        elif (entry, exit_) != (want_entry, want_exit):
            add(CHECK_LABELS, "label_sessions_mismatch",
                f"({sid}, {t}) label window {entry}..{exit_} is not the next session {want_entry} to "
                f"{horizon} sessions later {want_exit}")
        if not _is_null(exit_) and exit_ > known:
            add(CHECK_LABELS, "label_window_beyond_knowledge",
                f"({sid}, {t}) label window ends {exit_}, after the snapshot's knowledge date {known}")
            continue
        if not _is_null(value) and math.isfinite(float(value)) and (entry, exit_) == (want_entry, want_exit):
            again = next_close_label(md, sid, t, horizon)
            if not again.labelled:
                add(CHECK_LABELS, "label_not_reproduced",
                    f"({sid}, {t}) the realized view gives no label: {again.status} ({again.detail})")
            elif not math.isclose(float(value), again.value, rel_tol=LABEL_RECOMPUTE_RTOL, abs_tol=1e-12):
                add(CHECK_LABELS, "label_not_reproduced",
                    f"({sid}, {t}) label {float(value)!r} is not the realized return {again.value!r}")
            elif (bool(row["label_rests_on_unconfirmed_actions"]) != again.rests_on_unconfirmed_actions
                  or _is_null(row["label_unconfirmed_error_bound"])
                  or not math.isclose(float(row["label_unconfirmed_error_bound"]), again.unconfirmed_error_bound,
                                      rel_tol=LABEL_RECOMPUTE_RTOL, abs_tol=1e-15)):
                add(CHECK_LABELS, "label_not_reproduced",
                    f"({sid}, {t}) the unconfirmed-action columns do not match the realized view "
                    f"({again.rests_on_unconfirmed_actions}, {again.unconfirmed_error_bound!r})")

        window_start = None if _is_null(row["feature_window_start"]) else row["feature_window_start"]
        for code, detail in feature_window_problems(md, sid, window_start, t,
                                                    require_coverage=config.require_feature_window_coverage):
            add(CHECK_QUALITY, code, f"({sid}, {t}) {detail}")
        if not _is_null(entry) and not _is_null(exit_) and t < entry <= exit_:
            last = row["exit_bar_date"] if not _is_null(row["exit_bar_date"]) else exit_
            for detail in label_window_events(md, sid, entry, max(entry, min(last, exit_))):
                add(CHECK_QUALITY, "open_quality_exclusion", f"({sid}, {t}) {detail}")
    return out


def assert_strict(table: pd.DataFrame, availability: pd.DataFrame, *, md: PointInTimeMarketData,
                  config: DatasetConfig, feature_names: Sequence[str], label_column: str,
                  classifier: Optional[SecurityClassifier] = None) -> None:
    """Raise ``StrictDatasetError`` unless the table is a canonical point-in-time dataset."""
    violations = find_violations(table, availability, md=md, config=config, feature_names=feature_names,
                                 label_column=label_column, classifier=classifier)
    if violations:
        raise StrictDatasetError(violations)


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------

def _signal_dates(md: PointInTimeMarketData, signal_dates: Iterable[date]) -> Tuple[date, ...]:
    dates = list(signal_dates)
    if not dates:
        raise ValueError("at least one signal date is required")
    if len(set(dates)) != len(dates):
        raise ValueError("signal dates must be distinct")
    for t in dates:
        if not md.calendar.is_session(t):
            raise ValueError(f"{t} is not a trading session; signals are stamped at a session close")
        if t > md.knowledge_date:
            raise ValueError(f"signal date {t} is after the snapshot's knowledge date {md.knowledge_date}")
    return tuple(sorted(dates))


def build_dataset(md: PointInTimeMarketData, signal_dates: Iterable[date], *,
                  config: Optional[DatasetConfig] = None, execution: Optional[BacktestConfig] = None,
                  sec_source: Optional[SecFilingSource] = None, classifier: Optional[SecurityClassifier] = None,
                  git_commit: Optional[str] = None, git_dirty: Optional[bool] = None) -> BuiltDataset:
    """Build the canonical modelling table over one pinned snapshot, verify it strictly and
    attach its manifest. ``git_commit`` defaults to the HEAD of the checkout the code runs from."""
    config = config or load_dataset_config()
    execution = execution_convention(execution)
    dates = _signal_dates(md, signal_dates)
    horizon = config.label.horizon_sessions
    label_column = config.label.column
    pv_names = list(config.price_volume_features or PRICE_VOLUME_FEATURES)
    feature_names = tuple(pv_names) + (sec_source.feature_names if sec_source is not None else ())
    feature_specs(list(feature_names))
    universe = PointInTimeUniverse(md, config.universe, classifier=classifier)

    rows: List[Dict[str, Any]] = []
    avail: List[Dict[str, Any]] = []
    excluded: List[ExcludedRow] = []
    notes = {"sec_issuer_cik_unresolved": 0}
    for t in dates:
        on = universe.on(t)
        excluded += [ExcludedRow(e.security_id, t, STAGE_UNIVERSE, e.reason, e.detail) for e in on.excluded]
        views = {sid: md.predictive(sid, t) for sid in on.member_ids}
        sec: Dict[str, FeatureValues] = {}
        if sec_source is not None:
            ciks = {}
            for sid in on.member_ids:
                ciks[(sid, t)], why = universe.identity.issuer_cik(sid, t)
                notes["sec_issuer_cik_unresolved"] += 1 if why else 0
            # Cross-sectional SEC features are computed over the whole universe of the date,
            # before any row is dropped for its label, so a label cannot shape a feature.
            sec = {fv.security_id: fv for fv in sec_filing_features(list(views.values()), ciks, sec_source,
                                                                    md.calendar)}
        for sid in on.member_ids:
            pv = price_volume_features(views[sid], md.calendar, pv_names)
            problems = feature_window_problems(md, sid, pv.window_start, t,
                                               require_coverage=config.require_feature_window_coverage)
            if problems:
                excluded.append(ExcludedRow(sid, t, STAGE_QUALITY, problems[0][0],
                                            "; ".join(d for _, d in problems)))
                continue
            label = next_close_label(md, sid, t, horizon, execution=execution)
            if not label.labelled:
                excluded.append(ExcludedRow(sid, t, STAGE_LABEL, label.status, label.detail))
                continue
            values = dict(pv.values)
            times = dict(pv.available_at)
            if sid in sec:
                values.update(sec[sid].values)
                times.update(sec[sid].available_at)
            rows.append({"security_id": sid, "signal_date": t, "entry_session": label.entry_session,
                         "exit_session": label.exit_session, "exit_bar_date": label.exit_bar_date,
                         "label_includes_terminal": bool(label.includes_terminal),
                         "label_terminal_basis": label.terminal_basis,
                         "label_rests_on_unconfirmed_actions": label.rests_on_unconfirmed_actions,
                         "label_unconfirmed_error_bound": label.unconfirmed_error_bound,
                         "feature_window_start": pv.window_start,
                         label_column: label.value, **{n: values[n] for n in feature_names}})
            avail.append({"security_id": sid, "signal_date": t,
                          **{n: timing.iso(times[n]) for n in feature_names}})

    table = pd.DataFrame(rows, columns=KEY_COLUMNS + META_COLUMNS + [label_column] + list(feature_names))
    # object dtype: a missing availability time stays None (a string dtype would turn it into NaN)
    availability = pd.DataFrame(avail, columns=KEY_COLUMNS + list(feature_names), dtype=object)
    assert_strict(table, availability, md=md, config=config, feature_names=feature_names,
                  label_column=label_column, classifier=classifier)

    dataset = BuiltDataset(
        table=table, availability=availability, feature_names=feature_names, label_column=label_column,
        horizon=horizon, signal_dates=dates, excluded=tuple(excluded),
        universe={t: universe.on(t) for t in dates}, notes=notes, config=config, execution=execution,
        snapshot_id=md.snapshot_id, knowledge_date=md.knowledge_date,
        sec_source_hash=sec_source.content_hash() if sec_source is not None else None)
    if git_commit is None:
        git_commit, git_dirty = resolve_git_commit()
    return replace(dataset, manifest=build_manifest(dataset, md, universe, git_commit=git_commit,
                                                    git_dirty=git_dirty))


def build_manifest(dataset: BuiltDataset, md: PointInTimeMarketData, universe: PointInTimeUniverse, *,
                   git_commit: Optional[str], git_dirty: Optional[bool]) -> DatasetManifest:
    table = dataset.table
    outcome: Dict[str, str] = {}
    per_date = []
    for t in dataset.signal_dates:
        on = dataset.universe[t]
        for m in universe.outcome_snapshot(t).members:
            outcome[m.security_id] = m.status.value
        per_date.append({"signal_date": t.isoformat(), "n_members": len(on.members),
                         "status_counts": dict(on.status_counts), "excluded_counts": on.excluded_counts})
    outcome_counts: Dict[str, int] = {}
    for st in outcome.values():
        outcome_counts[st] = outcome_counts.get(st, 0) + 1
    n_universe_rows = sum(len(dataset.universe[t].members) for t in dataset.signal_dates)
    body = {
        "schema": MANIFEST_SCHEMA,
        "snapshot": {
            "snapshot_id": md.snapshot_id, "knowledge_date": md.knowledge_date.isoformat(),
            "price_source": md.manifest.price_source, "calendar_ruleset": RULESET,
            "calendar_version": md.manifest.calendar_version, "universe_name": md.manifest.universe.name,
            "n_candidates": len(md.manifest.universe.security_ids),
        },
        "config": dataset.config.to_dict(),
        "config_hash": dataset.config.config_hash(),
        "universe": {
            "version": dataset.config.universe.version, "name": dataset.config.universe.name,
            "per_signal_date": per_date, "n_distinct_members": len(outcome),
            "outcome_status_as_of": md.knowledge_date.isoformat(),
            "outcome_status_counts": dict(sorted(outcome_counts.items())),
        },
        "feature_set_version": FEATURE_SET_VERSION,
        "features": [s.to_dict() for s in feature_specs(list(dataset.feature_names))],
        "label": dataset.config.label.to_dict(),
        "execution": execution_record(dataset.execution),
        "pit_policy": {"version": md.policy.version,
                       "max_unconfirmed_error_bound_per_period": md.policy.max_unconfirmed_error_bound_per_period},
        "algorithms": {"git_commit": git_commit, "git_dirty": git_dirty, "source_sha256": source_hashes()},
        "external_inputs": {"sec_filings_sha256": dataset.sec_source_hash},
        "signal_dates": [t.isoformat() for t in dataset.signal_dates],
        "rows": {
            "n_rows": int(len(table)), "n_securities": int(table["security_id"].nunique()),
            "n_signal_dates": int(table["signal_date"].nunique()),
            "n_candidate_rows": len(md.manifest.universe.security_ids) * len(dataset.signal_dates),
            "n_universe_rows": n_universe_rows, "n_excluded_rows": len(dataset.excluded),
            "n_rows_with_terminal_label": int(table["label_includes_terminal"].sum()) if len(table) else 0,
            "n_labels_on_unconfirmed_actions": (int(table["label_rests_on_unconfirmed_actions"].sum())
                                                if len(table) else 0),
        },
        "exclusions": {
            "by_stage_and_reason": dataset.exclusion_counts(),
            "flagged": [{"security_id": e.security_id, "signal_date": e.signal_date.isoformat(),
                         "reason": e.reason, "detail": e.detail} for e in dataset.flagged],
        },
        "notes": dict(sorted(dataset.notes.items())),
        "quality_exclusions": open_quality_exclusions(md),
        "content_hash": dataset.content_hash,
    }
    return DatasetManifest.from_body(body)


def rebuild_from_manifest(session: Session, manifest: DatasetManifest, *,
                          sec_source: Optional[SecFilingSource] = None,
                          classifier: Optional[SecurityClassifier] = None) -> BuiltDataset:
    """Build again from what a manifest records and require both hashes to match.

    The snapshot is loaded by id (and verified against the stores), the dataset
    config and signal dates come from the manifest, the execution config is the
    one on disk and must be the version the manifest names. Raises
    ``ManifestMismatch`` naming the sections that differ."""
    body = manifest.body
    md = PointInTimeMarketData(session, SnapshotStore(session).load(manifest.snapshot_id))
    execution = execution_convention()
    if execution_record(execution) != body["execution"]:
        raise ManifestMismatch(
            f"the execution config on disk is {execution.config_version}/{execution.config_hash()}, the manifest "
            f"was built with {body['execution']['config_version']}/{body['execution']['config_hash']}")
    wanted = body["external_inputs"]["sec_filings_sha256"]
    got = sec_source.content_hash() if sec_source is not None else None
    if wanted != got:
        raise ManifestMismatch("the SEC filing frames supplied are not the ones the manifest was built from "
                               f"(manifest {wanted}, supplied {got})")
    dataset = build_dataset(
        md, [date.fromisoformat(d) for d in body["signal_dates"]], config=DatasetConfig.from_dict(body["config"]),
        execution=execution, sec_source=sec_source, classifier=classifier,
        git_commit=body["algorithms"]["git_commit"], git_dirty=body["algorithms"]["git_dirty"])
    again = dataset.manifest
    if again.manifest_hash != manifest.manifest_hash:
        new = again.body
        differ = sorted(k for k in set(body) | set(new) if body.get(k) != new.get(k))
        raise ManifestMismatch(f"the rebuild does not reproduce manifest {manifest.manifest_hash[:12]}: "
                               f"section(s) {differ} differ")
    return dataset


__all__ = ["BuiltDataset", "CHECK_FEATURES", "CHECK_KEYS", "CHECK_LABELS", "CHECK_QUALITY", "CHECK_UNIVERSE",
           "ExcludedRow", "KEY_COLUMNS", "META_COLUMNS", "ManifestMismatch", "ROW_CHECKS", "StrictDatasetError",
           "Violation", "assert_strict", "build_dataset", "build_manifest", "feature_window_problems",
           "find_violations", "open_quality_exclusions", "rebuild_from_manifest"]
