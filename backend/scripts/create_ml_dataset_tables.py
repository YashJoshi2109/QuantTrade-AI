"""
Create the ML dataset manifest table (ml_dataset_manifests) and its indexes.

New table only: no existing table or column is changed, and it references no
other table. ml.pit_dataset.models is NOT imported by app.models.__init__, so
the app does not create this table on startup; this script is the only way it
is created. Idempotent (checkfirst).

Rollback: python scripts/create_ml_dataset_tables.py --drop
          (drops only this table; nothing else references it).

Run: cd backend && python scripts/create_ml_dataset_tables.py [--drop]
"""
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.database import engine  # noqa: E402
from ml.pit_dataset.models import ML_DATASET_TABLES  # noqa: E402


def migrate(bind=None):
    bind = bind or engine
    for model in ML_DATASET_TABLES:
        model.__table__.create(bind=bind, checkfirst=True)
        for ix in model.__table__.indexes:
            ix.create(bind=bind, checkfirst=True)
        print(f"✅ {model.__tablename__} ready")


def rollback(bind=None):
    bind = bind or engine
    for model in reversed(ML_DATASET_TABLES):
        model.__table__.drop(bind=bind, checkfirst=True)
        print(f"✅ {model.__tablename__} dropped")


if __name__ == "__main__":
    if engine is None:
        raise SystemExit("DATABASE_URL is not set; nothing to do")
    rollback() if "--drop" in sys.argv[1:] else migrate()
