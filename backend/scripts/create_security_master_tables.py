"""
Create the security-master tables (immutable security IDs, dated identifier
mappings, append-only raw price bars, versioned corporate actions, history
status evidence, price fingerprints, review flags) and their indexes.

New tables only: no existing table or column is changed. Unlike most model
modules, app.models.security_master is NOT imported by app.models.__init__, so
the app does not create these tables on startup; this script is the only way
they are created. Idempotent (checkfirst).

Rollback: python scripts/create_security_master_tables.py --drop
          (drops only these tables; nothing else references them).

Run: cd backend && python scripts/create_security_master_tables.py [--drop]
"""
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.database import engine  # noqa: E402
from app.models.security_master import SECURITY_MASTER_TABLES  # noqa: E402


def migrate(bind=None):
    bind = bind or engine
    for model in SECURITY_MASTER_TABLES:
        model.__table__.create(bind=bind, checkfirst=True)
        for ix in model.__table__.indexes:
            ix.create(bind=bind, checkfirst=True)
        print(f"✅ {model.__tablename__} ready")


def rollback(bind=None):
    bind = bind or engine
    for model in reversed(SECURITY_MASTER_TABLES):
        model.__table__.drop(bind=bind, checkfirst=True)
        print(f"✅ {model.__tablename__} dropped")


if __name__ == "__main__":
    if engine is None:
        print("  skipped (DATABASE_URL not set)")
        sys.exit(0)
    rollback() if "--drop" in sys.argv else migrate()
