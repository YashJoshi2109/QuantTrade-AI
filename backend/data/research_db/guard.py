"""The refusals that keep the research and the production database apart.

The rule: research tables are never created in, read from or written to the
production database, and production tables never in the research database.

Four checks enforce it, each with a test in ``tests/data/test_research_db_separation.py``:

1. ``assert_distinct_from_production``  the research URL and the production
   ``DATABASE_URL`` must not name the same database (host, port, name after
   normalisation). Checked before an engine exists.
2. ``assert_no_production_tables``      the connected database must not contain
   the application's tables (``PRODUCTION_SENTINEL_TABLES``). This catches what
   a URL comparison cannot: an SSH tunnel or DNS alias to the production
   database, or a worker that has no ``DATABASE_URL`` to compare with.
3. ``install_session_guard``            a research session refuses to flush or
   query an ORM model, or run a Core statement on a table, that is not a
   registered research table.
4. ``require_research_bind``            the research stores refuse a session
   bound to the production database, whoever built it.

Limits, stated plainly: a raw SQL string (``text("...")``) is not parsed, so
3 does not see it. The database roles in ``scripts/sql/research_db_provision.sql``
are the control that holds regardless of what Python does: the research role
cannot connect to the production database and the application role cannot
connect to the research one.

This module imports SQLAlchemy only (no pandas), so the stores can use it.
"""
from __future__ import annotations

import weakref
from typing import Any, Iterable, Optional, Set

from data.research_db.identity import DbIdentity, identity_of, same_database

# Tables that exist in every deployed production database and are never research
# tables (users/subscriptions, watchlists, the ticker table of the web app).
PRODUCTION_SENTINEL_TABLES = ("users", "watchlists", "symbols")


class CrossDatabaseError(RuntimeError):
    """Research data and production data were about to meet in one database."""


def assert_distinct_from_production(research: Any, production: Optional[Any]) -> None:
    """Refuse when both URLs name the same logical database. An empty
    ``production`` (not configured on this machine) passes this check; check 2
    still runs against the connected database."""
    if not production:
        return
    try:
        prod = production if isinstance(production, DbIdentity) else identity_of(production)
    except ValueError:
        raise CrossDatabaseError(
            "DATABASE_URL is set but cannot be parsed, so the research database cannot be shown to be "
            "a different one. Fix or unset DATABASE_URL.") from None
    res = research if isinstance(research, DbIdentity) else identity_of(research)
    if same_database(res, prod):
        raise CrossDatabaseError(
            f"RESEARCH_DATABASE_URL and DATABASE_URL both point at the {res.label()}. Research tables are "
            "never created in, read from or written to the production database. Point "
            "RESEARCH_DATABASE_URL at the separate research database.")


def assert_no_production_tables(bind: Any, *, what: str = "the research database") -> None:
    """Refuse when the connected database holds application tables."""
    from sqlalchemy import inspect

    inspector = inspect(bind)
    found = [t for t in PRODUCTION_SENTINEL_TABLES if inspector.has_table(t)]
    if found:
        label = identity_of(_engine_of(bind).url).label()
        raise CrossDatabaseError(
            f"{what} ({label}) contains production tables ({', '.join(found)}). This is the production "
            "database, or a copy of it, reached under another address. Nothing was created or written.")


def _engine_of(bind: Any) -> Any:
    return getattr(bind, "engine", bind)


# --------------------------------------------------------------------------- stores

_checked_binds: "weakref.WeakKeyDictionary[Any, str]" = weakref.WeakKeyDictionary()


def require_research_bind(session: Any, *, production: Optional[str] = None) -> None:
    """Called by the research stores: refuse a session bound to the production database.

    Cheap: one URL comparison per engine, remembered while the production URL
    is unchanged. No query is sent."""
    from data.research_db.config import production_url

    prod = production_url() if production is None else production
    if not prod:
        return
    try:
        bind = session.get_bind()
    except Exception:  # noqa: BLE001 - an unbound session cannot reach any database
        return
    engine = _engine_of(bind)
    try:
        if _checked_binds.get(engine) == prod:
            return
    except TypeError:
        pass
    try:
        same = same_database(engine.url, prod)
    except ValueError:
        same = False
    if same:
        raise CrossDatabaseError(
            f"a research store was given a session on the production database ({identity_of(prod).label()}). "
            "Use data.research_db.session.research_session(); research tables are never read from or "
            "written to the production database.")
    try:
        _checked_binds[engine] = prod
    except TypeError:
        pass


# --------------------------------------------------------------------------- sessions

def _statement_tables(statement: Any) -> Set[str]:
    """Names of the real tables a statement touches. Aliases and subqueries are
    looked through (an anonymous ``count()`` subquery is not a table); only
    ``Table`` objects count, and an alias of a table counts as that table."""
    from sqlalchemy import Table
    from sqlalchemy.sql import util as sql_util

    try:
        found = sql_util.find_tables(statement, include_joins=True, include_selects=True, include_crud=True,
                                     include_aliases=True)
    except Exception:  # noqa: BLE001 - text() and DDL carry no table objects
        return set()
    names = set()
    for t in found:
        base = getattr(t, "element", t) if not isinstance(t, Table) else t
        if isinstance(base, Table):
            names.add(base.name)
    return names


def install_session_guard(session_factory: Any, allowed_tables: Iterable[str]) -> None:
    """Make every session of ``session_factory`` refuse non-research tables.

    ``session_factory`` is a ``sessionmaker`` (or a ``Session`` subclass)."""
    from sqlalchemy import event

    allowed = frozenset(allowed_tables)

    def refuse(names: Set[str], doing: str) -> None:
        foreign = sorted(n for n in names if n not in allowed)
        if foreign:
            raise CrossDatabaseError(
                f"refused to {doing} {', '.join(foreign)} through the research session: not a registered "
                "research table. Production tables are never created in, read from or written to the "
                "research database (register a research table set in data/research_db/registry.py).")

    @event.listens_for(session_factory, "before_flush")
    def _before_flush(session, flush_context, instances):  # noqa: ANN001
        objs = list(session.new) + list(session.dirty) + list(session.deleted)
        refuse({o.__table__.name for o in objs if hasattr(o, "__table__")}, "write")

    @event.listens_for(session_factory, "do_orm_execute")
    def _do_orm_execute(state):  # noqa: ANN001
        names = {m.local_table.name for m in state.all_mappers if getattr(m, "local_table", None) is not None}
        names |= _statement_tables(state.statement)
        refuse(names, "query")
