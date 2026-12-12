"""Brevo is the only provider: one HTTP request per email, no second path on
failure, and /health reflects the Brevo key check. No network."""
import httpx
import pytest
from fastapi.testclient import TestClient

from app.services import billing_emails as be
from app.services import email_service as es
from app.services import otp_service as osv


class R:
    def __init__(self, status, payload=None, text=""):
        self.status_code, self._payload, self.text, self.headers = status, payload, text, {}

    def json(self):
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


class _Posts(list):
    answer: dict


@pytest.fixture
def posts(monkeypatch):
    monkeypatch.setattr(es.settings, "BREVO_API_KEY", "xkeysib-test", raising=False)
    monkeypatch.setattr(osv.settings, "DEBUG", False, raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    calls = _Posts()
    answer = {"r": R(201, {"messageId": "m"})}

    def fake_post(url, json=None, headers=None, timeout=None, **kw):
        calls.append(url)
        return answer["r"]

    monkeypatch.setattr(es.httpx, "post", fake_post)
    calls.answer = answer
    return calls


SENDERS = [
    pytest.param(lambda: osv.send_delete_account_otp_email("a@example.com", "123456"), id="delete-account-otp"),
    pytest.param(lambda: be.send_watchlist_price_alert_email(
        "a@example.com", symbol="AAPL", old_price=1.0, new_price=2.0, change_pct=100.0), id="price-alert"),
    pytest.param(lambda: be.send_watchlist_news_alert_email(
        "a@example.com", symbol="AAPL", title="t", url=None), id="news-alert"),
]


@pytest.mark.parametrize("send", SENDERS)
def test_success_makes_exactly_one_brevo_request(posts, send):
    assert send() == (True, "")
    assert posts == [es.BREVO_SEND_URL]


@pytest.mark.parametrize("send", SENDERS)
def test_brevo_http_error_fails_with_no_second_attempt(posts, send):
    posts.answer["r"] = R(401, {"code": "unauthorized"}, text="unauthorized")
    ok, err = send()
    assert ok is False and err.startswith("Brevo HTTP 401") and "resend" not in err.lower()
    assert posts == [es.BREVO_SEND_URL]


def _health(monkeypatch, key, answer):
    es._key_check_cache.update(at=0.0, result=None, detail="")
    monkeypatch.setattr(es.settings, "BREVO_API_KEY", key, raising=False)

    def fake_get(url, **kw):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(es.httpx, "get", fake_get)
    from app.main import app
    try:
        return TestClient(app).get("/health")
    finally:
        es._key_check_cache.update(at=0.0, result=None, detail="")


def test_health_reports_email_unreachable_on_brevo_timeout(monkeypatch):
    r = _health(monkeypatch, "xkeysib-test", httpx.ConnectTimeout("t"))
    assert r.status_code == 200 and r.json()["checks"]["email"] == "unreachable"


def test_health_reports_email_degraded_on_rejected_key(monkeypatch):
    r = _health(monkeypatch, "xkeysib-test", R(401, {"code": "unauthorized"}))
    assert r.json()["checks"]["email"] == "degraded"


def test_health_omits_email_without_a_key(monkeypatch):
    r = _health(monkeypatch, None, R(200, {}))
    assert "email" not in r.json()["checks"]
