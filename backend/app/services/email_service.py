"""
Transactional email: Brevo (primary) with optional Resend fallback.

send_email_sync() returns (success, error_detail) for OTP flows.
When both BREVO_API_KEY and RESEND_API_KEY are set, delete-account OTP uses
send_redundant_transactional_email_sync() so two independent paths can deliver the same code.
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
RESEND_SEND_URL = "https://api.resend.com/emails"
# Sent on every Brevo / Resend request. api.resend.com sits behind Cloudflare,
# which answers HTTP 403 "error code: 1010" to some default library user
# agents (Python-urllib); a named client is never mistaken for a bot.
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


def _resend_from_header() -> str:
    """Resend `from` must be a verified domain or Resend's onboarding address."""
    raw = (getattr(settings, "RESEND_FROM_EMAIL", None) or "").strip()
    if raw:
        return raw
    return "QuantTrade AI <onboarding@resend.dev>"


def _truncate_body(text: str, max_len: int = 280) -> str:
    t = (text or "").replace("\n", " ").strip()
    if len(t) <= max_len:
        return t
    return t[: max_len - 3] + "..."


def _parse_json_id(data: Any) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    return data.get("messageId") or data.get("id")


def _failure_hint(provider: str, status_code: int, key_var: str, from_var: str) -> str:
    """Operator hint that matches the failure class.

    401/403 mean the API key itself was rejected (revoked, disabled or wrong),
    so pointing at the sender address (the old fixed hint) sent debugging the
    wrong way. Prod reads the key from the deploy-written .env (GitHub Actions
    secret), which takes precedence over AWS Secrets Manager.
    """
    if status_code in (401, 403):
        return (
            f"{provider} rejected the API key: rotate {key_var} in the GitHub "
            "Actions secret (it overrides AWS Secrets Manager) and redeploy."
        )
    if status_code == 400:
        return f"Check that {from_var} is a verified sender/domain in {provider}."
    if status_code == 429:
        return f"{provider} rate limit or daily quota reached."
    return f"{provider} returned an unexpected error."


_KEY_CHECK_TTL = 900  # seconds, once a provider gave a definite answer
_KEY_RETRY_TTL = 60   # seconds, when no provider could be reached (timeout, DNS, 5xx)
_KEY_CHECK_TIMEOUT = 8.0
_key_check_cache: dict[str, Any] = {"at": 0.0, "result": None, "details": {}, "verdicts": {}}

# verdicts of one key check
KEY_OK, KEY_REJECTED, KEY_UNREACHABLE = "ok", "rejected", "unreachable"


def _provider_error(r: Any) -> Tuple[str, str]:
    """(code, message) from a provider error body: Brevo {"code","message"},
    Resend {"name","message"}. Neither API echoes key material.

    Only the code goes to the public status page; the message (Brevo's IP
    message names the server's IP) goes to the server log only."""
    try:
        data = r.json()
    except Exception:
        return "", _truncate_body(getattr(r, "text", "") or "", 160)
    if not isinstance(data, dict):
        return "", ""
    code = str(data.get("code") or data.get("name") or "")[:40]
    return code, _truncate_body(str(data.get("message") or ""), 160)


def _is_edge_block(r: Any) -> bool:
    text = (getattr(r, "text", "") or "")[:512].lower()
    server = str((getattr(r, "headers", None) or {}).get("server", "")).lower()
    return "error code: 1010" in text or ("cloudflare" in server and "<html" in text)


def _check_key(provider: str, key: str) -> Tuple[str, str]:
    """(verdict, detail) from a cheap read-only call.

    KEY_OK on HTTP 200; KEY_REJECTED on 401/403 (revoked or wrong key, or
    an IP Brevo does not allow: the server log has the provider's message);
    KEY_UNREACHABLE on a timeout, network error or 5xx, which says nothing
    about the key. The old check returned False for a 3 s timeout too, so a
    slow answer during a container start was reported as "every key was
    rejected" and cached for 15 minutes."""
    if provider == "brevo":
        url, headers = "https://api.brevo.com/v3/account", {"api-key": key, "Accept": "application/json",
                                                              "User-Agent": USER_AGENT}
    else:
        url, headers = "https://api.resend.com/domains", {"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT}
    try:
        r = httpx.get(url, headers=headers, timeout=_KEY_CHECK_TIMEOUT)
    except Exception as exc:
        return KEY_UNREACHABLE, type(exc).__name__
    status = r.status_code
    if status == 200:
        return KEY_OK, "HTTP 200"
    code, msg = _provider_error(r)
    if status == 403 and _is_edge_block(r):
        # Cloudflare in front of the provider refused the client (bot check,
        # "error code: 1010"); the key was never looked at.
        logger.warning("Email key check: %s request blocked at the provider's CDN (HTTP 403 1010)", provider)
        return KEY_UNREACHABLE, "HTTP 403 blocked by CDN (1010)"
    detail = f"HTTP {status}" + (f" {code}" if code else "")
    logger.warning("Email key check: %s answered %s%s", provider, detail, f" ({msg})" if msg else "")
    # Resend: a key limited to "Sending access" may not list domains, but it
    # can still send, which is all we need it for.
    if provider == "resend" and status in (401, 403) and code == "restricted_api_key":
        return KEY_OK, "send-only key"
    if status in (401, 403):
        return KEY_REJECTED, detail
    if status == 429:
        return KEY_OK, detail  # rate limited: the key itself was accepted
    if status >= 500:
        return KEY_UNREACHABLE, detail
    return KEY_REJECTED, detail


def _key_is_valid(provider: str, key: str) -> bool:
    """Cheap read-only call that only succeeds with a valid, enabled key."""
    return _check_key(provider, key)[0] == KEY_OK


def email_provider_details() -> dict[str, str]:
    """Per-provider result of the last key check, e.g. {"brevo": "HTTP 401 unauthorized"}.

    HTTP status and the provider's error code only: no key material and no
    provider message (those go to the server log)."""
    email_provider_status()
    return dict(_key_check_cache.get("details") or {})


def email_provider_snapshot() -> Tuple[str, dict[str, str], dict[str, str]]:
    """(state, verdicts, details) of one key check.

    email_provider_status() is 'ok' as soon as one key is accepted, so it
    cannot show a rejected fallback key; the status page reads the
    per-provider verdicts (KEY_OK, KEY_REJECTED, KEY_UNREACHABLE) from here.
    All three values come from one copy of the cache: three separate calls
    could straddle a refresh and describe different checks."""
    email_provider_status()
    snap = dict(_key_check_cache)
    return snap["result"], dict(snap.get("verdicts") or {}), dict(snap.get("details") or {})


def email_provider_verdicts() -> dict[str, str]:
    return email_provider_snapshot()[1]


def email_provider_status() -> str:
    """'ok' if at least one configured provider accepts its key, 'degraded' if
    keys are configured and every provider answered that it rejects its key,
    'unreachable' if no provider accepted a key and at least one could not be
    reached (so nothing is known about that key), 'not_configured' otherwise.

    Cached for 15 minutes (60 s while a provider is unreachable) so /health
    does not call the providers on every probe. Never includes key material.
    """
    import time

    now = time.monotonic()
    cached = _key_check_cache["result"]
    # Retry soon while any provider could not be reached, also when the other
    # one accepted its key: "could not be reached" must not stay up for 15 min.
    waiting = cached == "unreachable" or KEY_UNREACHABLE in (_key_check_cache.get("verdicts") or {}).values()
    ttl = _KEY_RETRY_TTL if waiting else _KEY_CHECK_TTL
    if cached is not None and now - _key_check_cache["at"] < ttl:
        return cached
    keys = {
        "brevo": _strip_key(getattr(settings, "BREVO_API_KEY", None)),
        "resend": _strip_key(getattr(settings, "RESEND_API_KEY", None)),
    }
    configured = {name: key for name, key in keys.items() if key}
    details: dict[str, str] = {}
    verdicts: dict[str, str] = {}
    if not configured:
        result = "not_configured"
    else:
        for name, key in configured.items():
            verdicts[name], details[name] = _check_key(name, key)
        bad = {n: details[n] for n, v in verdicts.items() if v != KEY_OK}
        if bad:
            logger.warning("Email provider key check failed: %s",
                           "; ".join(f"{n} {d}" for n, d in sorted(bad.items())))
        if any(v == KEY_OK for v in verdicts.values()):
            result = "ok"
        elif any(v == KEY_UNREACHABLE for v in verdicts.values()):
            result = "unreachable"
        else:
            result = "degraded"
    _key_check_cache.update(at=now, result=result, details=details, verdicts=verdicts)
    return result


def _send_brevo_sync(
    to: str,
    subject: str,
    html: str,
    text_plain: Optional[str] = None,
    reply_to: Optional[str] = None,
) -> Tuple[bool, str]:
    brevo_key = _strip_key(getattr(settings, "BREVO_API_KEY", None))
    if not brevo_key:
        return False, "Brevo not configured"

    brevo_sender = _brevo_sender_dict()
    payload: dict[str, Any] = {
        "sender": brevo_sender,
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
        detail = f"Brevo HTTP {r.status_code}: {msg}. {_failure_hint('Brevo', r.status_code, 'BREVO_API_KEY', 'BREVO_FROM_EMAIL')}"
        logger.warning("Brevo failed: %s", detail)
        return False, detail
    except Exception as exc:
        logger.warning("Brevo exception: %s", exc)
        return False, f"Brevo error: {exc}"


def _send_resend_sync(
    to: str,
    subject: str,
    html: str,
    text_plain: Optional[str] = None,
) -> Tuple[bool, str]:
    resend_key = _strip_key(getattr(settings, "RESEND_API_KEY", None))
    if not resend_key:
        return False, "Resend not configured"

    body: dict[str, Any] = {
        "from": _resend_from_header(),
        "to": [to],
        "subject": subject,
        "html": html,
    }
    if text_plain:
        body["text"] = text_plain

    try:
        r = httpx.post(
            RESEND_SEND_URL,
            json=body,
            headers={
                "Authorization": f"Bearer {resend_key}",
                "Content-Type": "application/json",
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
            logger.info("Email sent via Resend to %s id=%s", mask_email(to), mid or "n/a")
            return True, ""
        msg = _truncate_body(r.text)
        detail = f"Resend HTTP {r.status_code}: {msg}. {_failure_hint('Resend', r.status_code, 'RESEND_API_KEY', 'RESEND_FROM_EMAIL')}"
        logger.warning("Resend failed: %s", detail)
        return False, detail
    except Exception as exc:
        logger.warning("Resend exception: %s", exc)
        return False, f"Resend error: {exc}"


def send_email_sync(
    to: str,
    subject: str,
    html: str,
    *,
    text_plain: Optional[str] = None,
    reply_to: Optional[str] = None,
) -> Tuple[bool, str]:
    """
    Try Brevo first, then Resend. Succeeds on first provider that accepts the message.
    """
    errors: list[str] = []
    if _strip_key(getattr(settings, "BREVO_API_KEY", None)):
        ok, err = _send_brevo_sync(to, subject, html, text_plain, reply_to)
        if ok:
            return True, ""
        errors.append(err)
    if _strip_key(getattr(settings, "RESEND_API_KEY", None)):
        ok, err = _send_resend_sync(to, subject, html, text_plain)
        if ok:
            return True, ""
        errors.append(err)
    if not errors:
        return (
            False,
            "No email provider configured (set BREVO_API_KEY and/or RESEND_API_KEY).",
        )
    return False, "; ".join(errors)


def send_redundant_transactional_email_sync(
    to: str,
    subject: str,
    html: str,
    *,
    text_plain: Optional[str] = None,
    reply_to: Optional[str] = None,
) -> Tuple[bool, str]:
    """
    When both Brevo and Resend are configured, send through both in parallel (same content).
    Succeeds if at least one provider accepts — improves delivery when one path drops mail.
    With only one provider configured, behaves like send_email_sync.
    """
    brevo_on = bool(_strip_key(getattr(settings, "BREVO_API_KEY", None)))
    resend_on = bool(_strip_key(getattr(settings, "RESEND_API_KEY", None)))
    if not brevo_on and not resend_on:
        return (
            False,
            "No email provider configured (set BREVO_API_KEY and/or RESEND_API_KEY).",
        )
    if not (brevo_on and resend_on):
        return send_email_sync(to, subject, html, text_plain=text_plain, reply_to=reply_to)

    b_ok, b_err = _send_brevo_sync(to, subject, html, text_plain, reply_to)
    r_ok, r_err = _send_resend_sync(to, subject, html, text_plain)
    logger.info(
        "Redundant transactional send to %s: brevo_ok=%s resend_ok=%s",
        mask_email(to),
        b_ok,
        r_ok,
    )
    if b_ok or r_ok:
        return True, ""
    return False, f"{b_err}; {r_err}"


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
