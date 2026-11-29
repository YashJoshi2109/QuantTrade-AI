"""Password reset for an email with no account: same response as a real one
(no enumeration), but the inbox owner gets a 'no account' notice, at most once
an hour, so the flow is never silently dead."""
import pytest

from app.services import otp_service as otp


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(otp, "_get_redis", lambda: None)
    otp._memory_no_account.clear()
    monkeypatch.setattr("app.services.email_service.send_email_sync",
                        lambda to, subject, html, text_plain=None, reply_to=None: out.append((to, subject, text_plain)) or (True, ""))
    return out


def test_notice_sent_once_per_hour(sent, monkeypatch):
    assert otp.send_no_account_notice("nobody@example.com") is True
    assert otp.send_no_account_notice("NOBODY@example.com") is False      # same inbox, throttled
    assert len(sent) == 1
    to, subject, text = sent[0]
    assert to == "nobody@example.com" and "no account" in text.lower() and "/auth" in text
    t = [10_000.0]
    monkeypatch.setattr(otp.time, "time", lambda: t[0])
    otp._memory_no_account.clear()
    otp.send_no_account_notice("x@example.com"); t[0] += 3599
    assert otp.send_no_account_notice("x@example.com") is False
    t[0] += 2
    assert otp.send_no_account_notice("x@example.com") is True


def test_mail_failure_is_swallowed(monkeypatch):
    monkeypatch.setattr(otp, "_get_redis", lambda: None)
    otp._memory_no_account.clear()
    monkeypatch.setattr("app.services.email_service.send_email_sync", lambda *a, **k: (False, "provider down"))
    assert otp.send_no_account_notice("y@example.com") is False


def test_endpoints_respond_identically(monkeypatch):
    from app.api import auth as a
    calls = []
    monkeypatch.setattr(a, "find_user_by_email", lambda db, e: None)
    monkeypatch.setattr(a, "send_no_account_notice", lambda e: calls.append(e) or True)
    r1 = a.send_otp_endpoint(a.SendOtpRequest(email="ghost@example.com"), purpose="reset", db=None)
    r2 = a.forgot_password(a.ForgotPasswordRequest(email="ghost@example.com"), db=None)
    assert r1 == {"message": "Verification code sent to your email"}
    assert "If that email is registered" in r2["message"]
    assert calls == ["ghost@example.com", "ghost@example.com"]
