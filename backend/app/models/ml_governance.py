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

* ``ml_monitoring_reports``     one immutable row per monitoring run.
* ``ml_change_proposals``       one immutable row per change / retraining
                                proposal; ``ml_change_proposal_events`` is its
                                append-only status history.

Immutability is enforced twice: ORM listeners below (a clear error in app
code) and database triggers installed by ``install_governance_guards`` (hold
against raw SQL too). A third trigger refuses to point production at a version
whose stored gate verdict is not PASS.

New tables only; created by Base.metadata.create_all on startup and by
``scripts/create_ml_governance_tables.py`` (idempotent).
"""
from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, Index, Integer, JSON, String, Text, event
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


class MLMonitoringReport(Base):
    """One immutable row per monitoring run (``ml.monitoring``)."""
    __tablename__ = "ml_monitoring_reports"

    report_id = Column(String(80), primary_key=True)
    model_name = Column(String(80), nullable=False)
    version_id = Column(String(80))                        # None = no governed version was live
    created_at = Column(DateTime(timezone=True), nullable=False)
    created_by = Column(String(120), nullable=False)
    trigger = Column(String(60), nullable=False)
    status = Column(String(16), nullable=False)            # ok | warn | breach | no_live_model
    dataset_ref = Column(JSON, nullable=False)             # {"status": "recorded" | "not_recorded", ...}
    monitoring_config_sha256 = Column(String(64), nullable=False)
    gate_config_sha256 = Column(String(64))                # None = the gate config could not be loaded
    metrics = Column(JSON, nullable=False)                 # one block per check, with its evidence
    thresholds = Column(JSON, nullable=False)
    reasons = Column(JSON, nullable=False)                 # [str]: why the status is what it is
    audit_seq = Column(Integer, nullable=False)            # the audit entry written with this report
    report_sha256 = Column(String(64), nullable=False)     # hash of every field above

    __table_args__ = (Index("ix_ml_monitoring_reports_model", "model_name", "created_at"),
                      Index("ix_ml_monitoring_reports_version", "version_id", "created_at"))


class MLChangeProposal(Base):
    """What is proposed, why and by whom. Immutable; its status lives in
    ``ml_change_proposal_events``."""
    __tablename__ = "ml_change_proposals"

    proposal_id = Column(String(80), primary_key=True)
    kind = Column(String(30), nullable=False)              # retrain | threshold_change | rollback | promote | data_source_change
    model_name = Column(String(80), nullable=False)
    target_version_id = Column(String(80))                 # promote: the candidate
    summary = Column(Text, nullable=False)
    reason = Column(Text, nullable=False)
    payload = Column(JSON, nullable=False)                 # kind-specific details
    required_evidence = Column(JSON, nullable=False)       # [evidence kind] needed before approval
    monitoring_report_id = Column(String(80))              # the report that triggered it, if any
    opened_by = Column(String(120), nullable=False)
    opened_by_kind = Column(String(12), nullable=False)    # human | automated
    trigger = Column(String(60), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
    record_sha256 = Column(String(64), nullable=False)

    __table_args__ = (Index("ix_ml_change_proposals_model", "model_name", "created_at"),)


class MLChangeProposalEvent(Base):
    """Append-only history of one proposal. The newest row's ``to_status`` is
    the proposal's status. (proposal_id, seq) is the primary key, so two
    concurrent moves from the same state cannot both be written."""
    __tablename__ = "ml_change_proposal_events"

    proposal_id = Column(String(80), primary_key=True)
    seq = Column(Integer, primary_key=True, autoincrement=False)   # 1, 2, 3, ... per proposal
    event = Column(String(30), nullable=False)             # opened | evidence_attached | approved | rejected | executed | withdrawn | execution_refused
    from_status = Column(String(20))
    to_status = Column(String(20), nullable=False)
    actor = Column(String(120), nullable=False)
    actor_kind = Column(String(12), nullable=False)        # human | automated
    reason = Column(Text, nullable=False)
    details = Column(JSON, nullable=False)
    occurred_at = Column(DateTime(timezone=True), nullable=False)
    audit_seq = Column(Integer, nullable=False)

    __table_args__ = (
        # A decision or an execution is a human act. Held by the database too, so
        # a direct INSERT cannot record an automated approval.
        CheckConstraint("event NOT IN ('approved', 'rejected', 'executed') OR actor_kind = 'human'",
                        name="ck_ml_proposal_event_human_decision"),
        CheckConstraint("actor_kind IN ('human', 'automated')", name="ck_ml_proposal_event_actor_kind"),
    )


ML_GOVERNANCE_TABLES = [MLModelVersionRecord, MLGovernanceAuditLog, MLProductionPointer, MLMonitoringReport,
                        MLChangeProposal, MLChangeProposalEvent]
# The two original tables: their guards are always installed (a missing table is an error).
CORE_IMMUTABLE_TABLES = ("ml_model_version_records", "ml_governance_audit_log")
IMMUTABLE_TABLES = CORE_IMMUTABLE_TABLES + ("ml_monitoring_reports", "ml_change_proposals",
                                            "ml_change_proposal_events")


class GovernanceImmutableError(RuntimeError):
    pass


def _reject(table: str):
    def _raise(mapper, connection, target):
        raise GovernanceImmutableError(f"{table} is append-only: rows cannot be updated or deleted")
    return _raise


for _model in (MLModelVersionRecord, MLGovernanceAuditLog, MLMonitoringReport, MLChangeProposal,
               MLChangeProposalEvent):
    event.listen(_model, "before_update", _reject(_model.__tablename__))
    event.listen(_model, "before_delete", _reject(_model.__tablename__))


def _guard_sql(dialect: str, tables: tuple = IMMUTABLE_TABLES) -> list:
    stmts: list = []
    if dialect == "postgresql":
        stmts.append("""
            CREATE OR REPLACE FUNCTION ml_governance_append_only() RETURNS trigger AS $$
            BEGIN
              RAISE EXCEPTION 'ml governance table is append-only';
            END;
            $$ LANGUAGE plpgsql
        """)
        for t in tables:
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
        for t in tables:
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
    # The monitoring / proposal tables get their guards when they exist (a
    # database created before them, or a test that builds a subset). The two
    # original tables are never skipped.
    from sqlalchemy import inspect as _inspect
    insp = _inspect(engine)
    tables = tuple(t for t in IMMUTABLE_TABLES if t in CORE_IMMUTABLE_TABLES or insp.has_table(t))
    stmts = _guard_sql(engine.dialect.name, tables)
    if not stmts:
        return False
    from sqlalchemy import text
    with engine.begin() as conn:
        for stmt in stmts:
            conn.execute(text(stmt))
    return True
