"""Immutable dataset manifest: everything that determined a built dataset, and two hashes.

``content_hash``   SHA-256 of the dataset itself: the column list, every row of
                   the modelling table, every per-feature availability time and
                   every excluded row (security, date, stage, reason). Floats
                   are written with 12 significant digits, so the hash does not
                   move with the last bit of a rolling computation.
``manifest_hash``  SHA-256 of the canonical JSON of the manifest (which contains
                   ``content_hash``). This is the one value lineage records.

The manifest holds: the pinned data snapshot (id, knowledge date, price series,
calendar version), the dataset config with the universe rule and its version,
the feature list with each feature's availability rule and version, the label
definition and horizon, the execution / cost config version the label matches,
the ``pit_policy`` version (it decides when unconfirmable small dividends still
give a label), the number of labels resting on such dividends,
the git commit and source hashes of the algorithms, the hash of any input that
lives outside the snapshot (SEC filing frames), the signal dates, row counts,
exclusion counts by stage and reason, every flagged row, and every open quality
exclusion of the snapshot's securities.

Nothing in it is a wall-clock time: building the same inputs twice gives the
same two hashes. Changing any input changes ``manifest_hash``; changing
anything that alters a row, an availability time or an exclusion also changes
``content_hash``.

Manifests are stored append-only in ``ml_dataset_manifests``
(``ml.pit_dataset.models``; created only by ``scripts/create_ml_dataset_tables.py``).
"""
from __future__ import annotations

import hashlib
import json
import math
import subprocess
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd
from sqlalchemy.orm import Session

from data.research_db.guard import require_research_bind

MANIFEST_SCHEMA = "ml-dataset-manifest/1"
_BACKEND = Path(__file__).resolve().parents[2]
# Source files whose content decides what a dataset contains.
ALGORITHM_SOURCES: Tuple[str, ...] = (
    "ml/pit_dataset/adapter.py", "ml/pit_dataset/config.py", "ml/pit_dataset/features.py",
    "ml/pit_dataset/labels.py", "ml/pit_dataset/manifest.py", "ml/pit_dataset/timing.py",
    "ml/pit_dataset/universe.py", "ml/pit_features.py", "data/security_master/market_data.py",
    "data/security_master/pit_policy.py", "data/security_master/quality.py", "data/security_master/returns.py",
    "data/security_master/snapshot.py", "data/security_master/status.py", "data/security_master/trading_calendar.py",
    "ml/research_backtest/config.py", "ml/research_backtest/data.py",
)
LINEAGE_ID_PREFIX = "ml-dataset-manifest:"


class ManifestIntegrityError(RuntimeError):
    """A stored or supplied manifest does not hash to its own identifier."""


def _canon(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float):
        return "nan" if math.isnan(v) else format(v, ".12g")
    if isinstance(v, (datetime, pd.Timestamp)):
        return pd.Timestamp(v).isoformat()
    if isinstance(v, date):
        return v.isoformat()
    try:
        if pd.isna(v):
            return ""
    except (TypeError, ValueError):
        pass
    if hasattr(v, "item"):
        return _canon(v.item())
    return str(v)


def _hash_frame(h: "hashlib._Hash", name: str, frame: pd.DataFrame) -> None:
    h.update(f"\n#{name}|{'|'.join(str(c) for c in frame.columns)}".encode())
    for row in frame.itertuples(index=False, name=None):
        h.update(("\n" + "|".join(_canon(v) for v in row)).encode())


def dataset_content_hash(table: pd.DataFrame, availability: pd.DataFrame,
                         excluded: Iterable[Tuple[str, date, str, str]]) -> str:
    """SHA-256 of a dataset: table, availability times and (security, date, stage, reason) exclusions."""
    h = hashlib.sha256(MANIFEST_SCHEMA.encode())
    _hash_frame(h, "table", table)
    _hash_frame(h, "availability", availability)
    h.update(b"\n#excluded")
    for sid, d, stage, reason in sorted(excluded):
        h.update(f"\n{sid}|{d.isoformat()}|{stage}|{reason}".encode())
    return h.hexdigest()


def source_hashes(paths: Sequence[str] = ALGORITHM_SOURCES) -> Dict[str, str]:
    out = {}
    for rel in paths:
        p = _BACKEND / rel
        out[rel] = hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else "missing"
    return out


def resolve_git_commit() -> Tuple[Optional[str], Optional[bool]]:
    """(HEAD commit, working tree dirty) of the checkout this code runs from; (None, None)
    when it is not a git checkout. Local command only, nothing is fetched."""
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=_BACKEND, capture_output=True, text=True, timeout=20)
        if head.returncode != 0:
            return None, None
        status = subprocess.run(["git", "status", "--porcelain"], cwd=_BACKEND, capture_output=True, text=True,
                                timeout=20)
        return head.stdout.strip(), (bool(status.stdout.strip()) if status.returncode == 0 else None)
    except (OSError, subprocess.SubprocessError):
        return None, None


@dataclass(frozen=True)
class DatasetManifest:
    """The canonical JSON of a manifest. Immutable: ``body`` returns a fresh copy each time."""
    text: str

    @classmethod
    def from_body(cls, body: Dict[str, Any]) -> "DatasetManifest":
        if body.get("schema") != MANIFEST_SCHEMA:
            raise ManifestIntegrityError(f"unknown manifest schema {body.get('schema')!r}")
        return cls(json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False))

    @classmethod
    def from_json(cls, text: str) -> "DatasetManifest":
        return cls.from_body(json.loads(text))

    @property
    def body(self) -> Dict[str, Any]:
        return json.loads(self.text)

    def to_json(self) -> str:
        return self.text

    @property
    def manifest_hash(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()

    @property
    def content_hash(self) -> str:
        return self.body["content_hash"]

    @property
    def snapshot_id(self) -> str:
        return self.body["snapshot"]["snapshot_id"]

    @property
    def knowledge_date(self) -> date:
        return date.fromisoformat(self.body["snapshot"]["knowledge_date"])

    def with_changes(self, **sections: Any) -> "DatasetManifest":
        """A NEW manifest with top-level sections replaced (the original is unchanged)."""
        body = self.body
        body.update(sections)
        return DatasetManifest.from_body(body)

    def lineage_reference(self) -> Dict[str, Any]:
        """What a model lineage record needs to name the dataset it was trained on."""
        b = self.body
        return {
            "dataset_manifest_hash": self.manifest_hash, "dataset_content_hash": b["content_hash"],
            "dataset_manifest_schema": b["schema"], "snapshot_id": b["snapshot"]["snapshot_id"],
            "knowledge_date": b["snapshot"]["knowledge_date"], "config_version": b["config"]["config_version"],
            "universe_version": b["config"]["universe"]["version"], "label": b["label"]["column"],
            "label_version": b["label"]["version"], "feature_set_version": b["feature_set_version"],
            "execution_config_version": b["execution"]["config_version"],
            "execution_config_hash": b["execution"]["config_hash"],
            "pit_policy_version": b["pit_policy"]["version"],
            "calendar_version": b["snapshot"]["calendar_version"], "git_commit": b["algorithms"]["git_commit"],
            "n_rows": b["rows"]["n_rows"],
        }


    def lineage_entry(self) -> Dict[str, Any]:
        """The ``data_snapshots`` entry a model version records for this dataset:
        ``{"id": "ml-dataset-manifest:<manifest_hash>", "kind": "dataset_manifest",
        "sha256": <manifest_hash>}``. ``sha256`` is the hash of the manifest's
        canonical JSON, which itself contains the data's ``content_hash``, so it
        pins both. Built by ``ml.governance.lineage.dataset_manifest_snapshot``."""
        from ml.governance.lineage import dataset_manifest_snapshot

        return dataset_manifest_snapshot(LINEAGE_ID_PREFIX + self.manifest_hash, self.manifest_hash)


class DatasetManifestStore:
    """Append-only store of manifests, keyed by ``manifest_hash``."""

    def __init__(self, session: Session) -> None:
        require_research_bind(session)       # never the production database
        self.session = session

    def save(self, manifest: DatasetManifest) -> bool:
        """Store a manifest. Returns False when it is already stored (same hash, same content)."""
        from ml.pit_dataset.models import DatasetManifestRecord

        key = manifest.manifest_hash
        if self.session.get(DatasetManifestRecord, key) is not None:
            return False
        b = manifest.body
        self.session.add(DatasetManifestRecord(
            manifest_hash=key, content_hash=b["content_hash"], snapshot_id=b["snapshot"]["snapshot_id"],
            knowledge_date=manifest.knowledge_date, config_version=b["config"]["config_version"],
            n_rows=int(b["rows"]["n_rows"]), manifest=manifest.to_json()))
        self.session.flush()
        return True

    def load(self, manifest_hash: str) -> DatasetManifest:
        from ml.pit_dataset.models import DatasetManifestRecord

        row = self.session.get(DatasetManifestRecord, manifest_hash)
        if row is None:
            raise KeyError(f"no dataset manifest {manifest_hash!r}")
        manifest = DatasetManifest.from_json(row.manifest)
        if manifest.manifest_hash != manifest_hash or manifest.to_json() != row.manifest:
            raise ManifestIntegrityError(
                f"stored manifest {manifest_hash[:12]} hashes to {manifest.manifest_hash[:12]}: the row was altered")
        return manifest

    def for_snapshot(self, snapshot_id: str) -> List[str]:
        from ml.pit_dataset.models import DatasetManifestRecord

        rows = (self.session.query(DatasetManifestRecord.manifest_hash)
                .filter(DatasetManifestRecord.snapshot_id == snapshot_id)
                .order_by(DatasetManifestRecord.manifest_hash).all())
        return [r[0] for r in rows]


__all__ = ["ALGORITHM_SOURCES", "LINEAGE_ID_PREFIX", "DatasetManifest", "DatasetManifestStore", "MANIFEST_SCHEMA",
           "ManifestIntegrityError", "dataset_content_hash", "resolve_git_commit", "source_hashes"]
