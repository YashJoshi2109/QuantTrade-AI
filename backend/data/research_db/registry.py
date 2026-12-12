"""Which tables belong to the Research DB.

A table set is a named list of ORM models, given as ``"module:ATTRIBUTE"`` so
that nothing is imported until the set is resolved. ``create_research_schema``
creates the sets in dependency order; the research session accepts only the
tables listed here.

How a new table set joins the Research DB
-----------------------------------------
1. Keep the models out of ``app/models/__init__.py`` (the web app must not
   create them) and expose them as one list, e.g. ``PIT_DATA_TABLES``. Table
   names must not collide with another set (``resolve`` refuses a duplicate).
2. Add one ``TableSet`` line to ``TABLE_SETS`` below, naming the sets whose
   tables it references with foreign keys in ``depends_on``.
3. In the set's own create script, take the engine from
   ``data.research_db.session.research_engine()`` instead of
   ``app.db.database.engine`` (or delete the script: ``python -m
   data.research_db create`` creates every registered set).
4. In its stores, call ``data.research_db.guard.require_research_bind(session)``
   in ``__init__``.
5. Add the set to the expectations of ``tests/data/test_research_db_schema.py``
   (creation order, idempotence, status). Until step 2 is done the research
   session refuses to read or write the new tables: that refusal is the signal
   that a set has not joined.

``optional=True`` is for a set whose module is in a pull request that is not
merged yet: while the module cannot be imported the set is reported as "not
installed" and skipped; once it is merged it is created with the others.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple


@dataclass(frozen=True)
class TableSet:
    name: str
    models: str                         # "package.module:ATTRIBUTE" -> list of ORM models
    depends_on: Tuple[str, ...] = ()
    optional: bool = False


TABLE_SETS: Tuple[TableSet, ...] = (
    TableSet("security_master", "app.models.security_master:SECURITY_MASTER_TABLES"),
    TableSet("security_lifecycle", "app.models.security_lifecycle:SECURITY_LIFECYCLE_TABLES",
             depends_on=("security_master",)),
    TableSet("pit_data", "app.models.pit_data:PIT_DATA_TABLES", depends_on=("security_master",)),
    TableSet("pit_evidence", "app.models.pit_evidence:PIT_EVIDENCE_TABLES", depends_on=("security_master",)),
    TableSet("pit_sector", "app.models.pit_sector:PIT_SECTOR_TABLES", depends_on=("security_master",)),
    # The manifests have no foreign key; they describe datasets built over pinned pit snapshots.
    TableSet("dataset_manifests", "ml.pit_dataset.models:ML_DATASET_TABLES", depends_on=("pit_data",)),
    TableSet("backfill", "data.backfill.models:BACKFILL_TABLES"),
    # Later sets join here with one line each (see "How a new table set joins" above).
)


class TableSetError(RuntimeError):
    """The registry is inconsistent (unknown dependency, cycle, duplicate table, missing module)."""


@dataclass(frozen=True)
class ResolvedSet:
    name: str
    models: Tuple[Any, ...]
    installed: bool = True
    reason: str = ""

    @property
    def table_names(self) -> List[str]:
        return [m.__tablename__ for m in self.models]


def _load(ts: TableSet) -> ResolvedSet:
    module_name, _, attr = ts.models.partition(":")
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as e:
        # Only "this module does not exist" makes an optional set absent; a module that
        # exists and fails to import one of ITS imports is a real error.
        if ts.optional and e.name and (module_name == e.name or module_name.startswith(e.name + ".")):
            return ResolvedSet(ts.name, (), installed=False, reason=f"module {module_name} is not in this checkout")
        raise TableSetError(f"table set {ts.name!r}: cannot import {module_name}: {e}") from e
    try:
        models = tuple(getattr(module, attr))
    except AttributeError as e:
        raise TableSetError(f"table set {ts.name!r}: {module_name} has no {attr}") from e
    return ResolvedSet(ts.name, models)


def resolve(table_sets: Optional[Sequence[TableSet]] = None) -> List[ResolvedSet]:
    """The table sets in creation order (dependencies first), models loaded."""
    sets = list(TABLE_SETS if table_sets is None else table_sets)
    by_name: Dict[str, TableSet] = {}
    for ts in sets:
        if ts.name in by_name:
            raise TableSetError(f"table set {ts.name!r} is registered twice")
        by_name[ts.name] = ts
    order: List[TableSet] = []
    state: Dict[str, int] = {}

    def visit(ts: TableSet, trail: Tuple[str, ...]) -> None:
        if state.get(ts.name) == 2:
            return
        if state.get(ts.name) == 1:
            raise TableSetError(f"table sets depend on each other in a cycle: {' -> '.join(trail + (ts.name,))}")
        state[ts.name] = 1
        for dep in ts.depends_on:
            if dep not in by_name:
                raise TableSetError(f"table set {ts.name!r} depends on unknown set {dep!r}")
            visit(by_name[dep], trail + (ts.name,))
        state[ts.name] = 2
        order.append(ts)

    for ts in sets:
        visit(ts, ())

    out: List[ResolvedSet] = []
    seen: Dict[str, str] = {}
    installed = set()
    for ts in order:
        rs = _load(ts)
        missing = [d for d in ts.depends_on if d not in installed]
        if rs.installed and missing:
            raise TableSetError(f"table set {ts.name!r} needs {missing}, which is not installed")
        if rs.installed:
            installed.add(ts.name)
            for name in rs.table_names:
                if name in seen:
                    raise TableSetError(f"table {name!r} is in both {seen[name]!r} and {ts.name!r}")
                seen[name] = ts.name
        out.append(rs)
    return out


def research_table_names(table_sets: Optional[Sequence[TableSet]] = None) -> List[str]:
    return [name for rs in resolve(table_sets) for name in rs.table_names]
