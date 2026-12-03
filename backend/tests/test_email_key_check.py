"""Brevo is the only email provider. Key check: a timeout or 5xx is
"unreachable", not "rejected"; the public detail carries the HTTP status and
provider code only. Send failures keep the (False, detail) result shape. No network."""
import asyncio

import httpx
import pytest

from app.services import email_service as es
from app.services.system_probes import probe_email
from app.services.system_status import DEGRADED, DOWN, NOT_CONFIGURED, OK, ProbeContext


class R:
    def __init__(self, status, payload=None, text=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.text = text if text is not None else ("" if payload is None else str(payload))
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


def _clear_cache():
    es._key_check_cache.update(at=0.0, result=None, detail="")


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    _clear_cache()
    monkeypatch.setattr(es.settings, "BREVO_API_KEY", "xkeysib-test", raising=False)
    yield
    _clear_cache()


def _answer(monkeypatch, brevo):
    seen = []

    def fake_get(url, headers=None, timeout=None, **kw):
        seen.append((url, dict(headers or {})))
        if isinstance(brevo, Exception):
            raise brevo
        return brevo

    monkeypatch.setattr(es.httpx, "get", fake_get)
    return seen


def _probe(ctx=None):
    return asyncio.run(probe_email(ctx or ProbeContext(meter={}, daily={})))


def test_check_uses_documented_endpoint_and_headers(monkeypatch):
    seen = _answer(monkeypatch, R(200, {}))
    assert es.email_provider_status() == "ok"
    assert [u for u, _ in seen] == ["https://api.brevo.com/v3/account"]
    headers = seen[0][1]
    assert headers["api-key"] == "xkeysib-test" and headers["User-Agent"] == es.USER_AGENT


def test_accepted_key_is_ok(monkeypatch):
    _answer(monkeypatch, R(200, {}))
    assert es.email_provider_snapshot() == ("ok", "HTTP 200")


def test_rejected_401_is_degraded_with_code_only(monkeypatch, caplog):
    _answer(monkeypatch, R(401, {"code": "unauthorized",
                                 "message": "We have detected you are using an unrecognised IP address 203.0.113.9"}))
    state, detail = es.email_provider_snapshot()
    assert (state, detail) == ("degraded", "HTTP 401 unauthorized")
    assert "203.0.113.9" not in detail                # origin IP stays out of the public status
    assert "unrecognised IP address" in caplog.text   # but the operator sees why in the log
    assert "xkeysib-test" not in caplog.text


def test_rate_limited_key_is_still_accepted(monkeypatch):
    _answer(monkeypatch, R(429, {"code": "too_many_requests"}))
    assert es.email_provider_status() == "ok"


@pytest.mark.parametrize("answer,detail", [
    (httpx.ConnectTimeout("t"), "ConnectTimeout"),
    (httpx.ReadTimeout("t"), "ReadTimeout"),
    (R(502), "HTTP 502"),
    (R(503, {"code": "service_unavailable"}), "HTTP 503 service_unavailable"),
])
def test_timeouts_and_5xx_are_unreachable_not_rejected(monkeypatch, answer, detail):
    _answer(monkeypatch, answer)
    assert es.email_provider_snapshot() == ("unreachable", detail)


def test_cloudflare_1010_is_a_client_block_not_a_rejected_key(monkeypatch):
    _answer(monkeypatch, R(403, text="error code: 1010", headers={"server": "cloudflare"}))
    assert es.email_provider_snapshot() == ("unreachable", "HTTP 403 blocked by CDN (1010)")


def test_unreachable_is_retried_after_a_minute(monkeypatch):
    seen = _answer(monkeypatch, httpx.ConnectTimeout("t"))
    assert es.email_provider_status() == "unreachable"
    es.email_provider_status()
    assert len(seen) == 1  # held inside the minute
    _answer(monkeypatch, R(200, {}))
    es._key_check_cache["at"] -= es._KEY_RETRY_TTL + 1
    assert es.email_provider_status() == "ok"


def test_definite_answer_is_held_for_the_long_ttl(monkeypatch):
    seen = _answer(monkeypatch, R(401, {"code": "unauthorized"}))
    es.email_provider_status()
    es._key_check_cache["at"] -= es._KEY_RETRY_TTL + 1
    es.email_provider_status()
    assert len(seen) == 1
    es._key_check_cache["at"] -= es._KEY_CHECK_TTL
    es.email_provider_status()
    assert len(seen) == 2


def test_not_configured_makes_no_call(monkeypatch):
    monkeypatch.setattr(es.settings, "BREVO_API_KEY", None, raising=False)
    seen = _answer(monkeypatch, R(200, {}))
    assert es.email_provider_status() == "not_configured"
    assert seen == []


@pytest.mark.parametrize("brevo,status,needle", [
    (R(200, {}), OK, "Brevo key accepted (checked every 15 min)"),
    (httpx.ConnectTimeout("t"), DEGRADED, "retrying every minute"),
    (R(401, {"code": "unauthorized", "message": "Key not found"}), DOWN, "HTTP 401 unauthorized"),
])
def test_probe_email_maps_states(monkeypatch, brevo, status, needle):
    _answer(monkeypatch, brevo)
    res = _probe()
    assert res.status == status and needle in res.detail


def test_probe_ok_shows_last_ok_send_and_no_second_provider_noise(monkeypatch):
    _answer(monkeypatch, R(200, {}))
    ctx = ProbeContext(meter={"brevo": {"last_ok_at": 0.0}}, daily={})
    ctx.meter["brevo"]["last_ok_at"] = ctx.now() - 60
    res = _probe(ctx)
    assert res.status == OK
    assert "Brevo key accepted (checked every 15 min)" in res.detail and "last OK" in res.detail
    assert "second provider" not in res.detail.lower()


def test_probe_rejected_names_status_and_code_only(monkeypatch):
    _answer(monkeypatch, R(401, {"code": "unauthorized", "message": "API key is invalid"}))
    res = _probe()
    assert res.status == DOWN
    assert "Brevo key rejected (HTTP 401 unauthorized)" in res.detail
    assert "API key is invalid" not in res.detail  # provider message stays in the server log
    assert "second provider" not in res.detail.lower()


def test_probe_not_configured(monkeypatch):
    monkeypatch.setattr(es.settings, "BREVO_API_KEY", " ", raising=False)
    res = _probe()
    assert res.status == NOT_CONFIGURED and "BREVO_API_KEY" in res.detail


def test_leftover_resend_key_in_environment_is_ignored(monkeypatch, caplog):
    from app.config import Settings
    monkeypatch.setenv("RESEND_API_KEY", "re_leftover_secret")
    monkeypatch.setenv("RESEND_FROM_EMAIL", "n@example.com")
    cfg = Settings(_env_file=None)  # unknown env vars must not fail settings
    assert not hasattr(cfg, "RESEND_API_KEY")
    calls = []
    monkeypatch.setattr(es.httpx, "get", lambda url, **kw: calls.append(url) or R(200, {}))
    monkeypatch.setattr(es.httpx, "post", lambda url, **kw: calls.append(url) or R(201, {"messageId": "m"}))
    assert es.email_provider_status() == "ok"
    assert es.send_email_sync("a@example.com", "s", "<p>h</p>") == (True, "")
    assert calls and all("resend" not in u for u in calls)
    assert "re_leftover_secret" not in caplog.text


def test_send_carries_the_user_agent_and_goes_to_brevo(monkeypatch):
    sent = []

    def fake_post(url, json=None, headers=None, timeout=None, **kw):
        sent.append((url, dict(headers or {})))
        return R(201, {"messageId": "m"})

    monkeypatch.setattr(es.httpx, "post", fake_post)
    assert es.send_email_sync("a@example.com", "s", "<p>h</p>") == (True, "")
    assert [u for u, _ in sent] == [es.BREVO_SEND_URL]
    assert sent[0][1]["User-Agent"] == es.USER_AGENT


def test_send_failure_returns_false_and_brevo_only_text(monkeypatch):
    monkeypatch.setattr(es.httpx, "post", lambda *a, **k: R(401, {"code": "unauthorized"}, text="unauthorized"))
    ok, err = es.send_email_sync("a@example.com", "s", "<p>h</p>")
    assert ok is False
    assert err.startswith("Brevo HTTP 401") and "BREVO_API_KEY" in err
    assert "resend" not in err.lower()


def test_send_exception_returns_false(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectTimeout("t")

    monkeypatch.setattr(es.httpx, "post", boom)
    ok, err = es.send_email_sync("a@example.com", "s", "<p>h</p>")
    assert ok is False and err.startswith("Brevo error") and "resend" not in err.lower()


def test_send_without_key_fails_without_a_call(monkeypatch):
    monkeypatch.setattr(es.settings, "BREVO_API_KEY", None, raising=False)
    monkeypatch.setattr(es.httpx, "post", lambda *a, **k: pytest.fail("no call expected"))
    ok, err = es.send_email_sync("a@example.com", "s", "<p>h</p>")
    assert ok is False and err == "No email provider configured (set BREVO_API_KEY)."


@pytest.mark.parametrize("provider,status,ok", [
    ("brevo", 400, False), ("brevo", 422, False), ("brevo", 201, True),
    ("finnhub", 400, True), ("yahoo", 404, True),  # an unknown symbol is not an outage
])
def test_meter_counts_a_refused_email_call_as_failed(provider, status, ok):
    from app.services.provider_meter import classify
    assert classify(provider, status)[0] is ok


def test_meter_has_no_resend_host():
    from app.services.provider_meter import provider_for_host
    assert provider_for_host("api.resend.com") is None
    assert provider_for_host("api.brevo.com") == "brevo"
