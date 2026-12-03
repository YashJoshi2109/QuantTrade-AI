"""Model governance tables: version records, audit log, production pointer.

* ``ml_model_version_records``  one immutable row per candidate model version:
                                artifact location + content hash, training code
                                commit, data snapshot ids, config, feature list,
                                gate-framework version and the full gate report.
* ``ml_governance_audit_log``   append-only, hash-chained record of every
                                evaluation, promotion, rejection, threshold
                                change and rollback.
* ``ml_production_pointer``     one row per model name: the current production
                                version. The only mutable table; it is written
                                only by ``ml.governance.registry`` in the same
                                transaction as the audit entry that explains it.

Immutability is enforced twice: ORM listeners below (a clear error in app
code) and database triggers installed by ``install_governance_guards`` (hold
against raw SQL too). A third trigger refuses to point production at a version
whose stored gate verdict is not PASS.

New tables only; created by Base.metadata.create_all on startup and by
``scripts/create_ml_governance_tables.py`` (idempotent).
"""
from sqlalchemy import Boolean, Column, DateTime, Index, Integer, JSON, String, Text, event
from sqlalchemy.sql import func

from app.db.database import Base
from app.models.community import PortableARRAY


class MLModelVersionRecord(Base):
    __tablename__ = "ml_model_version_records"

    version_id = Column(String(80), primary_key=True)
    model_name = Column(String(80), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    created_by = Column(String(120), nullable=False)
    artifact_uri = Column(Text, nullable=False)
    artifact_sha256 = Column(String(64), nullable=False)
    code_commit = Column(String(40), nullable=False)
    data_snapshots = Column(JSON, nullable=False)        # [{"id": ..., "sha256": ..., "kind": ...}]
    config = Column(JSON, nullable=False)                # training / model config
    feature_list = Column(PortableARRAY(String), nullable=False)
    gate_framework_version = Column(String(20), nullable=False)
    gate_config_sha256 = Column(String(64), nullable=False)
    gate_verdict = Column(String(8), nullable=False)     # PASS | FAIL
    gate_report = Column(JSON, nullable=False)           # the full 11-gate report
    estimated_data = Column(Boolean)                     # None = the evidence did not say
    record_sha256 = Column(String(64), nullable=False)   # hash of every field above except created_at

    __table_args__ = (Index("ix_ml_version_records_model", "model_name", "created_at"),)


class MLGovernanceAuditLog(Base):
    __tablename__ = "ml_governance_audit_log"

    seq = Column(Integer, primary_key=True, autoincrement=False)   # 1, 2, 3, ... (chain order)
    event_type = Column(String(30), nullable=False)   # evaluation | promotion | rejection | threshold_change | rollback
    model_name = Column(String(80))
    version_id = Column(String(80))
    actor = Column(String(120), nullable=False)       # who: a user, or a system identity
    trigger = Column(String(60), nullable=False)      # what: admin_api | auto_promote | workflow | cli | ...
    occurred_at = Column(DateTime(timezone=True), nullable=False)
    inputs = Column(JSON, nullable=False)
    outcome = Column(JSON, nullable=False)
    prev_hash = Column(String(64), nullable=False)
    entry_hash = Column(String(64), nullable=False, unique=True)

    __table_args__ = (Index("ix_ml_gov_audit_model", "model_name", "seq"),
                      Index("ix_ml_gov_audit_event", "event_type", "seq"))


class MLProductionPointer(Base):
    __tablename__ = "ml_production_pointer"

    model_name = Column(String(80), primary_key=True)
    version_id = Column(String(80), nullable=False)
    revision = Column(Integer, nullable=False, default=1)   # compare-and-swap counter
    audit_seq = Column(Integer, nullable=False)             # the audit entry that set this value
    updated_at = Column(DateTime(timezone=True), nullable=False)
    updated_by = Column(String(120), nullable=False)


ML_GOVERNANCE_TABLES = [MLModelVersionRecord, MLGovernanceAuditLog, MLProductionPointer]
IMMUTABLE_TABLES = ("ml_model_version_records", "ml_governance_audit_log")


class GovernanceImmutableError(RuntimeError):
    pass


def _reject(table: str):
    def _raise(mapper, connection, target):
        raise GovernanceImmutableError(f"{table} is append-only: rows cannot be updated or deleted")
    return _raise


for _model in (MLModelVersionRecord, MLGovernanceAuditLog):
    event.listen(_model, "before_update", _reject(_model.__tablename__))
    event.listen(_model, "before_delete", _reject(_model.__tablename__))


def _guard_sql(dialect: str) -> list:
    stmts: list = []
    if dialect == "postgresql":
        stmts.append("""
            CREATE OR REPLACE FUNCTION ml_governance_append_only() RETURNS trigger AS $$
            BEGIN
              RAISE EXCEPTION 'ml governance table is append-only';
            END;
            $$ LANGUAGE plpgsql
        """)
        for t in IMMUTABLE_TABLES:
            stmts += [
                f"DROP TRIGGER IF EXISTS {t}_no_mutation ON {t}",
                f"CREATE TRIGGER {t}_no_mutation BEFORE UPDATE OR DELETE ON {t} "
                "FOR EACH ROW EXECUTE FUNCTION ml_governance_append_only()",
                f"DROP TRIGGER IF EXISTS {t}_no_truncate ON {t}",
                f"CREATE TRIGGER {t}_no_truncate BEFORE TRUNCATE ON {t} "
                "FOR EACH STATEMENT EXECUTE FUNCTION ml_governance_append_only()",
            ]
        stmts += [
            """
            CREATE OR REPLACE FUNCTION ml_production_pointer_requires_pass() RETURNS trigger AS $$
            BEGIN
              IF NOT EXISTS (SELECT 1 FROM ml_model_version_records r
                             WHERE r.version_id = NEW.version_id AND r.model_name = NEW.model_name
                               AND r.gate_verdict = 'PASS') THEN
                RAISE EXCEPTION 'ml_production_pointer: version has no passing gate report';
              END IF;
              RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
            """,
            "DROP TRIGGER IF EXISTS ml_production_pointer_gate ON ml_production_pointer",
            "CREATE TRIGGER ml_production_pointer_gate BEFORE INSERT OR UPDATE ON ml_production_pointer "
            "FOR EACH ROW EXECUTE FUNCTION ml_production_pointer_requires_pass()",
        ]
    elif dialect == "sqlite":
        for t in IMMUTABLE_TABLES:
            for op in ("UPDATE", "DELETE"):
                stmts.append(
                    f"CREATE TRIGGER IF NOT EXISTS {t}_no_{op.lower()} BEFORE {op} ON {t} "
                    f"BEGIN SELECT RAISE(ABORT, 'ml governance table is append-only'); END")
        for op in ("INSERT", "UPDATE"):
            stmts.append(
                f"CREATE TRIGGER IF NOT EXISTS ml_production_pointer_gate_{op.lower()} "
                f"BEFORE {op} ON ml_production_pointer "
                "WHEN NOT EXISTS (SELECT 1 FROM ml_model_version_records r "
                "WHERE r.version_id = NEW.version_id AND r.model_name = NEW.model_name "
                "AND r.gate_verdict = 'PASS') "
                "BEGIN SELECT RAISE(ABORT, 'ml_production_pointer: version has no passing gate report'); END")
    return stmts


def install_governance_guards(engine) -> bool:
    """Install the append-only and pointer triggers (PostgreSQL and SQLite).
    Idempotent. Returns False on a dialect with no trigger support here."""
    if engine is None:
        return False
    stmts = _guard_sql(engine.dialect.name)
    if not stmts:
        return False
    from sqlalchemy import text
    with engine.begin() as conn:
        for stmt in stmts:
            conn.execute(text(stmt))
    return True
