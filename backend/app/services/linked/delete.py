"""Disconnect linked connections and clean up stored data.

Plaid slots are lifetime, so nothing here touches ProviderSlot. The decrypted
credential is never logged.
"""
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.services.linked.models import LinkedConnection, SnapTradeUser
from app.services.linked.sync import get_provider, open_credential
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
            prov.remove(open_credential(db, conn))
        except Exception as exc:
            code = getattr(exc, "code", None) or type(exc).__name__
            logger.warning("linked remove provider error connection=%s code=%s", connection_id, code)
    db.delete(conn)
    db.commit()
    return True


def _remove_snaptrade_user(db: Session, user_id: int, snaptrade: LinkedProvider | None) -> None:
    """Best-effort: drop the SnapTrade user at the provider, then locally.

    Does nothing for a user without a SnapTradeUser row. The provider call is
    skipped when no SnapTrade keys are configured; the local row always goes.
    """
    row = db.get(SnapTradeUser, user_id)
    if row is None:
        return
    st_id = row.snaptrade_user_id
    if snaptrade is not None or (settings.SNAPTRADE_CLIENT_ID and settings.SNAPTRADE_CONSUMER_KEY):
        try:
            prov = snaptrade or get_provider("snaptrade")
            prov.delete_user(st_id)
        except Exception as exc:
            logger.warning("snaptrade delete_user failed user=%s code=%s", user_id,
                           getattr(exc, "code", None) or type(exc).__name__)
    try:
        db.delete(row)
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("snaptrade user row delete failed user=%s code=%s", user_id, type(exc).__name__)


def remove_all_for_user(db: Session, user_id: int, *, snaptrade=None) -> int:
    ids = db.execute(
        select(LinkedConnection.id).where(LinkedConnection.user_id == user_id)
    ).scalars().all()
    removed = 0
    for cid in ids:
        try:
            if remove_connection(db, cid, user_id, provider=_provider_for(db, cid, snaptrade)):
                removed += 1
        except Exception as exc:
            db.rollback()
            logger.warning("linked remove failed connection=%s code=%s", cid, type(exc).__name__)
    _remove_snaptrade_user(db, user_id, snaptrade)
    return removed


def _provider_for(db: Session, connection_id: str, snaptrade):
    """An injected SnapTrade provider applies only to SnapTrade connections."""
    if snaptrade is None:
        return None
    conn = db.get(LinkedConnection, connection_id)
    return snaptrade if conn is not None and conn.provider == "snaptrade" else None
