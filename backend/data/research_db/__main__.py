"""Research database commands. Run from ``backend/`` on the research worker.

    python -m data.research_db check              settings and the refusals, no connection
    python -m data.research_db create --dry-run   what would be created, and where
    python -m data.research_db create             create every research table (idempotent)
    python -m data.research_db status [--json] [--exact]

Needs ``RESEARCH_DATABASE_URL`` (see ``data/research_db/config.py``). Never run
on the production host, which does not have that variable.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from data.research_db.config import ResearchDatabaseConfigError, load_settings, production_url
from data.research_db.guard import CrossDatabaseError
from data.research_db.registry import TableSetError


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m data.research_db", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="validate the settings; makes no connection")
    a = sub.add_parser("create", help="create every research table set in dependency order")
    a.add_argument("--dry-run", action="store_true", help="print what would be created and where; create nothing")
    a.add_argument("--json", action="store_true")
    a = sub.add_parser("status", help="which research tables exist and their row counts")
    a.add_argument("--json", action="store_true")
    a.add_argument("--exact", action="store_true", help="count(*) instead of the planner estimate (full scans)")
    args = p.parse_args(argv)

    try:
        from data.research_db import session as rs

        settings = load_settings()
        rs.check_settings(settings, production_url())
        if args.cmd == "check":
            info = settings.describe()
            info["production_database_configured_here"] = bool(production_url())
            print(json.dumps(info, indent=2))
            return 0
        from data.research_db import schema

        engine = rs.build_engine(settings)
        try:
            if args.cmd == "create":
                quiet = (lambda _line: None) if args.json else print
                report = schema.create_research_schema(engine, dry_run=args.dry_run, out=quiet)
                if args.json:
                    print(json.dumps(report.to_dict(), indent=2))
                else:
                    verb = "would create" if args.dry_run else "created"
                    print(f"{verb} {len(report.created)} table(s); {len(report.existing)} already existed")
                return 0
            status = schema.schema_status(engine, exact=args.exact)
            print(json.dumps(status, indent=2) if args.json else schema.format_status(status))
            return 0
        finally:
            engine.dispose()
    except (ResearchDatabaseConfigError, CrossDatabaseError, TableSetError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
