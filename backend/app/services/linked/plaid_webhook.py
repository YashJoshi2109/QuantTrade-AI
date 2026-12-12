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
import math
import re
import threading
import time
from typing import Callable

from jose import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.linked.delete import remove_connection
from app.services.linked.events import record_status_change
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


_KID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


class WebhookAuthError(Exception):
    """The webhook could not be authenticated."""


def _check_kid(kid) -> str:
    """A kid comes from an unverified header: reject anything odd before any lookup."""
    if not isinstance(kid, str) or not _KID_RE.fullmatch(kid):
        raise WebhookAuthError("bad kid")
    return kid


class PlaidKeyCache:
    """Caches verification JWKs by kid, guarding Plaid's key endpoint.

    - A cached key is refetched after KEY_TTL when a token is free.
    - A kid whose fetch failed is refused for NEGATIVE_TTL without calling Plaid.
    - Fetches share one token bucket (FETCHES_PER_MINUTE across all callers).
      Unknown kids may not spend the last KNOWN_KID_RESERVE tokens; over the
      limit an unknown kid fails without calling Plaid.
    - A stale key is still served (its stored expired_at is null) when no
      token is free or the refresh fails; it is replaced only by a successful
      fetch and dropped only when that fetch shows expired_at set.
    """

    KEY_TTL = 24 * 3600
    NEGATIVE_TTL = 60
    FETCHES_PER_MINUTE = 10
    KNOWN_KID_RESERVE = 2  # tokens unknown kids can never spend: kept for refreshing known keys

    def __init__(self, fetch: Callable[[str], dict], *, clock: Callable[[], float] = time.monotonic):
        self._fetch = fetch
        self._clock = clock
        self._keys: dict[str, tuple[float, dict]] = {}  # kid -> (fetched_at, jwk)
        self._failed: dict[str, float] = {}  # kid -> refused until
        self._tokens = float(self.FETCHES_PER_MINUTE)
        self._refilled_at = clock()
        self._lock = threading.Lock()

    def _take_token(self, now: float, *, keep: int = 0) -> bool:
        """Spend one token, leaving at least ``keep`` in the bucket."""
        rate = self.FETCHES_PER_MINUTE / 60.0
        self._tokens = min(float(self.FETCHES_PER_MINUTE), self._tokens + (now - self._refilled_at) * rate)
        self._refilled_at = now
        if self._tokens < 1 + keep:
            return False
        self._tokens -= 1
        return True

    def get(self, kid: str) -> dict:
        _check_kid(kid)
        now = self._clock()
        with self._lock:
            cached = self._keys.get(kid)
            if cached is not None and now - cached[0] < self.KEY_TTL:
                return cached[1]
            if cached is not None:
                # Past its refresh age. Refresh only when a token is free (known
                # kids may use the reserve); otherwise keep serving the stale key,
                # whose stored expired_at is null, so a flood of unknown kids can
                # never starve genuine webhooks.
                if self._failed.get(kid, 0.0) > now or not self._take_token(now):
                    return cached[1]
            else:
                if self._failed.get(kid, 0.0) > now:
                    raise WebhookAuthError("key recently unavailable")
                if not self._take_token(now, keep=self.KNOWN_KID_RESERVE):
                    raise WebhookAuthError("key fetch rate limited")
        try:
            key = self._fetch(kid)
        except Exception:
            with self._lock:
                for k in [k for k, until in self._failed.items() if until <= now]:
                    del self._failed[k]
                self._failed[kid] = now + self.NEGATIVE_TTL
            if cached is not None:
                logger.warning("plaid webhook key refresh failed; serving cached key")
                return cached[1]  # never dropped on a failed refresh
            raise
        with self._lock:
            if isinstance(key, dict) and key.get("expired_at") is None:
                self._keys[kid] = (now, key)
            else:
                self._keys.pop(kid, None)  # Plaid says expired or unusable: never served again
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
        kid = _check_kid(header.get("kid"))
        try:
            jwk = key_lookup(kid)
        except WebhookAuthError:
            raise
        except Exception as exc:
            raise WebhookAuthError("key lookup failed") from exc
        if not isinstance(jwk, dict) or jwk.get("expired_at") is not None:
            raise WebhookAuthError("verification key unusable")
        claims = jwt.decode(jwt_header, jwk, algorithms=["ES256"], options=_NO_TIME_CHECKS)
        iat = claims.get("iat")
        if isinstance(iat, bool) or not isinstance(iat, (int, float)) or not math.isfinite(iat):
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
    record_status_change(db, conn, status, code)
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
