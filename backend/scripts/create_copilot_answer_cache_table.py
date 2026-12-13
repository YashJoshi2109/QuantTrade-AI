"""
Create the copilot semantic answer cache storage ahead of a deploy. Idempotent.

  * CREATE EXTENSION IF NOT EXISTS vector (PostgreSQL; needs a role allowed to create it)
  * copilot_answer_cache (embedding vector(<EMBED_MODEL dim>) + HNSW cosine index)
  * copilot_answer_cache_events
  * mv_copilot_answer_cache_daily (PostgreSQL only)

The app also does this on startup (app.main._create_db_tables) and fails soft
when pgvector is unavailable. Pass --refresh-mv to refresh the daily view now
(schedule this after the close).
Run: cd backend && python scripts/create_copilot_answer_cache_table.py [--refresh-mv]
"""
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.database import engine
from app.models.copilot_answer_cache import (ensure_answer_cache_storage, refresh_answer_cache_daily_mv,
                                             storage_status)


def migrate(refresh_mv: bool = False) -> int:
    ok = ensure_answer_cache_storage(engine)
    st = storage_status()
    print(f"  answer cache storage ready={st['ready']} dialect={st['dialect']} reason={st['reason']}")
    if ok and refresh_mv:
        print(f"  mv_copilot_answer_cache_daily refreshed: {refresh_answer_cache_daily_mv(engine)}")
    print("Migration complete: copilot_answer_cache" if ok else "Migration FAILED: copilot_answer_cache")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(migrate(refresh_mv="--refresh-mv" in sys.argv))
