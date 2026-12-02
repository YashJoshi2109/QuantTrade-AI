"""
Authentication API endpoints
"""
import asyncio
import logging
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError
from pydantic import BaseModel, EmailStr, field_validator
from typing import List, Optional
from datetime import datetime, timedelta, date
import jwt
import bcrypt
from app.db.database import get_db
from app.models.user import User
from app.config import settings
from app.auth.jwt import set_auth_cookie, clear_auth_cookie, COOKIE_NAME
from app.services.email_verifier_service import validate_email
from app.services.otp_service import (
    generate_otp,
    store_otp,
    verify_otp,
    check_rate_limit,
    get_rate_limit_remaining_seconds,
    set_rate_limit,
    send_otp_email,
)
from app.services.turnstile_service import verify_turnstile
from app.services.auth_validation import (
    PASSWORD_MAX_BYTES,
    full_name_error,
    normalize_full_name,
    normalize_username,
    otp_error,
    password_error,
    username_error,
)

from app.logging_setup import exc_summary, mask_email  # noqa: E402
logger = logging.getLogger(__name__)

try:
    from app.services.login_notification_service import send_login_notification
    LOGIN_NOTIFY_AVAILABLE = True
except ImportError:
    LOGIN_NOTIFY_AVAILABLE = False

try:
    from app.services.welcome_promo_email_service import schedule_welcome_promo_email
    WELCOME_PROMO_AVAILABLE = True
except ImportError:
    WELCOME_PROMO_AVAILABLE = False

# Google OAuth
try:
    from google.oauth2 import id_token
    from google.auth.transport import requests
    GOOGLE_AUTH_AVAILABLE = True
except ImportError:
    GOOGLE_AUTH_AVAILABLE = False

router = APIRouter()
security = HTTPBearer(auto_error=False)

# JWT Settings
SECRET_KEY = settings.SECRET_KEY
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_DAYS = 7


# Request/Response Models
class UserRegister(BaseModel):
    email: EmailStr
    username: str
    password: str
    full_name: Optional[str] = None
    country_code: Optional[str] = None
    phone_number: Optional[str] = None
    otp: Optional[str] = None  # Optional code for email verification
    date_of_birth: Optional[date] = None
    gender: Optional[str] = None  # male | female | non-binary | prefer_not_to_say
    turnstile_token: Optional[str] = None  # Cloudflare Turnstile CAPTCHA token

    # Validated here (422) so bad input is rejected before Turnstile or the
    # one-time code is spent. Rules live in app/services/auth_validation.py and
    # mirror frontend/src/lib/authValidation.ts.
    @field_validator("username")
    @classmethod
    def _check_username(cls, value: str) -> str:
        err = username_error(value)
        if err:
            raise ValueError(err)
        return normalize_username(value)

    @field_validator("password")
    @classmethod
    def _check_password(cls, value: str) -> str:
        err = password_error(value)
        if err:
            raise ValueError(err)
        return value

    @field_validator("full_name")
    @classmethod
    def _check_full_name(cls, value: Optional[str]) -> Optional[str]:
        err = full_name_error(value)
        if err:
            raise ValueError(err)
        return normalize_full_name(value)

    @field_validator("otp")
    @classmethod
    def _check_otp(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and not value.strip():
            return None
        err = otp_error(value)
        if err:
            raise ValueError(err)
        return value.strip() if value else value


class UserLogin(BaseModel):
    email: str
    password: str
    turnstile_token: Optional[str] = None  # Cloudflare Turnstile CAPTCHA token

    # Sign-in only checks presence: password rules apply to new passwords, and
    # existing accounts may predate them.
    @field_validator("email")
    @classmethod
    def _check_email(cls, value: str) -> str:
        if not (value or "").strip():
            raise ValueError("Enter your email address.")
        return value.strip()

    @field_validator("password")
    @classmethod
    def _check_password(cls, value: str) -> str:
        if not value:
            raise ValueError("Enter your password.")
        return value



class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: dict


class UserResponse(BaseModel):
    id: int
    email: str
    username: str
    full_name: Optional[str]
    avatar_url: Optional[str]
    is_verified: bool
    created_at: datetime
    
    class Config:
        from_attributes = True


# Helper functions
def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')


def verify_password(password: str, hashed: str) -> bool:
    # bcrypt only ever used the first 72 bytes (bcrypt<5 truncated silently,
    # bcrypt>=5 raises). Truncating keeps old long-password hashes working and
    # turns an over-long guess into a normal mismatch instead of a 500.
    try:
        return bcrypt.checkpw(password.encode('utf-8')[:PASSWORD_MAX_BYTES], hashed.encode('utf-8'))
    except ValueError:
        return False


def create_access_token(user_id: int, session_version: int = 0) -> str:
    """JWT for a user. ``sv`` is the account's session version at issue time:
    an admin "revoke sessions" (or a suspension) bumps the stored version,
    which invalidates every token issued before."""
    expire = datetime.utcnow() + timedelta(days=ACCESS_TOKEN_EXPIRE_DAYS)
    payload = {
        "sub": str(user_id),
        "sv": int(session_version or 0),
        "exp": expire,
        "iat": datetime.utcnow()
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def issue_token_for(db: Session, user: User) -> str:
    from app.services.account_controls import session_version
    return create_access_token(user.id, session_version(db, user.id))


def decode_claims(token: str) -> Optional[tuple]:
    """(user_id, session_version) from a valid token, else None."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return int(payload.get("sub")), int(payload.get("sv") or 0)
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError, TypeError, ValueError):
        return None


def decode_token(token: str) -> Optional[int]:
    claims = decode_claims(token)
    return claims[0] if claims else None


def _request_ip(request: Optional[Request]) -> Optional[str]:
    if request is None:
        return None
    return (
        request.headers.get("cf-connecting-ip")
        or (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        or request.headers.get("x-real-ip")
        or (request.client.host if request.client else None)
    )


def _request_ua(request: Optional[Request]) -> Optional[str]:
    return request.headers.get("user-agent") if request is not None else None


def _ensure_not_suspended(db: Session, user: User, method: str, request: Optional[Request]) -> None:
    """Sign-in gate: a suspended account gets 403 and no token is issued."""
    from app.services.account_controls import get_controls, is_suspended, record_login
    if is_suspended(get_controls(db, user.id)):
        db.rollback()  # drop pending sign-in side effects (account link, sign count)
        record_login(db, user.id, method, _request_ip(request), _request_ua(request), success=False, note="suspended")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="This account is suspended. Contact support.")


def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db)
) -> Optional[User]:
    """Get current user from JWT token (returns None if not authenticated).
    Checks Bearer header first, then falls back to httpOnly cookie."""
    token = None
    # Try Bearer header first
    if credentials:
        token = credentials.credentials
    # Fallback to httpOnly cookie
    if not token:
        token = request.cookies.get(COOKIE_NAME)

    if not token:
        return None

    claims = decode_claims(token)
    if not claims:
        return None
    user_id, sv = claims

    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        return None
    if _is_bot_account(user):
        return None  # bot accounts never authenticate (community bots post server-side)
    from app.services.account_controls import get_controls, token_allowed
    if not token_allowed(get_controls(db, user.id), sv):
        return None
    from app.services.admin_metrics import touch_activity
    touch_activity(user.id)
    return user


def _guard_token(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> int:
    """Fast-path auth guard: validates JWT without touching the DB.
    Raises 401 immediately so the DB dependency is never resolved for
    unauthenticated requests, preventing DB connection pool exhaustion."""
    token = credentials.credentials if credentials else request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated"
        )
    claims = decode_claims(token)
    if not claims:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token"
        )
    user_id, sv = claims
    # DB-less routes (backtests, reports) still honour suspension / revocation
    # through a short-TTL cached lookup (account_controls.fast_token_check).
    from app.services.account_controls import fast_token_verdict
    verdict = fast_token_verdict(user_id, sv)
    if verdict == "suspended":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This account is suspended.")
    if verdict != "ok":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session revoked")
    request.state.token_sv = sv
    return user_id


def require_auth(
    request: Request,
    user_id: int = Depends(_guard_token),
    db: Session = Depends(get_db),
) -> User:
    """Require authentication - raises 401 if not authenticated.
    _guard_token validates JWT first; DB is only acquired for valid tokens.
    Suspended accounts get 403; tokens issued before a revocation get 401."""
    user = db.query(User).filter(User.id == user_id).first()
    if not user or _is_bot_account(user):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found"
        )
    from app.services.account_controls import get_controls, is_suspended, token_allowed
    controls = get_controls(db, user.id)
    if is_suspended(controls):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This account is suspended.")
    if not token_allowed(controls, getattr(request.state, "token_sv", 0)):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session revoked")
    from app.services.admin_metrics import touch_activity
    touch_activity(user.id)
    return user


def _is_bot_account(user: User) -> bool:
    """Community bot accounts (reserved .invalid email domain) are not loginable."""
    from app.services.community_bots.accounts import is_bot_email
    return is_bot_email(getattr(user, "email", None))



def normalize_email(email: Optional[str]) -> str:
    """Canonical form used for storing and comparing emails (strip + lowercase)."""
    return (email or "").strip().lower()


def find_user_by_email(db: Session, email: Optional[str]) -> Optional[User]:
    """Case-insensitive email lookup."""
    norm = normalize_email(email)
    if not norm:
        return None
    return db.query(User).filter(func.lower(User.email) == norm).first()


def email_verification_configured() -> bool:
    """True when a transactional email provider is configured, so OTP can be required."""
    return bool(getattr(settings, "BREVO_API_KEY", None) or getattr(settings, "RESEND_API_KEY", None))


def _admin_emails() -> set:
    return {normalize_email(e) for e in (getattr(settings, "ADMIN_EMAILS", "") or "").split(",") if e.strip()}


def is_admin_user(user: Optional[User]) -> bool:
    """Admin = verified account whose STORED email is exactly a lowercase ADMIN_EMAILS entry.

    Requiring the stored value to already be canonical (no case/whitespace variants)
    prevents registering e.g. "Admin@x.com" alongside the real "admin@x.com" and
    inheriting admin rights; requiring is_verified prevents claiming an admin
    address that was never proven to belong to the registrant.
    """
    if not user or not user.email:
        return False
    if not getattr(user, "is_verified", False):
        return False
    stored = user.email
    if stored != stored.strip().lower():
        return False
    return stored in _admin_emails()


def require_admin(user: User = Depends(require_auth)) -> User:
    """Require an authenticated, verified user whose email is in ADMIN_EMAILS (comma-separated)."""
    if not is_admin_user(user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin only")
    return user


def user_to_dict(user: User) -> dict:
    dob = getattr(user, "date_of_birth", None)
    return {
        "id": user.id,
        "email": user.email,
        "username": user.username,
        "full_name": user.full_name,
        "avatar_url": user.avatar_url,
        "is_verified": user.is_verified,
        "country_code": getattr(user, "country_code", None),
        "phone_number": getattr(user, "phone_number", None),
        "date_of_birth": dob.isoformat() if dob else None,
        "gender": getattr(user, "gender", None),
        "created_at": user.created_at.isoformat() if user.created_at else None,
        # Server-decided; the frontend uses it only to show the Admin nav entry.
        "is_admin": is_admin_user(user),
    }


# --- Email Validation & OTP Endpoints ---
class ValidateEmailRequest(BaseModel):
    email: str


@router.get("/validate-email")
async def validate_email_endpoint(email: str):
    """Validate email format and deliverability via Rapid Email Verifier API."""
    result = await validate_email(email)
    return {
        "valid": result.valid,
        "status": result.status,
        "syntax_valid": result.syntax_valid,
        "domain_exists": result.domain_exists,
        "is_disposable": result.is_disposable,
        "message": result.message,
        "typo_suggestion": result.typo_suggestion,
        "alias_of": result.alias_of,
    }


class SendOtpRequest(BaseModel):
    email: EmailStr


NO_ACCOUNT_DETAIL = "No account found with this email. Check the address or create an account."


def _reset_lookup_guard(email: str) -> None:
    """Throttle reset lookups for unregistered emails like real sends (429)."""
    if not check_rate_limit(email):
        wait = get_rate_limit_remaining_seconds(email)
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                            detail=f"Please wait {wait} seconds before trying again" if wait > 0
                            else "Please wait a moment before trying again")
    set_rate_limit(email)


@router.post("/send-otp")
def send_otp_endpoint(
    req: SendOtpRequest,
    purpose: str = Query("register", pattern="^(register|reset)$"),
    db: Session = Depends(get_db),
):
    """Send OTP to email for verification. Rate limited to 1 per minute.
    For registration: rejects if email is already registered.
    For password reset: rejects if email is NOT registered.
    """
    email = normalize_email(req.email)
    # Check email existence based on purpose
    existing_user = find_user_by_email(db, email)
    if purpose == "register" and existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This email is already registered. Please sign in instead.",
        )
    if purpose == "reset" and not existing_user:
        # Owner decision (2026-11-29): say plainly that no account exists
        # (signup already reveals registration via 409). Rate-limited like a
        # real send, so it can't be used to sweep addresses quickly.
        _reset_lookup_guard(email)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NO_ACCOUNT_DETAIL)

    if not check_rate_limit(email):
        wait_seconds = get_rate_limit_remaining_seconds(email)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Please wait {wait_seconds} seconds before requesting another code"
                if wait_seconds > 0
                else "Please wait a moment before requesting another code"
            ),
        )
    otp = generate_otp()
    if not store_otp(email, otp):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OTP service temporarily unavailable"
        )
    sent, mail_error = send_otp_email(email, otp)
    if not sent:
        logger.error("send-otp email delivery failed: %s", mail_error)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            # Provider details (HTTP codes, which key failed) stay in the logs;
            # they are operator information, not something to show visitors.
            detail="We couldn't send the verification email right now. Please try again in a few minutes.",
        )
    set_rate_limit(email)
    return {"message": "Verification code sent to your email"}


class VerifyOtpRequest(BaseModel):
    email: EmailStr
    otp: str

    @field_validator("otp")
    @classmethod
    def _check_otp(cls, value: str) -> str:
        err = otp_error(value)
        if err:
            raise ValueError(err)
        return value.strip()


@router.post("/verify-otp")
async def verify_otp_endpoint(req: VerifyOtpRequest):
    """Verify OTP code."""
    if verify_otp(req.email, req.otp):
        return {"verified": True, "message": "Email verified successfully"}
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Invalid or expired verification code"
    )


async def _require_turnstile(token: Optional[str], request: Request) -> None:
    """Enforce Cloudflare Turnstile when TURNSTILE_SECRET_KEY is configured.

    With a secret configured a token is mandatory (omitting it no longer
    bypasses the CAPTCHA). Without a secret, a supplied token is still checked
    (verify_turnstile no-ops) so local dev keeps working.
    """
    secret_configured = bool(getattr(settings, "TURNSTILE_SECRET_KEY", None))
    if not token:
        if secret_configured:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="CAPTCHA verification failed. Please try again.",
            )
        return
    ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or (request.client.host if request.client else None)
    if not await verify_turnstile(token, ip):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="CAPTCHA verification failed. Please try again.")


# Endpoints
@router.post("/register", response_model=TokenResponse)
async def register(user_data: UserRegister, request: Request, response: Response, db: Session = Depends(get_db)):
    """Register a new user.

    When an email provider is configured, a valid OTP (from /send-otp) is
    required and the account is created verified. Without a provider (local
    dev) registration still works, but the account stays unverified unless a
    valid OTP was supplied.
    """
    await _require_turnstile(user_data.turnstile_token, request)

    # Blocking DB work runs in a worker thread, not on the event loop.
    user_id, token_response = await asyncio.to_thread(_register_sync, user_data, response, db, request)

    # schedule_welcome_promo_email needs the running event loop, so it stays here.
    if WELCOME_PROMO_AVAILABLE:
        try:
            schedule_welcome_promo_email(user_id)
        except Exception as exc:
            logger.debug("welcome promo schedule skipped: %s", exc)

    return token_response


def _register_sync(user_data: UserRegister, response: Response, db: Session, request: Optional[Request] = None):
    email = normalize_email(user_data.email)

    # Check if email exists (case-insensitive)
    if find_user_by_email(db, email):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered. Sign in instead, or reset your password."
        )

    # Username shape (incl. the reserved "*_bot" suffix) is enforced by
    # UserRegister; the model hands us a trimmed, lowercased value.
    # Case-insensitive so "Trader" can't sit beside an existing "trader".
    if db.query(User).filter(func.lower(User.username) == user_data.username.lower()).first():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username already taken"
        )

    # OTP is checked after the cheap duplicate checks so a taken username
    # doesn't burn the user's one-time code.
    otp_ok = False
    if user_data.otp:
        if not verify_otp(email, user_data.otp):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired verification code. Please request a new one."
            )
        otp_ok = True
    elif email_verification_configured():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email verification code is required. Please request a code and try again."
        )

    # Create user
    user = User(
        email=email,
        username=user_data.username,
        hashed_password=hash_password(user_data.password),
        full_name=user_data.full_name,
        country_code=user_data.country_code,
        phone_number=user_data.phone_number,
        is_verified=otp_ok,
        otp_verified=otp_ok,
        email_verified_at=datetime.utcnow() if otp_ok else None,
        date_of_birth=user_data.date_of_birth,
        gender=user_data.gender,
    )
    
    db.add(user)
    db.commit()
    db.refresh(user)

    # Generate token
    token = issue_token_for(db, user)
    set_auth_cookie(response, token)
    from app.services.account_controls import record_login
    record_login(db, user.id, "register", _request_ip(request), _request_ua(request))

    return user.id, TokenResponse(
        access_token=token,
        user=user_to_dict(user)
    )


@router.post("/login", response_model=TokenResponse)
async def login(credentials: UserLogin, request: Request, response: Response, db: Session = Depends(get_db)):
    """Login with email and password"""
    await _require_turnstile(credentials.turnstile_token, request)

    # Blocking DB work (and bcrypt) runs in a worker thread, not on the event loop.
    user_id, user_email, token_response = await asyncio.to_thread(_login_sync, credentials, response, db, request)

    # OWASP A09: Security event — notify user of new sign-in with IP (fire-and-forget)
    if LOGIN_NOTIFY_AVAILABLE:
        ip_address = (
            request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or request.headers.get("X-Real-IP", "")
            or (request.client.host if request.client else "unknown")
        )
        user_agent = request.headers.get("User-Agent", "Unknown")
        asyncio.create_task(
            send_login_notification(
                email=user_email,
                ip_address=ip_address,
                user_agent=user_agent,
            )
        )

    if WELCOME_PROMO_AVAILABLE:
        try:
            schedule_welcome_promo_email(user_id)
        except Exception as exc:
            logger.debug("welcome promo schedule skipped: %s", exc)

    return token_response


def _login_sync(credentials: UserLogin, response: Response, db: Session, request: Optional[Request] = None):
    user = find_user_by_email(db, credentials.email)
    
    if not user or not user.hashed_password:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password"
        )
    
    if not verify_password(credentials.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password"
        )
    
    _ensure_not_suspended(db, user, "password", request)

    # Update last login
    user.last_login = datetime.utcnow()
    db.commit()

    # Generate token
    token = issue_token_for(db, user)
    set_auth_cookie(response, token)
    from app.services.account_controls import record_login
    record_login(db, user.id, "password", _request_ip(request), _request_ua(request))

    return user.id, user.email, TokenResponse(
        access_token=token,
        user=user_to_dict(user)
    )


class GoogleTokenVerify(BaseModel):
    credential: str  # Google ID token


@router.post("/google/verify", response_model=TokenResponse)
async def google_verify_token(
    token_data: GoogleTokenVerify,
    request: Request,
    response: Response,
    db: Session = Depends(get_db)
):
    """Verify Google ID token and login/register user"""
    # Token verification (HTTP cert fetch) and DB work are blocking: run them in
    # a worker thread, not on the event loop.
    user_id, token_response = await asyncio.to_thread(_google_verify_token_sync, token_data, response, db, request)

    # schedule_welcome_promo_email needs the running event loop, so it stays here.
    if WELCOME_PROMO_AVAILABLE:
        try:
            schedule_welcome_promo_email(user_id)
        except Exception as exc:
            logger.debug("welcome promo schedule skipped: %s", exc)

    return token_response


def _google_verify_token_sync(token_data: GoogleTokenVerify, response: Response, db: Session,
                              request: Optional[Request] = None):
    if not GOOGLE_AUTH_AVAILABLE:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google OAuth not configured. Install google-auth library."
        )
    
    if not settings.GOOGLE_CLIENT_ID:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GOOGLE_CLIENT_ID not configured"
        )
    
    try:
        # Verify the Google ID token
        idinfo = id_token.verify_oauth2_token(
            token_data.credential,
            requests.Request(),
            settings.GOOGLE_CLIENT_ID
        )
        
        # Extract user info
        google_id = idinfo.get('sub')
        email = normalize_email(idinfo.get('email'))
        name = idinfo.get('name', '')
        picture = idinfo.get('picture')
        ev = idinfo.get('email_verified')
        google_email_verified = ev is True or (isinstance(ev, str) and ev.lower() == "true")

        if not google_id or not email:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Google token"
            )

        # Check if user exists by Google ID
        user = db.query(User).filter(User.google_id == google_id).first()

        if not user:
            # Check if email exists (link accounts) — case-insensitive
            user = find_user_by_email(db, email)

            if user:
                # Only link when Google asserts the address is verified;
                # otherwise anyone controlling an unverified Google identity
                # with the victim's address could take over the account.
                if not google_email_verified:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="An account with this email already exists. Please sign in with your password.",
                    )
                if not user.is_verified:
                    # The existing account never proved ownership of this
                    # address; drop its password so a squatter who pre-registered
                    # the address cannot keep access (owner can reset it).
                    user.hashed_password = None
                user.google_id = google_id
                user.is_verified = True
                if not user.email_verified_at:
                    user.email_verified_at = datetime.utcnow()
                if picture:
                    user.avatar_url = picture
            else:
                # Create new user
                # Generate unique username from email
                base_username = email.split('@')[0]
                username = base_username
                counter = 1
                while db.query(User).filter(User.username == username).first():
                    username = f"{base_username}{counter}"
                    counter += 1
                
                user = User(
                    email=email,
                    username=username,
                    google_id=google_id,
                    full_name=name,
                    avatar_url=picture,
                    is_verified=google_email_verified,
                    email_verified_at=datetime.utcnow() if google_email_verified else None,
                )
                db.add(user)
        
        if user.id is not None:
            _ensure_not_suspended(db, user, "google", request)

        # Update last login
        user.last_login = datetime.utcnow()
        db.commit()
        db.refresh(user)

        # Generate token
        token = issue_token_for(db, user)
        set_auth_cookie(response, token)
        from app.services.account_controls import record_login
        record_login(db, user.id, "google", _request_ip(request), _request_ua(request))

        return user.id, TokenResponse(
            access_token=token,
            user=user_to_dict(user)
        )

    except ValueError as e:
        logger.info("Google token verification failed: %s", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired Google sign-in. Please try again.",
        )


# NOTE: legacy POST /google (trusted client-supplied email/google_id with no
# token verification -> account takeover) was removed. Use POST /google/verify.


@router.get("/me", response_model=UserResponse)
async def get_me(user: User = Depends(require_auth)):
    """Get current user info"""
    return user


@router.get("/session")
async def check_session(user: User = Depends(get_current_user)):
    """Check if user is authenticated (doesn't require auth)"""
    if user:
        return {
            "authenticated": True,
            "user": user_to_dict(user),
            # Server-decided. It only drives whether the UI shows the Admin
            # entry; every /api/v1/admin/* route enforces admin on its own.
            "is_admin": is_admin_user(user),
        }
    return {
        "authenticated": False,
        "user": None,
        "is_admin": False,
    }


@router.post("/logout")
async def logout(response: Response):
    """Logout — clear httpOnly auth cookie (client should also clear localStorage)"""
    clear_auth_cookie(response)
    return {"message": "Logged out successfully"}


# ─── Passkey / WebAuthn Endpoints ────────────────────────────────────────────
import secrets as _secrets
import base64 as _base64
import time as _time
from typing import Dict, Tuple, Optional as _Opt

try:
    import webauthn as _webauthn
    WEBAUTHN_AVAILABLE = True
except ImportError:
    WEBAUTHN_AVAILABLE = False

from app.models.passkey_credential import PasskeyCredential

# In-process challenge store: session_token → (challenge_b64url, user_id|None, expires_at)
_passkey_challenges: Dict[str, Tuple[str, _Opt[int], float]] = {}
_CHALLENGE_TTL = 300  # 5 minutes


def _webauthn_expected_origins() -> List[str]:
    """Origins allowed in clientDataJSON.origin (must match browser page origin)."""
    raw = (getattr(settings, "WEBAUTHN_ORIGINS", None) or "").strip()
    if raw:
        return [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    single = (settings.WEBAUTHN_ORIGIN or "").strip().rstrip("/")
    return [single] if single else ["http://localhost:3000"]


def _b64url(data: bytes) -> str:
    return _base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(s: str) -> bytes:
    # Re-pad and decode
    padding = (4 - len(s) % 4) % 4
    return _base64.urlsafe_b64decode(s + "=" * padding)


def _clean_challenges() -> None:
    now = _time.time()
    # Handlers run in the threadpool, so snapshot + pop() to tolerate concurrent use.
    expired = [k for k, (_, _, exp) in list(_passkey_challenges.items()) if exp < now]
    for k in expired:
        _passkey_challenges.pop(k, None)


class PasskeyRegisterChallengeRequest(BaseModel):
    user_id: int


class PasskeyRegisterVerifyRequest(BaseModel):
    session_token: str
    credential_id: str       # base64url-encoded credential id
    attestation_object: str  # base64url-encoded CBOR attestation object
    client_data_json: str    # base64url-encoded client data JSON
    device_name: Optional[str] = None


class PasskeyAuthChallengeResponse(BaseModel):
    challenge: str
    session_token: str
    rp_id: str


class PasskeySummaryResponse(BaseModel):
    id: int
    credential_id_suffix: str
    created_at: Optional[str] = None
    sign_count: int
    device_name: Optional[str] = None


class PasskeyAuthVerifyRequest(BaseModel):
    session_token: str
    credential_id: str
    authenticator_data: str  # base64url
    client_data_json: str    # base64url
    signature: str           # base64url
    user_handle: Optional[str] = None  # base64url, optional


@router.post("/passkey/register/challenge")
def passkey_register_challenge(
    req: PasskeyRegisterChallengeRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_auth),
):
    """Generate a WebAuthn registration challenge for the signed-in user."""
    if req.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Cannot register a passkey for another account")
    user = db.query(User).filter(User.id == req.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    _clean_challenges()
    challenge_bytes = _secrets.token_bytes(32)
    session_token = _secrets.token_hex(32)
    challenge_b64 = _b64url(challenge_bytes)

    _passkey_challenges[session_token] = (challenge_b64, req.user_id, _time.time() + _CHALLENGE_TTL)

    return {
        "challenge": challenge_b64,
        "session_token": session_token,
        "rp_id": settings.WEBAUTHN_RP_ID,
        "rp_name": "QuantTrade AI",
        "user_id": _b64url(str(req.user_id).encode()),
        "user_name": user.email,
        "user_display_name": user.full_name or user.username,
    }


@router.post("/passkey/register/verify")
def passkey_register_verify(
    req: PasskeyRegisterVerifyRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_auth),
):
    """Verify WebAuthn attestation and persist the passkey credential."""
    if not WEBAUTHN_AVAILABLE:
        raise HTTPException(status_code=503, detail="WebAuthn library not installed. Run: pip install webauthn")

    entry = _passkey_challenges.pop(req.session_token, None)  # one-time; atomic consume
    if not entry or _time.time() > entry[2]:
        raise HTTPException(status_code=400, detail="Challenge expired or invalid — please try again")

    challenge_b64, user_id, _ = entry

    if not user_id:
        raise HTTPException(status_code=400, detail="No user_id associated with this challenge")

    if user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Challenge does not match the signed-in user")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    try:
        from webauthn import verify_registration_response
        from webauthn.helpers.structs import (
            RegistrationCredential,
            AuthenticatorAttestationResponse,
        )

        credential = RegistrationCredential(
            id=req.credential_id,
            raw_id=_b64url_decode(req.credential_id),
            response=AuthenticatorAttestationResponse(
                client_data_json=_b64url_decode(req.client_data_json),
                attestation_object=_b64url_decode(req.attestation_object),
            ),
            type="public-key",
        )

        verification = verify_registration_response(
            credential=credential,
            expected_challenge=_b64url_decode(challenge_b64),
            expected_rp_id=settings.WEBAUTHN_RP_ID,
            expected_origin=_webauthn_expected_origins(),
            require_user_verification=True,
        )

        # Remove any existing passkeys for this credential_id (re-registration)
        db.query(PasskeyCredential).filter(
            PasskeyCredential.credential_id == req.credential_id
        ).delete()
        db.flush()

        passkey = PasskeyCredential(
            user_id=user_id,
            credential_id=req.credential_id,
            public_key=verification.credential_public_key,
            sign_count=verification.sign_count,
            device_name=req.device_name,
        )
        db.add(passkey)
        db.commit()

        return {"success": True, "message": "Passkey registered successfully"}

    except HTTPException:
        raise
    except SQLAlchemyError:
        logger.exception("Passkey registration database error")
        raise HTTPException(
            status_code=503,
            detail="Could not save your passkey right now. Please try again in a moment.",
        )
    except Exception:
        logger.exception("Passkey registration failed")
        raise HTTPException(
            status_code=400,
            detail="Passkey registration could not be completed. Please try again.",
        )


@router.get("/passkey/status")
async def passkey_status():
    """Return the current WebAuthn configuration for debugging."""
    return {
        "webauthn_available": WEBAUTHN_AVAILABLE,
        "rp_id": settings.WEBAUTHN_RP_ID,
        "expected_origins": _webauthn_expected_origins(),
        "hint": (
            "rp_id must match your browser's hostname exactly (e.g. localhost or quanttrade.us). "
            "expected_origins must match the full origin including protocol and port "
            "(e.g. http://localhost:3000 or https://quanttrade.us)."
        ),
    }


@router.get("/passkey/list")
def passkey_list(
    current_user: User = Depends(require_auth),
    db: Session = Depends(get_db),
):
    """List passkeys registered for the signed-in user."""
    rows = (
        db.query(PasskeyCredential)
        .filter(PasskeyCredential.user_id == current_user.id)
        .order_by(PasskeyCredential.created_at.desc())
        .all()
    )
    items = [
        PasskeySummaryResponse(
            id=row.id,
            credential_id_suffix=(row.credential_id[-10:] if row.credential_id else ""),
            created_at=row.created_at.isoformat() if row.created_at else None,
            sign_count=row.sign_count or 0,
            device_name=row.device_name,
        ).model_dump()
        for row in rows
    ]
    return {"count": len(items), "items": items}


@router.post("/passkey/auth/challenge")
async def passkey_auth_challenge():
    """Generate a WebAuthn authentication challenge (no user required — discoverable credentials)."""
    _clean_challenges()
    challenge_bytes = _secrets.token_bytes(32)
    session_token = _secrets.token_hex(32)
    challenge_b64 = _b64url(challenge_bytes)

    _passkey_challenges[session_token] = (challenge_b64, None, _time.time() + _CHALLENGE_TTL)

    return {
        "challenge": challenge_b64,
        "session_token": session_token,
        "rp_id": settings.WEBAUTHN_RP_ID,
    }


@router.post("/passkey/auth/verify", response_model=TokenResponse)
def passkey_auth_verify(req: PasskeyAuthVerifyRequest, request: Request, response: Response,
                        db: Session = Depends(get_db)):
    """Verify WebAuthn assertion and return a JWT if valid."""
    if not WEBAUTHN_AVAILABLE:
        raise HTTPException(status_code=503, detail="WebAuthn library not installed. Run: pip install webauthn")

    entry = _passkey_challenges.pop(req.session_token, None)  # one-time; atomic consume
    if not entry or _time.time() > entry[2]:
        raise HTTPException(status_code=400, detail="Challenge expired or invalid — please try again")

    challenge_b64, _, _ = entry

    passkey = db.query(PasskeyCredential).filter(
        PasskeyCredential.credential_id == req.credential_id
    ).first()
    if not passkey:
        raise HTTPException(status_code=401, detail="Passkey not registered on this account")

    try:
        from webauthn import verify_authentication_response
        from webauthn.helpers.structs import (
            AuthenticationCredential,
            AuthenticatorAssertionResponse,
        )

        credential = AuthenticationCredential(
            id=req.credential_id,
            raw_id=_b64url_decode(req.credential_id),
            response=AuthenticatorAssertionResponse(
                client_data_json=_b64url_decode(req.client_data_json),
                authenticator_data=_b64url_decode(req.authenticator_data),
                signature=_b64url_decode(req.signature),
                user_handle=_b64url_decode(req.user_handle) if req.user_handle else None,
            ),
            type="public-key",
        )

        verification = verify_authentication_response(
            credential=credential,
            expected_challenge=_b64url_decode(challenge_b64),
            expected_rp_id=settings.WEBAUTHN_RP_ID,
            expected_origin=_webauthn_expected_origins(),
            credential_public_key=passkey.public_key,
            credential_current_sign_count=passkey.sign_count,
            require_user_verification=True,
        )

        passkey.sign_count = verification.new_sign_count

        user = db.query(User).filter(User.id == passkey.user_id).first()
        if not user:
            raise HTTPException(status_code=401, detail="User not found")

        _ensure_not_suspended(db, user, "passkey", request)

        user.last_login = datetime.utcnow()
        db.commit()

        token = issue_token_for(db, user)
        set_auth_cookie(response, token)
        from app.services.account_controls import record_login
        record_login(db, user.id, "passkey", _request_ip(request), _request_ua(request))
        return TokenResponse(access_token=token, user=user_to_dict(user))

    except HTTPException:
        raise
    except SQLAlchemyError:
        logger.exception("Passkey auth database error")
        raise HTTPException(
            status_code=503,
            detail="Sign-in is temporarily unavailable. Use email and password, or try again shortly.",
        )
    except Exception:
        logger.exception("Passkey authentication failed")
        raise HTTPException(
            status_code=401,
            detail="Passkey sign-in failed. Please try again or use your password.",
        )


# ─── Forgot / Reset Password ──────────────────────────────────────────────────
import secrets as _pw_secrets
import time as _pw_time

# In-memory store: token → (email, expiry). Redis-backed in production via OTP module.
_reset_tokens: dict = {}
_RESET_TOKEN_TTL = 3600  # 1 hour


def _clean_reset_tokens() -> None:
    now = _pw_time.time()
    expired = [k for k, (_, exp) in list(_reset_tokens.items()) if now > exp]
    for k in expired:
        _reset_tokens.pop(k, None)


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    new_password: str
    token: Optional[str] = None  # Legacy link-based reset
    email: Optional[EmailStr] = None  # OTP-based reset
    otp: Optional[str] = None  # OTP code for verification

    # Same rules as sign-up, checked before the endpoint runs so a rejected
    # password never consumes the emailed one-time code.
    @field_validator("new_password")
    @classmethod
    def _check_new_password(cls, value: str) -> str:
        err = password_error(value)
        if err:
            raise ValueError(err)
        return value

    @field_validator("otp")
    @classmethod
    def _check_otp(cls, value: Optional[str]) -> Optional[str]:
        err = otp_error(value)
        if err:
            raise ValueError(err)
        return value.strip() if value else value


@router.post("/forgot-password")
def forgot_password(req: ForgotPasswordRequest, db: Session = Depends(get_db)):
    """
    Send OTP to email for password reset (same OTP service as registration).
    Unregistered email: 404 with a plain "no account" message (owner decision;
    signup already reveals registration). Throttled per email either way.
    """
    email = normalize_email(req.email)
    user = find_user_by_email(db, email)
    if not user:
        _reset_lookup_guard(email)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=NO_ACCOUNT_DETAIL)
    if not check_rate_limit(email):
        wait = get_rate_limit_remaining_seconds(email)
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                            detail=f"Please wait {wait} seconds before requesting another code" if wait > 0
                            else "Please wait a moment before requesting another code")
    otp = generate_otp()
    store_otp(email, otp)
    sent, mail_error = send_otp_email(user.email, otp)
    if not sent:
        logger.error("forgot-password email delivery failed: %s", mail_error)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="We couldn't send the verification email right now. Please try again in a few minutes.")
    set_rate_limit(email)
    return {"message": "Verification code sent to your email"}


@router.post("/reset-password")
def reset_password(req: ResetPasswordRequest, db: Session = Depends(get_db)):
    """Verify OTP and update the user's password."""
    # Support both legacy token-based and new OTP-based reset
    otp_reset = False
    if req.otp and req.email:
        # OTP-based reset
        email = normalize_email(req.email)
        if not verify_otp(email, req.otp):
            raise HTTPException(status_code=400, detail="Invalid or expired verification code. Please request a new one.")
        user = find_user_by_email(db, email)
        otp_reset = True
    elif req.token:
        # Legacy token-based reset
        _clean_reset_tokens()
        entry = _reset_tokens.get(req.token)
        if not entry or _pw_time.time() > entry[1]:
            raise HTTPException(status_code=400, detail="Reset link is invalid or has expired. Please request a new one.")
        email, _ = entry
        user = find_user_by_email(db, email)
        _reset_tokens.pop(req.token, None)
    else:
        raise HTTPException(status_code=400, detail="Verification code or reset token required.")

    if not user:
        raise HTTPException(status_code=400, detail="Account not found.")

    user.hashed_password = hash_password(req.new_password)
    if otp_reset and not user.is_verified:
        # A valid emailed OTP proves ownership of the address.
        user.is_verified = True
        user.otp_verified = True
        if not user.email_verified_at:
            user.email_verified_at = datetime.utcnow()
    db.commit()

    return {"message": "Password updated successfully. You can now sign in with your new password."}


# ── Email diagnostics (dev/admin) ─────────────────────────────────────────────

class TestEmailRequest(BaseModel):
    to: str
    subject: str = "QuantTrade AI — Test Email"


@router.post("/test-email", dependencies=[Depends(require_admin)])
def test_email(req: TestEmailRequest):
    """
    Diagnostic endpoint: send a test email via Brevo and return detailed result.
    Remove or gate behind admin check in production.
    """
    from app.services.email_service import send_email_sync
    from app.config import settings as _cfg
    import os

    brevo_key_set = bool(getattr(_cfg, "BREVO_API_KEY", None))
    resend_key_set = bool(getattr(_cfg, "RESEND_API_KEY", None))
    from_email = getattr(_cfg, "BREVO_FROM_EMAIL", "NOT SET")

    html = """
    <div style="font-family:sans-serif;padding:24px;background:#060B12;color:#e2e8f0;">
      <h2 style="color:#00D4FF;">✅ QuantTrade AI — Brevo Test</h2>
      <p>If you're reading this, Brevo is configured correctly.</p>
    </div>
    """
    ok, detail = send_email_sync(req.to, req.subject, html)
    return {
        "success": ok,
        "error": detail if not ok else None,
        "brevo_key_set": brevo_key_set,
        "resend_key_set": resend_key_set,
        "from_email": from_email,
        "hint": (
            "Email sent successfully." if ok
            else (
                "Check BREVO_FROM_EMAIL in Brevo (Senders & IPs) and/or RESEND_FROM_EMAIL in Resend; "
                "at least one provider must succeed."
            )
        ),
    }
