"""Disconnect linked connections and clean up stored data.

Plaid slots are lifetime, so nothing here touches ProviderSlot. The decrypted
credential is never logged.
"""
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.linked import crypto
from app.services.linked.models import LinkedConnection
from app.services.linked.sync import get_provider
from app.services.linked.types import LinkedProvider

logger = logging.getLogger(__name__)


def remove_connection(
    db: Session,
    connection_id: str,
    user_id: int,
    *,
    provider: LinkedProvider | None = None,
    call_provider: bool = True,
) -> bool:
    conn = db.get(LinkedConnection, connection_id)
    if conn is None or conn.user_id != user_id:
        return False
    if call_provider:
        try:
            prov = provider or get_provider(conn.provider)
            prov.remove(crypto.open_(conn.credential_enc))
        except Exception as exc:
            code = getattr(exc, "code", None) or type(exc).__name__
            logger.warning("linked remove provider error connection=%s code=%s", connection_id, code)
    db.delete(conn)
    db.commit()
    return True


def remove_all_for_user(db: Session, user_id: int) -> int:
    ids = db.execute(
        select(LinkedConnection.id).where(LinkedConnection.user_id == user_id)
    ).scalars().all()
    removed = 0
    for cid in ids:
        try:
            if remove_connection(db, cid, user_id):
                removed += 1
        except Exception as exc:
            db.rollback()
            logger.warning("linked remove failed connection=%s code=%s", cid, type(exc).__name__)
    return removed
