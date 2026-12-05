"""Storage for the copilot semantic answer cache (spec 2026-11-29 section 3).

Two tables and one materialized view:

* ``copilot_answer_cache``: one row per stored answer. ``embedding`` is
  ``vector(<dim>)`` with an HNSW cosine index on PostgreSQL (pgvector) and a
  JSON array on SQLite, where lookups do brute-force cosine so tests run
  without pgvector.
* ``copilot_answer_cache_events``: one row per lookup / store decision
  (hit, miss, reject, store, refuse). Feeds the daily materialized view until
  the router's ``copilot_route_events`` table carries cache outcomes.
* ``mv_copilot_answer_cache_daily`` (PostgreSQL only): hits, misses,
  near-miss rejections, stores and estimated tokens saved per day and lane.

These tables live on their own declarative base, not ``app.db.database.Base``:
the ``vector`` column type only exists once the pgvector extension is
installed, and a failed CREATE TABLE inside the shared ``Base.metadata.create_all``
would abort creation of every table after it. ``ensure_answer_cache_storage``
creates the extension, the tables and the indexes, and fails soft: when the
extension cannot be created the cache reports itself unavailable and every
lookup is a miss.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

from sqlalchemy import JSON, Column, DateTime, Float, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import declarative_base
from sqlalchemy.types import TypeDecorator

logger = logging.getLogger(__name__)

AnswerCacheBase = declarative_base()

CACHE_TABLE = "copilot_answer_cache"
EVENTS_TABLE = "copilot_answer_cache_events"
DAILY_MV = "mv_copilot_answer_cache_daily"
HNSW_INDEX = "ix_copilot_answer_cache_embedding_hnsw"


def embed_dim() -> int:
    """Dimension of the pinned EMBED_MODEL (provider:model:dim), default 1536.

    Parsed here instead of importing bedrock_client so the model module stays
    import-light."""
    raw = os.getenv("EMBED_MODEL", "openai:text-embedding-3-small:1536")
    try:
        return int(raw.rpartition(":")[2])
    except ValueError:
        return 1536


_JSON = JSON().with_variant(JSONB(), "postgresql")


class PortableVector(TypeDecorator):
    """pgvector ``vector(dim)`` on PostgreSQL, JSON list elsewhere (SQLite tests)."""

    impl = JSON
    cache_ok = True

    def __init__(self, dim: int):
        super().__init__()
        self.dim = dim

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            from pgvector.sqlalchemy import Vector

            return dialect.type_descriptor(Vector(self.dim))
        return dialect.type_descriptor(JSON())

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return [float(x) for x in value]

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, str):  # defensive: raw '[1,2,3]' text
            value = [float(x) for x in value.strip("[]").split(",") if x.strip()]
        return [float(x) for x in value]


class CopilotAnswerCache(AnswerCacheBase):
    __tablename__ = CACHE_TABLE

    id = Column(Integer, primary_key=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    lane = Column(String(32), nullable=False)
    scope = Column(String(80), nullable=False)          # 'shared' | 'user:<id>'
    normalized_query = Column(Text, nullable=False)
    query_hash = Column(String(64), nullable=False)     # sha256(normalized_query)
    entities = Column(_JSON, nullable=False)            # tickers, periods, numbers, option legs, ...
    entity_key = Column(String(64), nullable=False)     # sha256 of canonical entities JSON
    tickers_key = Column(String(512), nullable=False, default="|")   # '|AAPL|MSFT|' for purge-by-ticker
    data_versions = Column(_JSON, nullable=False)       # {'quote:AAPL': '2026-11-29T15:00', 'kb': 'v3'}
    version_keys = Column(Text, nullable=False, default="|")         # '|kb|quote:AAPL|'
    embedding = Column(PortableVector(embed_dim()), nullable=False)
    embed_model = Column(String(128), nullable=False)   # EMBED_MODEL key the vector came from
    model = Column(String(128))                         # model that wrote the answer
    model_family = Column(String(64), nullable=False)
    prompt_version = Column(String(64), nullable=False)
    answer = Column(Text, nullable=False)
    citations = Column(_JSON)
    as_of = Column(String(64))
    expires_at = Column(DateTime(timezone=True), nullable=False)
    confidence = Column(Float)
    tokens_cost = Column(Integer)                       # tokens the original answer cost (saved per hit)
    hits = Column(Integer, nullable=False, default=0)
    last_hit_at = Column(DateTime(timezone=True))

    __table_args__ = (
        Index("ix_copilot_answer_cache_lane_scope", "lane", "scope", "expires_at"),
        Index("ix_copilot_answer_cache_entity_key", "entity_key"),
        Index("ix_copilot_answer_cache_expires", "expires_at"),
    )


class CopilotAnswerCacheEvent(AnswerCacheBase):
    __tablename__ = EVENTS_TABLE

    id = Column(Integer, primary_key=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    lane = Column(String(32), nullable=False)
    scope_kind = Column(String(8), nullable=False)      # shared | user
    event = Column(String(16), nullable=False)          # hit | miss | reject | store | refuse
    reason = Column(String(64))
    similarity = Column(Float)
    tokens_saved = Column(Integer)
    entry_id = Column(Integer)

    __table_args__ = (Index("ix_copilot_answer_cache_events_created", "created_at"),)


# ── storage bootstrap ───────────────────────────────────────────────────────

_state: Dict[str, Any] = {"ready": None, "reason": None, "dialect": None}


def storage_status() -> Dict[str, Any]:
    """{'ready': True|False|None (never checked), 'reason': str|None, 'dialect': str|None}."""
    return dict(_state)


def _set_state(ready: bool, reason: Optional[str], dialect: Optional[str]) -> bool:
    _state.update(ready=ready, reason=reason, dialect=dialect)
    return ready


def reset_storage_status() -> None:
    _set_state(None, None, None)  # type: ignore[arg-type]


def _ensure_vector_extension(engine) -> Optional[str]:
    """CREATE EXTENSION IF NOT EXISTS vector. Returns None on success, else the error."""
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        return None
    except Exception as exc:  # noqa: BLE001  (non-superuser role, extension not installed, ...)
        err = str(exc).splitlines()[0][:300]
    try:  # someone else may have created it already
        with engine.connect() as conn:
            if conn.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")).first():
                return None
    except Exception:  # noqa: BLE001
        pass
    return err


DAILY_MV_SQL = f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {DAILY_MV} AS
SELECT (created_at AT TIME ZONE 'UTC')::date AS day,
       lane,
       COUNT(*) FILTER (WHERE event = 'hit')    AS hits,
       COUNT(*) FILTER (WHERE event = 'miss')   AS misses,
       COUNT(*) FILTER (WHERE event = 'reject') AS rejections,
       COUNT(*) FILTER (WHERE event = 'store')  AS stores,
       COUNT(*) FILTER (WHERE event = 'refuse') AS refusals,
       COALESCE(SUM(tokens_saved) FILTER (WHERE event = 'hit'), 0) AS est_tokens_saved
FROM {EVENTS_TABLE}
GROUP BY 1, 2
"""


def ensure_daily_mv(engine) -> bool:
    """Create mv_copilot_answer_cache_daily (+ unique index for CONCURRENTLY). PostgreSQL only."""
    if engine is None or engine.dialect.name != "postgresql":
        return False
    try:
        with engine.begin() as conn:
            conn.execute(text(DAILY_MV_SQL))
            conn.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS ux_{DAILY_MV} ON {DAILY_MV} (day, lane)"))
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("answer cache: %s not created: %s", DAILY_MV, exc)
        return False


def refresh_answer_cache_daily_mv(engine) -> bool:
    """Refresh mv_copilot_answer_cache_daily; schedule after the close. No-op off PostgreSQL."""
    if engine is None or engine.dialect.name != "postgresql":
        return False
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            try:
                conn.execute(text(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {DAILY_MV}"))
            except Exception:  # noqa: BLE001  (first refresh of an unpopulated view)
                conn.execute(text(f"REFRESH MATERIALIZED VIEW {DAILY_MV}"))
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("answer cache: %s refresh failed: %s", DAILY_MV, exc)
        return False


def ensure_answer_cache_storage(engine) -> bool:
    """Create the extension, tables, HNSW index and daily view. Never raises.

    Returns True when the cache tables are usable. On PostgreSQL a missing
    pgvector extension disables the cache (logged) instead of failing startup."""
    if engine is None:
        return _set_state(False, "no database configured", None)
    dialect = engine.dialect.name
    if dialect == "postgresql":
        err = _ensure_vector_extension(engine)
        if err:
            logger.warning("answer cache disabled: pgvector extension unavailable: %s", err)
            print(f"⚠️ copilot answer cache disabled (pgvector unavailable): {err}")
            return _set_state(False, f"pgvector unavailable: {err}", dialect)
    try:
        AnswerCacheBase.metadata.create_all(bind=engine, checkfirst=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("answer cache disabled: table creation failed: %s", exc)
        return _set_state(False, f"table creation failed: {exc}", dialect)
    if dialect == "postgresql":
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    f"CREATE INDEX IF NOT EXISTS {HNSW_INDEX} ON {CACHE_TABLE} "
                    "USING hnsw (embedding vector_cosine_ops)"))
        except Exception as exc:  # noqa: BLE001  (pgvector < 0.5 has no HNSW; lookups still work, slower)
            logger.warning("answer cache: HNSW index not created: %s", exc)
        ensure_daily_mv(engine)
    return _set_state(True, None, dialect)
