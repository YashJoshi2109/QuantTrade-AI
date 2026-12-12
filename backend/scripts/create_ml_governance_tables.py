"""
Create the model governance tables and their database guards:
ml_model_version_records (immutable), ml_governance_audit_log (append-only),
ml_production_pointer (current production version per model),
ml_monitoring_reports, ml_change_proposals and ml_change_proposal_events
(all three append-only).

New tables only: no existing table or column is changed, so it is safe to run
before or after the new backend image is live. The app also creates them on
startup via Base.metadata.create_all and installs the guards. Idempotent
(checkfirst + CREATE OR REPLACE / DROP TRIGGER IF EXISTS).

There is deliberately no --drop: these tables are the audit record. Dropping
them is a manual, reviewed DBA action.

Run: cd backend && python scripts/create_ml_governance_tables.py
"""
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.database import engine  # noqa: E402
from app.models.ml_governance import ML_GOVERNANCE_TABLES, install_governance_guards  # noqa: E402


def migrate(bind=None):
    bind = bind or engine
    for model in ML_GOVERNANCE_TABLES:
        model.__table__.create(bind=bind, checkfirst=True)
        for ix in model.__table__.indexes:
            ix.create(bind=bind, checkfirst=True)
        print(f"  {model.__tablename__} ready")
    if install_governance_guards(bind):
        print("  append-only and production-pointer triggers installed")


if __name__ == "__main__":
    if engine is None:
        print("  skipped (DATABASE_URL not set)")
        sys.exit(0)
    migrate()
