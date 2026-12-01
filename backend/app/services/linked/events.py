"""Append-only trail of connection lifecycle and admin actions.

Rows carry no credential, provider token or portfolio data: event type, user,
connection id, provider, institution display name and one short detail
(a status, an error code or a mode). Callers own the commit, so an event is
written in the same transaction as the change it describes.
"""
from sqlalchemy.orm import Session

from app.services.linked.models import LinkedConnection, LinkedEvent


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
    """Add one event to the session. Does not commit."""
    db.add(LinkedEvent(
        event_type=event_type[:40], user_id=user_id, actor_user_id=actor_user_id,
        connection_id=connection_id, provider=provider,
        institution_name=(institution_name or None) and institution_name[:255],
        detail=(detail or None) and detail[:100],
    ))


def record_status_change(db: Session, conn: LinkedConnection, new_status: str, code: str | None = None) -> None:
    """Event for a real status change of a stored connection (call before assigning it)."""
    old = conn.status
    if old == new_status or old == "pending":
        return
    detail = f"{old}>{new_status}" + (f" {code}" if code else "")
    record_event(db, "status_changed", user_id=conn.user_id, connection_id=conn.id,
                 provider=conn.provider, institution_name=conn.institution_name, detail=detail)
