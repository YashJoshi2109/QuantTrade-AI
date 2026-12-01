"""Append-only trail of connection lifecycle and admin actions.

Rows carry no credential, provider token or portfolio data: event type, user,
connection id, provider, institution display name and one short detail
(a status, an error code or a mode). Callers own the commit. Each event is written inside a savepoint, so a failing
event write can never fail, or roll back, the change it describes.
"""
import logging

from sqlalchemy.orm import Session

from app.services.linked.models import LinkedConnection, LinkedEvent

logger = logging.getLogger(__name__)


def record_event(
    db: Session,
    event_type: str,
    *,
    user_id: int | None = None,
    actor_user_id: int | None = None,
    connection_id: str | None = None,
    provider: str | None = None,
    institution_name: str | None = None,
    detail: str | None = None,
) -> None:
    """Add one event in a savepoint. Never raises, does not commit the caller's work."""
    db.flush()  # the caller's own pending changes fail as theirs, never as an event failure
    try:
        with db.begin_nested():
            db.add(LinkedEvent(
                event_type=event_type[:40], user_id=user_id, actor_user_id=actor_user_id,
                connection_id=connection_id, provider=provider,
                institution_name=(institution_name or None) and institution_name[:255],
                detail=(detail or None) and detail[:100],
            ))
    except Exception as exc:
        logger.warning("linked_event_not_recorded type=%s code=%s", event_type[:40], type(exc).__name__)


def record_status_change(db: Session, conn: LinkedConnection, new_status: str, code: str | None = None) -> None:
    """Event for a real status change of a stored connection (call before assigning it)."""
    old = conn.status
    if old == new_status or old == "pending":
        return
    detail = f"{old}>{new_status}" + (f" {code}" if code else "")
    record_event(db, "status_changed", user_id=conn.user_id, connection_id=conn.id,
                 provider=conn.provider, institution_name=conn.institution_name, detail=detail)


def record_event_after_commit(db: Session, event_type: str, **fields) -> None:
    """Record and commit one event once the change it describes is already committed. Never raises."""
    record_event(db, event_type, **fields)
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("linked_event_not_recorded type=%s code=%s", event_type[:40], type(exc).__name__)
