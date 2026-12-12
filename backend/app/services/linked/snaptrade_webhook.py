"""SnapTrade webhook: HMAC verification and event handling.

The Signature header is base64(HMAC-SHA256(consumer_key, canonical JSON of the
payload)), with sorted keys and compact separators. Events older (or newer)
than 300 s are rejected. Every failure raises WebhookAuthError. The raw body,
the signature and the consumer key are never logged.
"""
import base64
import hashlib
import hmac
import json
import logging
import time
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.linked.delete import remove_connection
from app.services.linked.events import record_status_change
from app.services.linked.models import LinkedConnection, SnapTradeUser
from app.services.linked.plaid_webhook import WebhookAuthError
from app.services.linked.sync import sync_connection

logger = logging.getLogger(__name__)

MAX_SKEW_SECONDS = 300

__all__ = ["WebhookAuthError", "verify_snaptrade_webhook", "handle_snaptrade_event"]


def _event_epoch(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000 if value > 1e11 else float(value)
    if isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    return None


def verify_snaptrade_webhook(
    raw_body: bytes, signature: str | None, *, consumer_key: str, now: float | None = None
) -> dict:
    if not signature or not consumer_key:
        raise WebhookAuthError("missing signature or key")
    try:
        payload = json.loads(raw_body)
    except (TypeError, ValueError):
        raise WebhookAuthError("body is not JSON") from None
    if not isinstance(payload, dict):
        raise WebhookAuthError("body is not an object")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    expected = base64.b64encode(
        hmac.new(consumer_key.encode(), canonical.encode(), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(expected, signature.strip().encode("ascii", "replace")):
        raise WebhookAuthError("signature mismatch")
    ts = _event_epoch(payload.get("eventTimestamp"))
    if ts is None:
        raise WebhookAuthError("missing eventTimestamp")
    now = time.time() if now is None else now
    if abs(now - ts) > MAX_SKEW_SECONDS:
        raise WebhookAuthError("eventTimestamp out of window")
    return payload


def _set_status(db: Session, conn: LinkedConnection, status: str, code: str | None) -> None:
    record_status_change(db, conn, status, code)
    conn.status = status
    conn.last_error_code = code
    db.commit()


def handle_snaptrade_event(db: Session, payload: dict, *, sync=sync_connection) -> str:
    st_user = payload.get("userId")
    auth_id = payload.get("brokerageAuthorizationId")
    event = payload.get("eventType")
    if not isinstance(st_user, str) or not isinstance(auth_id, str) or not auth_id:
        return "ignored"
    # Bind the event to the owning user so a webhook for one SnapTrade user can
    # never touch another user's connection.
    conn = db.execute(
        select(LinkedConnection)
        .join(SnapTradeUser, SnapTradeUser.user_id == LinkedConnection.user_id)
        .where(
            LinkedConnection.provider == "snaptrade",
            LinkedConnection.provider_item_id == auth_id,
            SnapTradeUser.snaptrade_user_id == st_user,
        )
    ).scalars().first()
    if conn is None or conn.status == "pending":
        return "ignored"

    conn_id = conn.id
    action = "ignored"
    if event == "CONNECTION_BROKEN":
        _set_status(db, conn, "login_required", "CONNECTION_BROKEN")
        action = "login_required"
    elif event == "CONNECTION_FIXED":
        _set_status(db, conn, "active", None)
        sync(db, conn_id)
        action = "repaired"
    elif event == "CONNECTION_DELETED":
        remove_connection(db, conn_id, conn.user_id, call_provider=False)
        action = "revoked"
    elif event == "ACCOUNT_HOLDINGS_UPDATED":
        sync(db, conn_id)
        action = "synced"
    elif event == "ACCOUNT_TRANSACTIONS_INITIAL_UPDATE":
        conn.history_ready = True
        db.commit()
        sync(db, conn_id)
        action = "history_ready"
    elif event == "ACCOUNT_TRANSACTIONS_UPDATED":
        sync(db, conn_id)
        action = "synced"

    logger.info("snaptrade webhook event=%s connection=%s action=%s", event, conn_id, action)
    return action
