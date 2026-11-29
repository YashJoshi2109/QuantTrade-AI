"""Server-side validation for sign-up, sign-in, OTP and password reset.

The rules mirror frontend/src/lib/authValidation.ts; each failure must come
back as a specific, human message (never a 500, never a silent accept).
"""
from __future__ import annotations

import bcrypt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.api.auth as auth_mod
from app.config import settings
from app.db.database import Base, get_db
from app.models.user import User
from app.services import auth_validation as v

GOOD_OTP = "123456"
GOOD_PW = "S3cure-pass!"


@pytest.fixture
def session_factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine, tables=[User.__table__])
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture
def otp_calls():
    return []


@pytest.fixture
def client(session_factory, monkeypatch, otp_calls):
    monkeypatch.setattr(settings, "BREVO_API_KEY", None)
    monkeypatch.setattr(settings, "RESEND_API_KEY", None)
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", None)

    def fake_verify(email, otp):
        otp_calls.append((email, otp))
        return otp == GOOD_OTP

    monkeypatch.setattr(auth_mod, "verify_otp", fake_verify)
    monkeypatch.setattr(auth_mod, "WELCOME_PROMO_AVAILABLE", False)
    monkeypatch.setattr(auth_mod, "LOGIN_NOTIFY_AVAILABLE", False)

    app = FastAPI()
    app.include_router(auth_mod.router, prefix="/api/v1/auth")

    def override_get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c


def _register(client, **over):
    body = {"email": "user@example.com", "username": "trader", "password": GOOD_PW,
            "full_name": "Jane Doe", "otp": GOOD_OTP}
    body.update(over)
    return client.post("/api/v1/auth/register", json=body)


def _first_msg(resp):
    detail = resp.json()["detail"]
    if isinstance(detail, list):
        return detail[0]["msg"]
    return detail


# ── pure rule functions ──────────────────────────────────────────────────────

@pytest.mark.parametrize("pw,fragment", [
    ("", "Enter a password"),
    ("Sh0rt!", "at least 8"),
    ("alllowercase", "at least 3 of"),
    ("ALLUPPER1234", "at least 3 of"),
    ("12345678!!!!", "at least 3 of"),
    ("Aa1!" + "x" * 69, "too long"),
])
def test_password_error_names_the_failing_rule(pw, fragment):
    assert fragment in (v.password_error(pw) or "")


def test_password_error_accepts_a_strong_password():
    assert v.password_error(GOOD_PW) is None


def test_password_error_counts_bytes_not_chars():
    # 20 three-byte characters = 60 bytes is fine; 25 = 75 bytes is not.
    assert v.password_error("Aa1!" + "€" * 20) is None
    assert "too long" in v.password_error("Aa1!" + "€" * 25)


@pytest.mark.parametrize("name,fragment", [
    ("", "Choose a username"),
    ("ab", "at least 3"),
    ("a" * 31, "at most 30"),
    ("bad name", "only use letters"),
    ("<script>", "only use letters"),
    ("helper_bot", "_bot"),
])
def test_username_error(name, fragment):
    assert fragment in (v.username_error(name) or "")


def test_username_normalized_trim_lower():
    assert v.normalize_username("  Trader_1 ") == "trader_1"
    assert v.username_error("  Trader.One-2 ") is None


def test_full_name_rules():
    assert v.full_name_error(None) is None
    assert v.full_name_error("O'Brien-Smith") is None
    assert "Enter your full name" in v.full_name_error("   ")
    assert "at most 80" in v.full_name_error("a" * 81)
    assert "<" in v.full_name_error("<b>Jane</b>")
    assert v.normalize_full_name("  Jane   Doe ") == "Jane Doe"


def test_otp_error():
    assert v.otp_error(None) is None
    assert v.otp_error("123456") is None
    assert "6 digits" in v.otp_error("12345")
    assert "6 digits" in v.otp_error("12a456")


# ── /register ────────────────────────────────────────────────────────────────

def test_register_rejects_weak_password_with_specific_message(client, session_factory, otp_calls):
    r = _register(client, password="password")
    assert r.status_code == 422
    assert "at least 3 of" in _first_msg(r)   # 8 chars, one type
    assert otp_calls == []  # code not burned
    db = session_factory()
    assert db.query(User).count() == 0
    db.close()


def test_register_rejects_overlong_password_instead_of_500(client):
    r = _register(client, password="Aa1!" + "x" * 100)
    assert r.status_code == 422
    assert "too long" in _first_msg(r)


def test_register_rejects_bad_username_and_name(client):
    r = _register(client, username="no spaces")
    assert r.status_code == 422 and "only use letters" in _first_msg(r)
    r = _register(client, username="x")
    assert r.status_code == 422 and "at least 3" in _first_msg(r)
    r = _register(client, full_name="a" * 200)
    assert r.status_code == 422 and "at most 80" in _first_msg(r)


def test_register_rejects_malformed_otp(client, otp_calls):
    r = _register(client, otp="12ab")
    assert r.status_code == 422
    assert "6 digits" in _first_msg(r)
    assert otp_calls == []


def test_register_rejects_bad_email(client):
    r = _register(client, email="not-an-email")
    assert r.status_code == 422


def test_register_trims_and_lowercases_username_and_name(client):
    r = _register(client, username="  Trader_One ", full_name="  Jane   Doe ")
    assert r.status_code == 200, r.text
    user = r.json()["user"]
    assert user["username"] == "trader_one"
    assert user["full_name"] == "Jane Doe"


def test_duplicate_username_is_409_case_insensitive(client):
    assert _register(client).status_code == 200
    r = _register(client, email="other@example.com", username="TRADER")
    assert r.status_code == 409
    assert r.json()["detail"] == "Username already taken"


def test_duplicate_email_is_409(client):
    assert _register(client).status_code == 200
    r = _register(client, email="USER@example.com", username="someoneelse")
    assert r.status_code == 409
    assert "already registered" in r.json()["detail"]


# ── /login ───────────────────────────────────────────────────────────────────

def test_login_with_overlong_password_is_401_not_500(client):
    assert _register(client).status_code == 200
    r = client.post("/api/v1/auth/login", json={"email": "user@example.com", "password": "A" * 200})
    assert r.status_code == 401
    assert r.json()["detail"] == "Invalid email or password"


def test_login_accepts_legacy_hash_of_truncated_long_password():
    # bcrypt<5 silently truncated at 72 bytes; those users must still sign in.
    long_pw = "Aa1!" + "z" * 90
    legacy_hash = bcrypt.hashpw(long_pw.encode()[:72], bcrypt.gensalt()).decode()
    assert auth_mod.verify_password(long_pw, legacy_hash)
    assert not auth_mod.verify_password("wrong", legacy_hash)


def test_login_requires_email_and_password(client):
    r = client.post("/api/v1/auth/login", json={"email": "  ", "password": "x"})
    assert r.status_code == 422 and "Enter your email" in _first_msg(r)
    r = client.post("/api/v1/auth/login", json={"email": "a@example.com", "password": ""})
    assert r.status_code == 422 and "Enter your password" in _first_msg(r)


# ── /verify-otp ──────────────────────────────────────────────────────────────

def test_verify_otp_rejects_non_digit_code(client, otp_calls):
    r = client.post("/api/v1/auth/verify-otp", json={"email": "a@example.com", "otp": "abcdef"})
    assert r.status_code == 422
    assert "6 digits" in _first_msg(r)
    assert otp_calls == []


# ── /reset-password ──────────────────────────────────────────────────────────

def test_reset_enforces_same_password_rules_before_using_the_code(client, otp_calls):
    assert _register(client).status_code == 200
    otp_calls.clear()
    r = client.post("/api/v1/auth/reset-password",
                    json={"email": "user@example.com", "otp": GOOD_OTP, "new_password": "longbutweakpassword"})
    assert r.status_code == 422
    assert "uppercase" in _first_msg(r)
    assert otp_calls == []  # the emailed code was NOT consumed by a rejected password


def test_reset_with_strong_password_succeeds(client):
    assert _register(client).status_code == 200
    r = client.post("/api/v1/auth/reset-password",
                    json={"email": "user@example.com", "otp": GOOD_OTP, "new_password": "N3w-Strong-pass"})
    assert r.status_code == 200, r.text
    r = client.post("/api/v1/auth/login", json={"email": "user@example.com", "password": "N3w-Strong-pass"})
    assert r.status_code == 200


def test_reset_wrong_code_gives_specific_message(client):
    assert _register(client).status_code == 200
    r = client.post("/api/v1/auth/reset-password",
                    json={"email": "user@example.com", "otp": "000000", "new_password": "N3w-Strong-pass"})
    assert r.status_code == 400
    assert "Invalid or expired verification code" in r.json()["detail"]


@pytest.mark.parametrize("pw", ["Password1", "password1!", "PASSWORD1!", "Password!"])
def test_password_three_of_four_classes_is_enough(pw):
    assert v.password_error(pw) is None
