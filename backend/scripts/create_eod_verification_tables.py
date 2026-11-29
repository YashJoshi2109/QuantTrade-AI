"""
Create the nightly end-of-day verification tables (app.services.eod_verify):
eod_verification_runs and eod_verification_issues, with their indexes.

New tables only: no existing table or column is changed, so it is safe to run
before or after the new backend image is live. The app also creates them on
startup via Base.metadata.create_all. Idempotent.

Rollback: DROP TABLE IF EXISTS eod_verification_issues, eod_verification_runs;
(nothing else references them; the old backend image ignores them). Pass
--drop to do exactly that.

Run: cd backend && python scripts/create_eod_verification_tables.py [--drop]
"""
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.database import engine  # noqa: E402
from app.models.eod_verification import EodVerificationIssue, EodVerificationRun  # noqa: E402

TABLES = (EodVerificationRun.__table__, EodVerificationIssue.__table__)


def migrate():
    for t in TABLES:
        t.create(bind=engine, checkfirst=True)
        for ix in t.indexes:
            ix.create(bind=engine, checkfirst=True)
    print("✅ eod_verification_runs / eod_verification_issues tables ready")


def rollback():
    for t in reversed(TABLES):
        t.drop(bind=engine, checkfirst=True)
    print("✅ eod_verification tables dropped")


if __name__ == "__main__":
    if engine is None:
        print("  skipped (DATABASE_URL not set)")
        sys.exit(0)
    rollback() if "--drop" in sys.argv else migrate()
