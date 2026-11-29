"""
Shared validation rules for sign-up, sign-in and password reset.

These mirror frontend/src/lib/authValidation.ts. Keep the two in step: the
client shows the rules as a live checklist, the server enforces them so a
request that skips the client still gets a specific, human message.

Each validator returns an error message (str) or None when the value is fine.
"""
import re
from typing import Optional

PASSWORD_MIN_LENGTH = 8
# Character types: at least this many of upper / lower / number / special.
PASSWORD_MIN_CLASSES = 3
# bcrypt only reads the first 72 bytes; bcrypt>=5 raises on anything longer.
PASSWORD_MAX_BYTES = 72

USERNAME_MIN_LENGTH = 3
USERNAME_MAX_LENGTH = 30
USERNAME_PATTERN = re.compile(r"^[a-z0-9_.-]+$")

FULL_NAME_MAX_LENGTH = 80
# Angle brackets and control characters have no place in a display name.
FULL_NAME_FORBIDDEN = re.compile(r"[<>\x00-\x1f\x7f]")

OTP_PATTERN = re.compile(r"^\d{6}$")


def password_error(password: Optional[str]) -> Optional[str]:
    pw = password or ""
    if not pw:
        return "Enter a password."
    if len(pw) < PASSWORD_MIN_LENGTH:
        return f"Password must be at least {PASSWORD_MIN_LENGTH} characters."
    if len(pw.encode("utf-8")) > PASSWORD_MAX_BYTES:
        return f"Password is too long. Use at most {PASSWORD_MAX_BYTES} characters."
    classes = sum(bool(re.search(p, pw)) for p in (r"[A-Z]", r"[a-z]", r"[0-9]", r"[^A-Za-z0-9]"))
    if classes < PASSWORD_MIN_CLASSES:
        return ("Password must mix at least 3 of: uppercase letters, lowercase letters, "
                "numbers and special characters (like ! @ # or $).")
    return None


def normalize_username(username: Optional[str]) -> str:
    return (username or "").strip().lower()


def username_error(username: Optional[str]) -> Optional[str]:
    name = normalize_username(username)
    if not name:
        return "Choose a username."
    if len(name) < USERNAME_MIN_LENGTH:
        return f"Username must be at least {USERNAME_MIN_LENGTH} characters."
    if len(name) > USERNAME_MAX_LENGTH:
        return f"Username must be at most {USERNAME_MAX_LENGTH} characters."
    if not USERNAME_PATTERN.match(name):
        return "Username can only use letters, numbers, underscores (_), periods (.) and hyphens (-)."
    if name.endswith("_bot"):
        return "Usernames ending in _bot are reserved for automated accounts."
    return None


def normalize_full_name(full_name: Optional[str]) -> Optional[str]:
    if full_name is None:
        return None
    cleaned = " ".join(full_name.split())
    return cleaned or None


def full_name_error(full_name: Optional[str]) -> Optional[str]:
    """Full name is optional for API callers; when given it must be sane."""
    if full_name is None:
        return None
    name = normalize_full_name(full_name)
    if name is None:
        return "Enter your full name."
    if len(name) > FULL_NAME_MAX_LENGTH:
        return f"Full name must be at most {FULL_NAME_MAX_LENGTH} characters."
    if FULL_NAME_FORBIDDEN.search(name):
        return "Full name can't contain < or > characters."
    return None


def otp_error(otp: Optional[str]) -> Optional[str]:
    if otp is None:
        return None
    if not OTP_PATTERN.match(otp.strip()):
        return "Verification code must be exactly 6 digits."
    return None
