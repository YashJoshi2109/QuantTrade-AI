"""Plaid webhook: JWT verification and event handling.

Verification follows Plaid's scheme: the Plaid-Verification header is an ES256
JWT whose header carries a kid. The matching JWK comes from
/webhook_verification_key/get. Claims carry iat and the sha256 of the raw body.
Every failure raises WebhookAuthError. The raw body, the JWT and credentials
are never logged.
"""
import hashlib
import hmac
import logging
import threading
import time
from typing import Callable

from jose import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.linked.delete import remove_connection
from app.services.linked.models import LinkedConnection
from app.services.linked.sync import sync_connection

logger = logging.getLogger(__name__)

MAX_SKEW_SECONDS = 300
_NO_TIME_CHECKS = {
    "verify_exp": False, "verify_iat": False, "verify_nbf": False,
    "verify_aud": False, "verify_iss": False, "verify_sub": False,
    "verify_jti": False, "verify_at_hash": False, "require_exp": False,
    "require_iat": False, "require_nbf": False,
}


class WebhookAuthError(Exception):
    """The webhook could not be authenticated."""


class PlaidKeyCache:
    """Caches verification JWKs by kid. Failed lookups are not cached."""

    def __init__(self, fetch: Callable[[str], dict]):
        self._fetch = fetch
        self._keys: dict[str, dict] = {}
        self._lock = threading.Lock()

    def get(self, kid: str) -> dict:
        with self._lock:
            key = self._keys.get(kid)
        if key is not None:
            return key
        key = self._fetch(kid)
        with self._lock:
            self._keys[kid] = key
        return key


def _fetch_from_plaid(kid: str) -> dict:
    from plaid.model.webhook_verification_key_get_request import WebhookVerificationKeyGetRequest
    from app.services.linked.plaid_adapter import PlaidProvider

    client = PlaidProvider().client
    resp = client.webhook_verification_key_get(WebhookVerificationKeyGetRequest(key_id=kid))
    return resp.to_dict()["key"]


_default_cache: PlaidKeyCache | None = None
_default_cache_lock = threading.Lock()


def default_key_lookup() -> Callable[[str], dict]:
    global _default_cache
    with _default_cache_lock:
        if _default_cache is None:
            _default_cache = PlaidKeyCache(_fetch_from_plaid)
        return _default_cache.get


def verify_plaid_webhook(
    raw_body: bytes,
    jwt_header: str | None,
    *,
    key_lookup: Callable[[str], dict],
    now: float | None = None,
) -> None:
    if not jwt_header:
        raise WebhookAuthError("missing verification header")
    now = time.time() if now is None else now
    try:
        header = jwt.get_unverified_header(jwt_header)
        if header.get("alg") != "ES256":
            raise WebhookAuthError("unexpected alg")
        kid = header.get("kid")
        if not kid or not isinstance(kid, str):
            raise WebhookAuthError("missing kid")
        try:
            jwk = key_lookup(kid)
        except Exception as exc:
            raise WebhookAuthError("key lookup failed") from exc
        if not isinstance(jwk, dict) or jwk.get("expired_at") is not None:
            raise WebhookAuthError("verification key unusable")
        claims = jwt.decode(jwt_header, jwk, algorithms=["ES256"], options=_NO_TIME_CHECKS)
        iat = claims.get("iat")
        if isinstance(iat, bool) or not isinstance(iat, (int, float)):
            raise WebhookAuthError("missing iat")
        if iat < now - MAX_SKEW_SECONDS or iat > now + MAX_SKEW_SECONDS:
            raise WebhookAuthError("iat out of window")
        expected = claims.get("request_body_sha256")
        if not isinstance(expected, str):
            raise WebhookAuthError("missing body hash")
        actual = hashlib.sha256(raw_body).hexdigest()
        if not hmac.compare_digest(actual.encode(), expected.encode()):
            raise WebhookAuthError("body hash mismatch")
    except WebhookAuthError:
        raise
    except Exception as exc:
        raise WebhookAuthError("invalid verification token") from exc


def _set_status(db: Session, conn: LinkedConnection, status: str, code: str | None) -> None:
    conn.status = status
    conn.last_error_code = code
    db.commit()


def handle_plaid_event(db: Session, payload: dict, *, sync=sync_connection) -> str:
    item_id = payload.get("item_id")
    wtype = payload.get("webhook_type")
    code = payload.get("webhook_code")
    if not item_id or not isinstance(item_id, str):
        return "ignored"
    conn = db.execute(
        select(LinkedConnection).where(
            LinkedConnection.provider == "plaid",
            LinkedConnection.provider_item_id == item_id,
        )
    ).scalars().first()
    if conn is None:
        return "ignored"

    conn_id = conn.id
    action = "ignored"
    if wtype == "HOLDINGS" and code == "DEFAULT_UPDATE":
        sync(db, conn.id)
        action = "synced"
    elif wtype == "INVESTMENTS_TRANSACTIONS" and code == "HISTORICAL_UPDATE":
        conn.history_ready = True
        db.commit()
        sync(db, conn.id)
        action = "history_ready"
    elif wtype == "ITEM" and code == "ERROR":
        err = payload.get("error")
        err_code = (err.get("error_code") if isinstance(err, dict) else None) or "ITEM_ERROR"
        if err_code == "ITEM_LOGIN_REQUIRED":
            _set_status(db, conn, "login_required", err_code)
            action = "login_required"
        else:
            _set_status(db, conn, "error", str(err_code)[:100])
            action = "error"
    elif wtype == "ITEM" and code == "PENDING_DISCONNECT":
        _set_status(db, conn, "pending_disconnect", conn.last_error_code)
        action = "pending_disconnect"
    elif wtype == "ITEM" and code == "LOGIN_REPAIRED":
        _set_status(db, conn, "active", None)
        action = "repaired"
    elif wtype == "ITEM" and code in ("USER_PERMISSION_REVOKED", "USER_ACCOUNT_REVOKED"):
        remove_connection(db, conn.id, conn.user_id, call_provider=False)
        action = "revoked"

    logger.info("plaid webhook type=%s code=%s connection=%s action=%s", wtype, code, conn_id, action)
    return action
