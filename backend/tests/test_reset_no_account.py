"""Password reset for an email with no account: a plain 404 "no account"
message (owner decision 2026-11-29), throttled per email like a real send."""
import pytest
from fastapi import HTTPException

from app.api import auth as a
from app.services import otp_service as otp


@pytest.fixture
def no_user(monkeypatch):
    monkeypatch.setattr(otp, "_get_redis", lambda: None)
    otp._memory_rate_limit.clear()
    monkeypatch.setattr(a, "find_user_by_email", lambda db, e: None)


@pytest.mark.parametrize("call", [
    lambda: a.send_otp_endpoint(a.SendOtpRequest(email="ghost@example.com"), purpose="reset", db=None),
    lambda: a.forgot_password(a.ForgotPasswordRequest(email="ghost@example.com"), db=None),
])
def test_unknown_email_says_no_account_then_throttles(no_user, call):
    with pytest.raises(HTTPException) as e1:
        call()
    assert e1.value.status_code == 404 and "No account found" in e1.value.detail
    with pytest.raises(HTTPException) as e2:                      # immediate retry: throttled
        call()
    assert e2.value.status_code == 429


def test_forgot_password_reports_mail_failure(monkeypatch):
    monkeypatch.setattr(otp, "_get_redis", lambda: None)
    otp._memory_rate_limit.clear()
    monkeypatch.setattr(a, "find_user_by_email", lambda db, e: type("U", (), {"email": e})())
    monkeypatch.setattr(a, "store_otp", lambda e, o: True)
    monkeypatch.setattr(a, "send_otp_email", lambda e, o: (False, "provider down"))
    with pytest.raises(HTTPException) as e:
        a.forgot_password(a.ForgotPasswordRequest(email="real@example.com"), db=None)
    assert e.value.status_code == 503
