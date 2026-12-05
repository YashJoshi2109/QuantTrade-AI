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

These are RESEARCH tables. The script connects with RESEARCH_DATABASE_URL
(data.research_db) and refuses the production database: by URL (same host,
port and database name as DATABASE_URL) and by content (the users, watchlists
or symbols table is present). To create every research table set at once, in
dependency order: python -m data.research_db create

Run: cd backend && python scripts/create_security_master_tables.py [--drop]
"""
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models.security_master import SECURITY_MASTER_TABLES  # noqa: E402
from data.research_db.schema import create_tables, drop_tables, script_main  # noqa: E402


def migrate(bind=None):
    """Create the tables in the research database (never the production one)."""
    create_tables(SECURITY_MASTER_TABLES, bind)


def rollback(bind=None):
    drop_tables(SECURITY_MASTER_TABLES, bind)


if __name__ == "__main__":
    script_main(SECURITY_MASTER_TABLES, sys.argv[1:])
