"""Disconnect linked connections and clean up stored data.

Plaid slots are lifetime, so nothing here touches ProviderSlot. The decrypted
credential is never logged. When the provider removal fails, the item id and
sealed credential are kept in ``linked_pending_removals`` (written before the
connection row goes) and the daily job retries them; the provider item id is
logged then, never the credential.
"""
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.services.linked import crypto
from app.services.linked.events import record_event
from app.services.linked.models import LinkedConnection, LinkedPendingRemoval, SnapTradeUser
from app.services.linked.sync import get_provider, open_credential
from app.services.linked.types import LinkedProvider

logger = logging.getLogger(__name__)

RETRY_BATCH = 5  # pending removals retried per daily run
GIVE_UP_ATTEMPTS = 30  # after this many failures the row is kept but no longer retried


def _error_code(exc: Exception) -> str:
    return str(getattr(exc, "code", None) or type(exc).__name__)[:100]


def _item_gone(exc: Exception) -> bool:
    """The provider says the item no longer exists, so there is nothing to remove."""
    if getattr(exc, "code", None) == "ITEM_NOT_FOUND":  # Plaid
        return True
    from app.services.linked.snaptrade_adapter import SnapTradeError
    return isinstance(exc, SnapTradeError) and exc.status == 404


def _is_placeholder(provider_item_id: str | None, credential_enc: str | None) -> bool:
    """An in-flight exchange placeholder: no Item exists at the provider for it."""
    return not credential_enc or not provider_item_id or provider_item_id.startswith("pending:")


def record_pending_removal(
    db: Session, provider: str, provider_item_id: str, credential_enc: str, error_code: str | None,
) -> None:
    """Keep an item whose removal failed so the daily job can retry it. Commits.

    Never records a placeholder (empty credential or a ``pending:`` id).
    """
    if _is_placeholder(provider_item_id, credential_enc):
        return
    db.add(LinkedPendingRemoval(
        provider=provider, provider_item_id=provider_item_id, credential_enc=credential_enc,
        attempts=1, last_error_code=(error_code or "")[:100] or None,
    ))
    db.commit()


def remove_connection(
    db: Session,
    connection_id: str,
    user_id: int,
    *,
    provider: LinkedProvider | None = None,
    call_provider: bool = True,
    actor_user_id: int | None = None,
) -> bool:
    """Remove at the provider, then delete the row and its data.

    ``call_provider=False`` (the provider already revoked the item) skips the
    provider call and records nothing; so does a pending placeholder, for
    which no Item exists. Any other failed removal, including a
    switched-off provider, leaves a pending-removal record first.
    ``actor_user_id`` is set when an admin disconnects for the user.
    """
    conn = db.get(LinkedConnection, connection_id)
    if conn is None or conn.user_id != user_id:
        return False
    if call_provider and not _is_placeholder(conn.provider_item_id, conn.credential_enc):
        credential = None
        try:
            # Assembled before the provider is chosen, so a switched-off provider
            # still leaves a usable credential for the retry.
            credential = open_credential(db, conn)
            prov = provider or get_provider(conn.provider)
            prov.remove(credential)
        except Exception as exc:
            code = _error_code(exc)
            logger.warning("linked remove provider error connection=%s item=%s code=%s",
                           connection_id, conn.provider_item_id, code)
            if not _item_gone(exc):
                sealed = (crypto.seal(credential)
                          if credential is not None and conn.provider == "snaptrade" else conn.credential_enc)
                db.add(LinkedPendingRemoval(
                    provider=conn.provider, provider_item_id=conn.provider_item_id,
                    credential_enc=sealed, attempts=1, last_error_code=code,
                ))
                db.flush()  # the record is committed with the delete below, never after it
    record_event(db, "disconnected", user_id=conn.user_id, actor_user_id=actor_user_id,
                 connection_id=conn.id, provider=conn.provider, institution_name=conn.institution_name,
                 detail="admin" if actor_user_id else ("user" if call_provider else "provider_revoked"))
    db.delete(conn)
    db.commit()
    return True


def retry_pending_removals(db: Session, *, limit: int = RETRY_BATCH) -> int:
    """Retry up to ``limit`` failed removals; returns how many were cleared.

    A row is deleted on success or when the provider says the item is gone. A
    SnapTrade row waits while SnapTrade is off (nothing is sent to it).
    """
    query = select(LinkedPendingRemoval).where(LinkedPendingRemoval.attempts < GIVE_UP_ATTEMPTS)
    # Fewest attempts first, so rows that keep failing never block newer ones.
    if not settings.SNAPTRADE_ENABLED:
        query = query.where(LinkedPendingRemoval.provider != "snaptrade")
    rows = db.execute(query.order_by(LinkedPendingRemoval.attempts, LinkedPendingRemoval.created_at).limit(limit)).scalars().all()
    cleared = 0
    for row in rows:
        if try_remove_row(db, row):
            cleared += 1
    return cleared


def try_remove_row(db: Session, row: LinkedPendingRemoval, *, provider: LinkedProvider | None = None) -> bool:
    """One removal attempt for a pending row. True when the row was cleared.

    A failure raises the attempt count and records the error code. Commits.
    """
    try:
        (provider or get_provider(row.provider)).remove(crypto.open_(row.credential_enc))
    except Exception as exc:
        if not _item_gone(exc):
            row.attempts += 1
            row.last_error_code = _error_code(exc)
            db.commit()
            if row.attempts >= GIVE_UP_ATTEMPTS:
                logger.error("linked_pending_removal_gave_up item=%s code=%s attempts=%s",
                             row.provider_item_id, row.last_error_code, row.attempts)
            else:
                logger.warning("linked pending removal failed item=%s code=%s attempts=%s",
                               row.provider_item_id, row.last_error_code, row.attempts)
            return False
    logger.info("linked pending removal cleared id=%s", row.id)
    db.delete(row)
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
