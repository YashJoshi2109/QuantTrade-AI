"""
Transactional email through Brevo, the only provider.

send_email_sync() returns (success, error_detail) for OTP flows. There is no
fallback: when Brevo fails the caller gets (False, detail).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional, Tuple

import httpx

from app.config import settings
from app.logging_setup import mask_email

logger = logging.getLogger("email_service")

BREVO_SEND_URL = "https://api.brevo.com/v3/smtp/email"
# Sent on every Brevo request. A CDN in front of an API can answer HTTP 403
# "error code: 1010" to default library user agents (Python-urllib); a named
# client is never mistaken for a bot.
USER_AGENT = "QuantTrade/1.0 (+https://www.quanttrade.us)"


def _strip_key(key: Optional[str]) -> Optional[str]:
    if key is None:
        return None
    s = key.strip()
    return s if s else None


def _brevo_sender_dict() -> dict:
    """Sender for Brevo — must be a verified sender in Brevo (SMTP & API)."""
    raw = (getattr(settings, "BREVO_FROM_EMAIL", None) or "").strip()
    if not raw:
        raw = "QuantTrade AI <noreply@quanttrade.us>"
    if "<" in raw and raw.endswith(">"):
        name, addr = raw.split("<", 1)
        return {"name": name.strip(), "email": addr.rstrip(">").strip()}
    return {"name": "QuantTrade AI", "email": raw.strip()}


def _truncate_body(text: str, max_len: int = 280) -> str:
    t = (text or "").replace("\n", " ").strip()
    if len(t) <= max_len:
        return t
    return t[: max_len - 3] + "..."


def _parse_json_id(data: Any) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    return data.get("messageId") or data.get("id")


def _failure_hint(status_code: int) -> str:
    """Operator hint that matches the failure class.

    401/403 mean the API key itself was rejected (revoked, disabled or wrong),
    so pointing at the sender address (the old fixed hint) sent debugging the
    wrong way. Prod reads the key from the deploy-written .env (GitHub Actions
    secret), which takes precedence over AWS Secrets Manager.
    """
    if status_code in (401, 403):
        return (
            "Brevo rejected the API key: rotate BREVO_API_KEY in the GitHub "
            "Actions secret (it overrides AWS Secrets Manager) and redeploy."
        )
    if status_code == 400:
        return "Check that BREVO_FROM_EMAIL is a verified sender/domain in Brevo."
    if status_code == 429:
        return "Brevo rate limit or daily quota reached."
    return "Brevo returned an unexpected error."


_KEY_CHECK_TTL = 900  # seconds, once Brevo gave a definite answer
_KEY_RETRY_TTL = 60   # seconds, when Brevo could not be reached (timeout, DNS, 5xx)
_KEY_CHECK_TIMEOUT = 8.0
_key_check_cache: dict[str, Any] = {"at": 0.0, "result": None, "detail": ""}


def _provider_error(r: Any) -> Tuple[str, str]:
    """(code, message) from a Brevo error body {"code","message"}. Brevo does
    not echo key material.

    Only the code goes to the public status page; the message (Brevo's IP
    message names the server's IP) goes to the server log only."""
    try:
        data = r.json()
    except Exception:
        return "", _truncate_body(getattr(r, "text", "") or "", 160)
    if not isinstance(data, dict):
        return "", ""
    code = str(data.get("code") or "")[:40]
    return code, _truncate_body(str(data.get("message") or ""), 160)


def _is_edge_block(r: Any) -> bool:
    text = (getattr(r, "text", "") or "")[:512].lower()
    server = str((getattr(r, "headers", None) or {}).get("server", "")).lower()
    return "error code: 1010" in text or ("cloudflare" in server and "<html" in text)


def _check_key(key: str) -> Tuple[str, str]:
    """(state, detail) from a cheap read-only call to Brevo.

    'ok' on HTTP 200 (or 429: rate limited, the key itself was accepted);
    'degraded' on 401/403 and other 4xx (revoked or wrong key, or an IP Brevo
    does not allow: the server log has Brevo's message); 'unreachable' on a
    timeout, network error, CDN block or 5xx, which says nothing about the
    key. A slow answer during a container start must not read as "key
    rejected" and stay cached for 15 minutes."""
    url, headers = "https://api.brevo.com/v3/account", {"api-key": key, "Accept": "application/json",
                                                         "User-Agent": USER_AGENT}
    try:
        r = httpx.get(url, headers=headers, timeout=_KEY_CHECK_TIMEOUT)
    except Exception as exc:
        return "unreachable", type(exc).__name__
    status = r.status_code
    if status == 200:
        return "ok", "HTTP 200"
    code, msg = _provider_error(r)
    if status == 403 and _is_edge_block(r):
        # A CDN in front of Brevo refused the client ("error code: 1010");
        # the key was never looked at.
        logger.warning("Email key check: Brevo request blocked at the CDN (HTTP 403 1010)")
        return "unreachable", "HTTP 403 blocked by CDN (1010)"
    detail = f"HTTP {status}" + (f" {code}" if code else "")
    logger.warning("Email key check: Brevo answered %s%s", detail, f" ({msg})" if msg else "")
    if status == 429:
        return "ok", detail
    if status >= 500:
        return "unreachable", detail
    return "degraded", detail


def email_provider_snapshot() -> Tuple[str, str]:
    """(state, detail) of the last Brevo key check, from one copy of the cache.

    state is email_provider_status(). detail is the HTTP status and Brevo's
    error code only, e.g. "HTTP 401 unauthorized": no key material and no
    provider message (those go to the server log)."""
    email_provider_status()
    snap = dict(_key_check_cache)
    return snap["result"], snap.get("detail") or ""


def email_provider_status() -> str:
    """'ok' if Brevo accepts the key, 'degraded' if Brevo answered that it
    rejects the key, 'unreachable' if Brevo could not be reached (so nothing
    is known about the key), 'not_configured' if there is no key.

    Cached for 15 minutes (60 s while unreachable) so /health does not call
    Brevo on every probe. Never includes key material.
    """
    import time

    now = time.monotonic()
    cached = _key_check_cache["result"]
    ttl = _KEY_RETRY_TTL if cached == "unreachable" else _KEY_CHECK_TTL
    if cached is not None and now - _key_check_cache["at"] < ttl:
        return cached
    key = _strip_key(getattr(settings, "BREVO_API_KEY", None))
    if not key:
        result, detail = "not_configured", ""
    else:
        result, detail = _check_key(key)
        if result != "ok":
            logger.warning("Email provider key check failed: Brevo %s", detail)
    _key_check_cache.update(at=now, result=result, detail=detail)
    return result


def send_email_sync(
    to: str,
    subject: str,
    html: str,
    *,
    text_plain: Optional[str] = None,
    reply_to: Optional[str] = None,
) -> Tuple[bool, str]:
    """Send through Brevo. Returns (True, "") or (False, error_detail); no fallback."""
    brevo_key = _strip_key(getattr(settings, "BREVO_API_KEY", None))
    if not brevo_key:
        return False, "No email provider configured (set BREVO_API_KEY)."

    payload: dict[str, Any] = {
        "sender": _brevo_sender_dict(),
        "to": [{"email": to}],
        "subject": subject,
        "htmlContent": html,
    }
    if text_plain:
        payload["textContent"] = text_plain
    if reply_to:
        payload["replyTo"] = {"email": reply_to}

    try:
        r = httpx.post(
            BREVO_SEND_URL,
            json=payload,
            headers={
                "api-key": brevo_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            timeout=15.0,
        )
        if r.status_code in (200, 201):
            mid = None
            try:
                mid = _parse_json_id(r.json())
            except Exception:
                pass
            logger.info("Email sent via Brevo to %s messageId=%s", mask_email(to), mid or "n/a")
            return True, ""
        msg = _truncate_body(r.text)
        detail = f"Brevo HTTP {r.status_code}: {msg}. {_failure_hint(r.status_code)}"
        logger.warning("Brevo failed: %s", detail)
        return False, detail
    except Exception as exc:
        logger.warning("Brevo exception: %s", exc)
        return False, f"Brevo error: {exc}"


async def send_email(
    to: str,
    subject: str,
    html: str,
    *,
    text_plain: Optional[str] = None,
    reply_to: Optional[str] = None,
) -> bool:
    """Async wrapper; returns True on success."""
    ok, _ = await asyncio.to_thread(
        send_email_sync,
        to,
        subject,
        html,
        text_plain=text_plain,
        reply_to=reply_to,
    )
    return ok
