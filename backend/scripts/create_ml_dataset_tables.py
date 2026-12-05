"""
Create the ML dataset manifest table (ml_dataset_manifests) and its indexes.

New table only: no existing table or column is changed, and it references no
other table. ml.pit_dataset.models is NOT imported by app.models.__init__, so
the app does not create this table on startup; this script is the only way it
is created. Idempotent (checkfirst).

Rollback: python scripts/create_ml_dataset_tables.py --drop
          (drops only this table; nothing else references it).

These are RESEARCH tables. The script connects with RESEARCH_DATABASE_URL
(data.research_db) and refuses the production database: by URL (same host,
port and database name as DATABASE_URL) and by content (the users, watchlists
or symbols table is present). To create every research table set at once, in
dependency order: python -m data.research_db create

Run: cd backend && python scripts/create_ml_dataset_tables.py [--drop]
"""
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ml.pit_dataset.models import ML_DATASET_TABLES  # noqa: E402
from data.research_db.schema import create_tables, drop_tables, script_main  # noqa: E402


def migrate(bind=None):
    """Create the tables in the research database (never the production one)."""
    create_tables(ML_DATASET_TABLES, bind)


def rollback(bind=None):
    drop_tables(ML_DATASET_TABLES, bind)


if __name__ == "__main__":
    script_main(ML_DATASET_TABLES, sys.argv[1:])
