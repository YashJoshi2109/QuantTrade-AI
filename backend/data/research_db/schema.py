"""Create the research schema, and report what is there.

``create_research_schema(bind)`` creates every registered table set
(``data.research_db.registry``) in dependency order. New tables and their
indexes only (``checkfirst``): running it again changes nothing. It never
calls ``Base.metadata.create_all``, so no production table can be created by
it, and it refuses a database that is, or looks like, the production one.

``dry_run=True`` connects, reads which tables exist and prints what it would
create and where (database name and host, never credentials). It creates
nothing.

``schema_status(bind)`` lists every research table with whether it exists and
its row count. On PostgreSQL the count is the planner's estimate
(``pg_class.reltuples``) unless ``exact=True``: an exact ``count(*)`` scans the
whole table, which on a shared instance competes with production for I/O.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

from data.research_db import guard
from data.research_db.config import production_url
from data.research_db.identity import identity_of
from data.research_db.registry import ResolvedSet, TableSet, resolve


@dataclass
class SchemaReport:
    database: str                                   # label: database name and host, no credentials
    dry_run: bool
    created: List[str] = field(default_factory=list)          # tables created (or that would be)
    existing: List[str] = field(default_factory=list)
    indexes_created: List[str] = field(default_factory=list)
    skipped_sets: Dict[str, str] = field(default_factory=dict)  # optional sets not installed -> reason
    order: List[str] = field(default_factory=list)            # table sets in creation order

    def to_dict(self) -> dict:
        return {"database": self.database, "dry_run": self.dry_run, "order": self.order,
                "created": self.created, "existing": self.existing, "indexes_created": self.indexes_created,
                "skipped_sets": self.skipped_sets}


def checked_bind(bind: Any = None, *, production: Optional[str] = None) -> Any:
    """The bind a research create script may use: the research engine
    (``data.research_db.session.research_engine()``, never
    ``app.db.database.engine``) when ``bind`` is None, else ``bind`` after the
    same refusals: not the production database by URL, and no production
    tables in it. Raises ``ResearchDatabaseConfigError`` / ``CrossDatabaseError``."""
    if bind is None:
        from data.research_db.session import research_engine

        bind = research_engine()
    _refuse_production(bind, production)
    return bind


def create_tables(models: Sequence[Any], bind: Any = None) -> Any:
    """Create one table set's tables and indexes (idempotent) in the research
    database, after ``checked_bind``. Used by the per-set create scripts."""
    target = checked_bind(bind)
    for model in models:
        model.__table__.create(bind=target, checkfirst=True)
        for ix in model.__table__.indexes:
            ix.create(bind=target, checkfirst=True)
        print(f"ready {model.__tablename__}")
    return target


def drop_tables(models: Sequence[Any], bind: Any = None) -> Any:
    """Drop one table set's tables (reverse order), after ``checked_bind``."""
    target = checked_bind(bind)
    for model in reversed(list(models)):
        model.__table__.drop(bind=target, checkfirst=True)
        print(f"dropped {model.__tablename__}")
    return target


def script_main(models: Sequence[Any], argv: Sequence[str]) -> None:
    """``__main__`` of a per-set create script. A refusal exits with its reason."""
    from data.research_db.config import ResearchDatabaseConfigError

    try:
        (drop_tables if "--drop" in argv else create_tables)(models)
    except (ResearchDatabaseConfigError, guard.CrossDatabaseError) as e:
        raise SystemExit(f"REFUSED: {e}")


def _refuse_production(bind: Any, production: Optional[str]) -> str:
    engine = getattr(bind, "engine", bind)
    ident = identity_of(engine.url)
    guard.assert_distinct_from_production(ident, production_url() if production is None else production)
    guard.assert_no_production_tables(bind)
    return ident.label()


def create_research_schema(bind: Any, *, dry_run: bool = False, production: Optional[str] = None,
                           table_sets: Optional[Sequence[TableSet]] = None,
                           out: Callable[[str], None] = print) -> SchemaReport:
    """Create (or, with ``dry_run``, list) every research table. Idempotent.

    ``production``: the production URL to refuse (default: resolved from the
    environment and the app settings; "" = none configured)."""
    from sqlalchemy import inspect

    label = _refuse_production(bind, production)
    sets: List[ResolvedSet] = resolve(table_sets)
    report = SchemaReport(database=label, dry_run=dry_run)
    out(f"research schema {'DRY RUN (nothing is created)' if dry_run else 'create'}: {label}")
    for rs in sets:
        if not rs.installed:
            report.skipped_sets[rs.name] = rs.reason
            out(f"  [{rs.name}] skipped: {rs.reason}")
            continue
        report.order.append(rs.name)
        for model in rs.models:
            table = model.__table__
            inspector = inspect(bind)               # fresh each time: no stale cache after a create
            exists = inspector.has_table(table.name)
            have = {ix["name"] for ix in inspector.get_indexes(table.name)} if exists else set()
            missing_ix = sorted(ix.name for ix in table.indexes if ix.name not in have)
            if exists:
                report.existing.append(table.name)
            else:
                report.created.append(table.name)
            if dry_run:
                verb = "exists" if exists else "would create"
                extra = f" (+ indexes {', '.join(missing_ix)})" if exists and missing_ix else ""
                out(f"  [{rs.name}] {verb} {table.name}{extra}")
                if exists:
                    report.indexes_created.extend(missing_ix)
                continue
            table.create(bind=bind, checkfirst=True)
            for ix in table.indexes:
                ix.create(bind=bind, checkfirst=True)
            if exists:
                report.indexes_created.extend(missing_ix)
            out(f"  [{rs.name}] {'exists' if exists else 'created'} {table.name}")
    return report


def schema_status(bind: Any, *, exact: bool = False, production: Optional[str] = None,
                  table_sets: Optional[Sequence[TableSet]] = None) -> dict:
    """Which research tables exist, with row counts. Read-only."""
    from sqlalchemy import inspect, text

    label = _refuse_production(bind, production)
    engine = getattr(bind, "engine", bind)
    postgres = engine.dialect.name == "postgresql"
    inspector = inspect(bind)
    tables: List[dict] = []
    skipped: Dict[str, str] = {}
    with engine.connect() as conn:
        for rs in resolve(table_sets):
            if not rs.installed:
                skipped[rs.name] = rs.reason
                continue
            for name in rs.table_names:
                exists = inspector.has_table(name)
                rows: Optional[int] = None
                basis = ""
                if exists:
                    if postgres and not exact:
                        # Identifier comes from the model registry, never from input.
                        est = conn.execute(text(
                            "SELECT reltuples::bigint FROM pg_class WHERE oid = to_regclass(:t)"), {"t": name}).scalar()
                        rows, basis = (None if est is None or est < 0 else int(est)), "estimate (pg_class.reltuples)"
                    else:
                        rows = int(conn.execute(text(f'SELECT count(*) FROM "{name}"')).scalar() or 0)
                        basis = "exact"
                tables.append({"table_set": rs.name, "table": name, "exists": exists, "rows": rows,
                               "rows_basis": basis})
    return {"database": label, "tables": tables, "skipped_sets": skipped,
            "missing": [t["table"] for t in tables if not t["exists"]]}


def format_status(status: dict) -> str:
    lines = [f"research database: {status['database']}"]
    width = max([len(t["table"]) for t in status["tables"]] + [5])
    for t in status["tables"]:
        if not t["exists"]:
            lines.append(f"  {t['table']:<{width}}  MISSING            [{t['table_set']}]")
            continue
        rows = "unknown (never analysed)" if t["rows"] is None else f"{t['rows']:,}"
        lines.append(f"  {t['table']:<{width}}  {rows:>14} rows  [{t['table_set']}] {t['rows_basis']}")
    for name, why in status["skipped_sets"].items():
        lines.append(f"  [{name}] not installed: {why}")
    if status["missing"]:
        lines.append(f"missing tables: {len(status['missing'])}. Run: python -m data.research_db create")
    return "\n".join(lines)
