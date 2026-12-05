"""Append-only storage of dataset manifests.

Offline research data only, like ``app.models.security_master`` and
``app.models.pit_data``. This module is NOT imported from
``app.models.__init__``: the table is created only by
``scripts/create_ml_dataset_tables.py`` (idempotent, new table only), so a
deploy does not create it. It lives in the offline package and not under
``app/models`` because it reuses the security master's immutability error, and
the web app must not import that module.

``ml_dataset_manifests`` holds one row per manifest, keyed by the SHA-256 of the
manifest. The ORM refuses UPDATE and DELETE; a new dataset is a new row.
Portable column types only (String, Integer, Date, DateTime, Text).
"""
from __future__ import annotations

from sqlalchemy import Column, Date, DateTime, Index, Integer, String, Text, event

from app.db.database import Base
from app.models.security_master import ImmutableRecordError, utcnow_naive


class DatasetManifestRecord(Base):
    """An immutable dataset manifest. ``manifest_hash`` is the SHA-256 of ``manifest``."""
    __tablename__ = "ml_dataset_manifests"

    manifest_hash = Column(String(64), primary_key=True)
    content_hash = Column(String(64), nullable=False)          # SHA-256 of the dataset's rows
    snapshot_id = Column(String(64), nullable=False)           # pit_snapshots.snapshot_id it was built from
    knowledge_date = Column(Date, nullable=False)
    config_version = Column(String(40), nullable=False)
    n_rows = Column(Integer, nullable=False)
    manifest = Column(Text, nullable=False)                    # canonical JSON
    created_at = Column(DateTime, nullable=False, default=utcnow_naive)

    __table_args__ = (
        Index("ix_ml_dataset_manifests_snapshot", "snapshot_id"),
        Index("ix_ml_dataset_manifests_content", "content_hash"),
    )


ML_DATASET_TABLES = [DatasetManifestRecord]


def _refuse(action: str):
    def _listener(mapper, connection, target):
        raise ImmutableRecordError(
            f"{type(target).__name__} rows are append-only; {action} is not allowed. "
            "Record a new row instead."
        )
    return _listener


for _model in ML_DATASET_TABLES:
    event.listen(_model, "before_update", _refuse("UPDATE"))
    event.listen(_model, "before_delete", _refuse("DELETE"))
