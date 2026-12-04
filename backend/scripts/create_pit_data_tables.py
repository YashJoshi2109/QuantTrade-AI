"""
Create the point-in-time data tables (coverage intervals and their retractions,
data-quality events and their resolutions, corporate-action verifications,
snapshot manifests) and their indexes.

New tables only: no existing table or column is changed. They reference
security_master, so run scripts/create_security_master_tables.py first.
app.models.pit_data is NOT imported by app.models.__init__, so the app does not
create these tables on startup; this script is the only way they are created.
Idempotent (checkfirst).

Rollback: python scripts/create_pit_data_tables.py --drop
          (drops only these tables; nothing else references them).

Run: cd backend && python scripts/create_pit_data_tables.py [--drop]
"""
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.database import engine  # noqa: E402
from app.models.pit_data import PIT_DATA_TABLES  # noqa: E402


def migrate(bind=None):
    bind = bind or engine
    for model in PIT_DATA_TABLES:
        model.__table__.create(bind=bind, checkfirst=True)
        for ix in model.__table__.indexes:
            ix.create(bind=bind, checkfirst=True)
        print(f"✅ {model.__tablename__} ready")


def rollback(bind=None):
    bind = bind or engine
    for model in reversed(PIT_DATA_TABLES):
        model.__table__.drop(bind=bind, checkfirst=True)
        print(f"✅ {model.__tablename__} dropped")


if __name__ == "__main__":
    if engine is None:
        raise SystemExit("DATABASE_URL is not set; nothing to do")
    rollback() if "--drop" in sys.argv[1:] else migrate()
