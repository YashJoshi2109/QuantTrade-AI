"""
Create the ML research tracking tables: ml_experiments (gate-pipeline runs),
ml_shadow_scores and ml_shadow_ic (shadow scorer + live IC).

New tables only: no existing table or column is changed, so it is safe to run
before or after the new backend image is live. The app also creates them on
startup via Base.metadata.create_all. Idempotent (checkfirst).

Rollback: python scripts/create_ml_experiments_tables.py --drop
          (drops only these tables; nothing else references them).

Run: cd backend && python scripts/create_ml_experiments_tables.py [--drop]
"""
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.database import engine  # noqa: E402
from app.models.ml_experiment import ML_EXPERIMENT_TABLES  # noqa: E402


def migrate(bind=None):
    bind = bind or engine
    for model in ML_EXPERIMENT_TABLES:
        model.__table__.create(bind=bind, checkfirst=True)
        for ix in model.__table__.indexes:
            ix.create(bind=bind, checkfirst=True)
        print(f"✅ {model.__tablename__} ready")


def rollback(bind=None):
    bind = bind or engine
    for model in reversed(ML_EXPERIMENT_TABLES):
        model.__table__.drop(bind=bind, checkfirst=True)
        print(f"✅ {model.__tablename__} dropped")


if __name__ == "__main__":
    if engine is None:
        print("  skipped (DATABASE_URL not set)")
        sys.exit(0)
    rollback() if "--drop" in sys.argv else migrate()
