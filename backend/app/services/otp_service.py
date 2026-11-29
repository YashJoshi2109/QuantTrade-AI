"""
OTP (One-Time Password) service for email verification.
Uses Redis when available, with an in-memory fallback for local dev.
Email delivery via Brevo with optional Resend fallback / dual send for account deletion.
"""
import secrets
import string
import time
from datetime import timedelta
from typing import Dict, Optional, Tuple

import logging

import redis

from app.config import settings

# OTP config
OTP_LENGTH = 6
OTP_EXPIRY_MINUTES = 10
OTP_REDIS_PREFIX = "otp:"
OTP_RATE_LIMIT_PREFIX = "otp_limit:"
OTP_RATE_LIMIT_SECONDS = 30  # 1 OTP per 30 seconds per email
OTP_MAX_ATTEMPTS = 5  # wrong guesses before the OTP is burned
OTP_ATTEMPTS_PREFIX = "otp_attempts:"
_memory_attempts: Dict[str, int] = {}

_redis_client: Optional[redis.Redis] = None

# In-memory fallback stores (used when Redis is unavailable)
_memory_otp_store: Dict[str, Tuple[str, float]] = {}
_memory_rate_limit: Dict[str, float] = {}
_memory_delete_otp_store: Dict[str, Tuple[str, float]] = {}

DELETE_OTP_REDIS_PREFIX = "acct_del_otp:"
DELETE_OTP_EXPIRY_MINUTES = 15

logger = logging.getLogger("otp_service")


def _get_redis() -> Optional[redis.Redis]:
    global _redis_client
    if _redis_client is None:
        try:
            redis_url = getattr(settings, "CELERY_BROKER_URL", "redis://localhost:6379/0")
            _redis_client = redis.from_url(redis_url, decode_responses=True)
        except Exception:
            _redis_client = None
    return _redis_client


def generate_otp() -> str:
    """Generate a 6-digit numeric OTP."""
    return "".join(secrets.choice(string.digits) for _ in range(OTP_LENGTH))


def store_otp(email: str, otp: str) -> bool:
    """
    Store OTP with expiry.

    Uses Redis when available; otherwise falls back to in-memory storage so
    local development still works even without Redis running.
    """
    key = email.lower()
    r = _get_redis()

    if r:
        try:
            redis_key = f"{OTP_REDIS_PREFIX}{key}"
            r.setex(redis_key, timedelta(minutes=OTP_EXPIRY_MINUTES), otp)
            return True
        except Exception:
            # Fall back to in-memory store
            pass

    expiry = time.time() + OTP_EXPIRY_MINUTES * 60
    _memory_otp_store[key] = (otp, expiry)
    return True


def _register_failed_attempt(key: str, r) -> None:
    """Count wrong guesses; burn the OTP after OTP_MAX_ATTEMPTS (brute-force guard)."""
    attempts = None
    if r:
        try:
            akey = f"{OTP_ATTEMPTS_PREFIX}{key}"
            attempts = r.incr(akey)
            r.expire(akey, OTP_EXPIRY_MINUTES * 60)
            if attempts >= OTP_MAX_ATTEMPTS:
                r.delete(f"{OTP_REDIS_PREFIX}{key}", akey)
        except Exception:
            attempts = None
    if attempts is None:
        _memory_attempts[key] = _memory_attempts.get(key, 0) + 1
        if _memory_attempts[key] >= OTP_MAX_ATTEMPTS:
            _memory_otp_store.pop(key, None)
            _memory_attempts.pop(key, None)


def verify_otp(email: str, otp: str) -> bool:
    """Verify OTP and delete from store if valid. Wrong guesses are counted."""
    key = email.lower()
    r = _get_redis()
    if _verify_otp_inner(key, otp, r):
        _memory_attempts.pop(key, None)
        if r:
            try:
                r.delete(f"{OTP_ATTEMPTS_PREFIX}{key}")
            except Exception:
                pass
        return True
    _register_failed_attempt(key, r)
    return False


def _verify_otp_inner(key: str, otp: str, r) -> bool:

    if r:
        try:
            redis_key = f"{OTP_REDIS_PREFIX}{key}"
            stored = r.get(redis_key)
            if stored and secrets.compare_digest(str(stored), str(otp)):
                r.delete(redis_key)
                return True
        except Exception:
            # Fall through to in-memory store
            pass

    # In-memory fallback
    data = _memory_otp_store.get(key)
    if not data:
        return False

    stored_otp, expiry = data
    if time.time() > expiry:
        # Expired
        _memory_otp_store.pop(key, None)
        return False

    if secrets.compare_digest(str(stored_otp), str(otp)):
        _memory_otp_store.pop(key, None)
        return True

    return False


def check_rate_limit(email: str) -> bool:
    """Returns True if email can request new OTP (not rate limited)."""
    key = email.lower()
    r = _get_redis()

    if r:
        try:
            redis_key = f"{OTP_RATE_LIMIT_PREFIX}{key}"
            return r.get(redis_key) is None
        except Exception:
            # Fall back to in-memory
            pass

    # In-memory fallback
    last_ts = _memory_rate_limit.get(key)
    if last_ts is None:
        return True
    return (time.time() - last_ts) >= OTP_RATE_LIMIT_SECONDS


def get_rate_limit_remaining_seconds(email: str) -> int:
    """
    Return seconds remaining before the next OTP request is allowed.
    Returns 0 when the email is not currently rate limited.
    """
    key = email.lower()
    r = _get_redis()

    if r:
        try:
            redis_key = f"{OTP_RATE_LIMIT_PREFIX}{key}"
            ttl = r.ttl(redis_key)
            # Redis returns:
            #  -2 key does not exist, -1 no expire, >=0 remaining seconds
            if ttl is None or ttl <= 0:
                return 0
            return int(ttl)
        except Exception:
            pass

    last_ts = _memory_rate_limit.get(key)
    if last_ts is None:
        return 0
    remaining = int(OTP_RATE_LIMIT_SECONDS - (time.time() - last_ts))
    return remaining if remaining > 0 else 0


def set_rate_limit(email: str) -> None:
    """Set rate limit for email."""
    key = email.lower()
    r = _get_redis()

    if r:
        try:
            redis_key = f"{OTP_RATE_LIMIT_PREFIX}{key}"
            r.setex(redis_key, timedelta(seconds=OTP_RATE_LIMIT_SECONDS), "1")
            return
        except Exception:
            # Fall back to in-memory
            pass

    _memory_rate_limit[key] = time.time()


def send_otp_email(email: str, otp: str) -> tuple[bool, str]:
    """
    Send OTP via Brevo.
    Returns (success, error_detail) — error_detail is safe to show in API responses.
    """
    from app.services.email_service import send_email_sync

    html = f"""
    <div style="font-family: -apple-system, 'Segoe UI', sans-serif; max-width: 440px; margin: 0 auto; background: #060B12; padding: 40px 20px;">
        <div style="background: #0D1828; border: 1px solid rgba(0,212,255,0.2); border-radius: 16px; overflow: hidden;">
            <div style="background: linear-gradient(135deg,#060B12,#0a1628); padding: 28px 32px; border-bottom: 1px solid rgba(0,212,255,0.15);">
                <span style="color:#00D4FF; font-size:18px; font-weight:700; letter-spacing:-0.5px;">⚡ QuantTrade AI</span>
            </div>
            <div style="padding: 32px;">
                <p style="color:#94A3B8; font-size:15px; margin:0 0 20px;">Your verification code is:</p>
                <p style="font-size:36px; font-weight:bold; letter-spacing:8px; color:#00D9FF; background:#0a1628; border:1px solid rgba(0,212,255,0.25); padding:20px; border-radius:12px; text-align:center; margin:0 0 20px; font-family:'Courier New',monospace;">
                    {otp}
                </p>
                <p style="color:#64748B; font-size:13px; margin:0 0 8px;">
                    Expires in <strong style="color:#94A3B8">{OTP_EXPIRY_MINUTES} minutes</strong>. Do not share it with anyone.
                </p>
                <p style="color:#475569; font-size:12px; margin:0;">
                    If you didn't request this, you can safely ignore this email.
                </p>
            </div>
        </div>
    </div>
    """
    text_plain = (
        f"Your QuantTrade AI verification code is {otp}. "
        f"It expires in {OTP_EXPIRY_MINUTES} minutes. Do not share it with anyone."
    )
    ok, err = send_email_sync(
        email,
        "QuantTrade AI - Your verification code",
        html,
        text_plain=text_plain,
    )
    if ok:
        return True, ""
    # Local dev: Brevo not configured or failing — log OTP to terminal and allow flow to continue
    if getattr(settings, "DEBUG", False) and getattr(settings, "EMAIL_DEV_LOG_OTP", False):
        logger.warning(
            "[EMAIL_DEV_LOG_OTP] OTP for %s: %s (mail error was: %s)",
            email,
            otp,
            err[:200] if err else "unknown",
        )
        return True, ""
    return False, err


def store_delete_account_otp(user_id: int, otp: str) -> bool:
    """Store account-deletion OTP keyed by user id (separate from email verification OTP)."""
    key = str(user_id)
    r = _get_redis()
    if r:
        try:
            redis_key = f"{DELETE_OTP_REDIS_PREFIX}{key}"
            r.setex(redis_key, timedelta(minutes=DELETE_OTP_EXPIRY_MINUTES), otp)
            return True
        except Exception:
            pass
    expiry = time.time() + DELETE_OTP_EXPIRY_MINUTES * 60
    _memory_delete_otp_store[key] = (otp, expiry)
    return True


def verify_delete_account_otp(user_id: int, otp: str) -> bool:
    key = str(user_id)
    r = _get_redis()
    if r:
        try:
            redis_key = f"{DELETE_OTP_REDIS_PREFIX}{key}"
            stored = r.get(redis_key)
            if stored and secrets.compare_digest(str(stored), str(otp)):
                r.delete(redis_key)
                return True
            return False
        except Exception:
            pass
    data = _memory_delete_otp_store.get(key)
    if not data:
        return False
    stored_otp, expiry = data
    if time.time() > expiry:
        _memory_delete_otp_store.pop(key, None)
        return False
    if secrets.compare_digest(str(stored_otp), str(otp)):
        _memory_delete_otp_store.pop(key, None)
        return True
    return False


def send_delete_account_otp_email(email: str, otp: str) -> tuple[bool, str]:
    """Email for account deletion confirmation (Brevo + optional Resend redundancy)."""
    from app.services.email_service import send_redundant_transactional_email_sync

    html = f"""
    <div style="font-family: -apple-system, 'Segoe UI', sans-serif; max-width: 440px; margin: 0 auto; background: #060B12; padding: 40px 20px;">
        <div style="background: #0D1828; border: 1px solid rgba(239,68,68,0.3); border-radius: 16px; overflow: hidden;">
            <div style="padding: 28px 32px; border-bottom: 1px solid rgba(239,68,68,0.2);">
                <span style="color:#f87171; font-size:18px; font-weight:700;">Account deletion — verification</span>
            </div>
            <div style="padding: 32px;">
                <p style="color:#94A3B8; font-size:15px; margin:0 0 16px;">
                  Someone requested to <strong style="color:#fca5a5;">permanently delete</strong> your QuantTrade AI account.
                  Enter this code in the app to confirm:
                </p>
                <p style="font-size:32px; font-weight:bold; letter-spacing:6px; color:#f87171; background:#1c1917; border:1px solid rgba(248,113,113,0.35); padding:18px; border-radius:12px; text-align:center; margin:0 0 20px; font-family:monospace;">
                    {otp}
                </p>
                <p style="color:#64748B; font-size:13px; margin:0;">
                  Expires in {DELETE_OTP_EXPIRY_MINUTES} minutes. If this wasn't you, secure your account and change your password.
                </p>
            </div>
        </div>
    </div>
    """
    text_plain = (
        f"Account deletion was requested for your QuantTrade AI account. "
        f"Your confirmation code is {otp}. It expires in {DELETE_OTP_EXPIRY_MINUTES} minutes. "
        f"If you did not request this, secure your account."
    )
    ok, err = send_redundant_transactional_email_sync(
        email,
        "QuantTrade AI - Confirm account deletion",
        html,
        text_plain=text_plain,
    )
    if ok:
        return True, ""
    if getattr(settings, "DEBUG", False) and getattr(settings, "EMAIL_DEV_LOG_OTP", False):
        logger.warning("[EMAIL_DEV_LOG_OTP] Delete-account OTP for %s: %s", email, otp)
        return True, ""
    return False, err


# ── Password reset for an email with no account ─────────────────────────────
# The API answers exactly as for a real account (no enumeration), but the
# owner of the inbox gets a short notice, so a mistyped / unregistered address
# is never a silent dead end. One notice per address per hour (abuse limit).
NO_ACCOUNT_PREFIX = "otp_noacct:"
NO_ACCOUNT_TTL_S = 3600
_memory_no_account: Dict[str, float] = {}


def _claim_no_account_slot(key: str) -> bool:
    r = _get_redis()
    if r:
        try:
            return bool(r.set(f"{NO_ACCOUNT_PREFIX}{key}", "1", nx=True, ex=NO_ACCOUNT_TTL_S))
        except Exception:
            pass
    now = time.time()
    last = _memory_no_account.get(key)
    if last is not None and now - last < NO_ACCOUNT_TTL_S:
        return False
    _memory_no_account[key] = now
    return True


def send_no_account_notice(email: str) -> bool:
    """Tell the inbox owner there is no account for this address. Never raises;
    returns True only if a notice was actually sent."""
    key = (email or "").strip().lower()
    if not key or not _claim_no_account_slot(key):
        return False
    from app.services.email_service import send_email_sync

    site = "https://www.quanttrade.us"
    text_plain = (
        "Someone asked to reset the QuantTrade AI password for this email address, "
        "but there is no account registered with it.\n\n"
        "- If you have an account, sign in with the email you registered with, or with Google: "
        f"{site}/auth\n"
        f"- New here? Create an account: {site}/auth?mode=signup\n\n"
        "If you didn't request this, you can ignore this email. No account was changed."
    )
    html = f"""
    <div style="font-family:-apple-system,'Segoe UI',sans-serif;max-width:440px;margin:0 auto;background:#060B12;padding:40px 20px;">
      <div style="background:#0D1828;border:1px solid rgba(0,212,255,0.2);border-radius:16px;padding:28px 32px;">
        <p style="color:#00D4FF;font-size:18px;font-weight:700;margin:0 0 18px;">QuantTrade AI</p>
        <p style="color:#E2E8F0;font-size:15px;margin:0 0 14px;">Someone asked to reset the password for this email address, but there is <strong>no account registered with it</strong>.</p>
        <p style="color:#94A3B8;font-size:14px;margin:0 0 8px;">If you have an account, sign in with the email you registered with, or with Google:</p>
        <p style="margin:0 0 16px;"><a href="{site}/auth" style="color:#00D4FF;">Sign in</a> &nbsp;·&nbsp; <a href="{site}/auth?mode=signup" style="color:#00D4FF;">Create an account</a></p>
        <p style="color:#64748B;font-size:12px;margin:0;">If you didn't request this, you can ignore this email. No account was changed.</p>
      </div>
    </div>"""
    try:
        ok, err = send_email_sync(key, "QuantTrade AI - No account with this email", html, text_plain=text_plain)
    except Exception as e:  # noqa: BLE001
        ok, err = False, f"{type(e).__name__}: {e}"
    if not ok:
        logger.warning("no-account notice not sent: %s", (err or "")[:200])
    return bool(ok)
