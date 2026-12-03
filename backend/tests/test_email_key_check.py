"""Email key check: a timeout or 5xx is "unreachable", not "rejected"; the
public detail carries the HTTP status and provider code only. No network."""
import asyncio

import httpx
import pytest

from app.services import email_service as es
from app.services.system_probes import probe_email
from app.services.system_status import DEGRADED, DOWN, OK, ProbeContext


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


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    es._key_check_cache.update(at=0.0, result=None, details={}, verdicts={})
    monkeypatch.setattr(es.settings, "BREVO_API_KEY", "xkeysib-test", raising=False)
    monkeypatch.setattr(es.settings, "RESEND_API_KEY", "re_test", raising=False)
    yield
    es._key_check_cache.update(at=0.0, result=None, details={}, verdicts={})


def _answers(monkeypatch, brevo, resend):
    seen = []

    def fake_get(url, headers=None, timeout=None, **kw):
        seen.append((url, dict(headers or {})))
        r = brevo if "brevo" in url else resend
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(es.httpx, "get", fake_get)
    return seen


def test_probe_uses_documented_endpoints_and_headers(monkeypatch):
    seen = _answers(monkeypatch, R(200, {}), R(200, {}))
    assert es.email_provider_status() == "ok"
    urls = {u: h for u, h in seen}
    assert urls["https://api.brevo.com/v3/account"]["api-key"] == "xkeysib-test"
    assert urls["https://api.resend.com/domains"]["Authorization"] == "Bearer re_test"
    assert all(h["User-Agent"] == es.USER_AGENT for h in urls.values())


def test_cloudflare_1010_is_a_client_block_not_a_rejected_key(monkeypatch):
    # 2026-11-28: api.resend.com answered 403 "error code: 1010" to the
    # Python-urllib user agent: Cloudflare's bot check, the key was never read.
    _answers(monkeypatch, R(200, {}), R(403, text="error code: 1010", headers={"server": "cloudflare"}))
    assert es.email_provider_status() == "ok"
    assert es.email_provider_details()["resend"] == "HTTP 403 blocked by CDN (1010)"
    es._key_check_cache.update(at=0.0, result=None, details={}, verdicts={})
    _answers(monkeypatch, httpx.ConnectTimeout("t"), R(403, text="error code: 1010"))
    assert es.email_provider_status() == "unreachable"


def test_sends_carry_the_user_agent(monkeypatch):
    sent = []

    def fake_post(url, json=None, headers=None, timeout=None, **kw):
        sent.append((url, dict(headers or {})))
        return R(201, {"messageId": "m", "id": "i"})

    monkeypatch.setattr(es.httpx, "post", fake_post)
    monkeypatch.setattr(es.settings, "RESEND_FROM_EMAIL", "QuantTrade AI <n@quanttrade.us>", raising=False)
    assert es._send_brevo_sync("a@example.com", "s", "<p>h</p>")[0]
    assert es._send_resend_sync("a@example.com", "s", "<p>h</p>")[0]
    assert [u for u, _ in sent] == [es.BREVO_SEND_URL, es.RESEND_SEND_URL]
    assert all(h["User-Agent"] == es.USER_AGENT for _, h in sent)


def test_resend_400_invalid_key_is_rejected(monkeypatch):
    # What prod's RESEND_API_KEY gets today: HTTP 400 validation_error "API key is invalid".
    _answers(monkeypatch, R(200, {}), R(400, {"statusCode": 400, "message": "API key is invalid",
                                             "name": "validation_error"}))
    assert es.email_provider_status() == "ok"
    assert es.email_provider_details()["resend"] == "HTTP 400 validation_error"


def test_timeouts_are_unreachable_not_rejected(monkeypatch):
    _answers(monkeypatch, httpx.ConnectTimeout("t"), httpx.ReadTimeout("t"))
    assert es.email_provider_status() == "unreachable"
    assert es.email_provider_details() == {"brevo": "ConnectTimeout", "resend": "ReadTimeout"}


def test_unreachable_is_retried_after_a_minute(monkeypatch):
    _answers(monkeypatch, httpx.ConnectTimeout("t"), R(502))
    assert es.email_provider_status() == "unreachable"
    _answers(monkeypatch, R(200, {}), R(200, {}))
    es._key_check_cache["at"] -= es._KEY_RETRY_TTL + 1
    assert es.email_provider_status() == "ok"


def test_definite_401s_are_rejected_with_code_only(monkeypatch, caplog):
    _answers(monkeypatch,
             R(401, {"code": "unauthorized", "message": "We have detected you are using an unrecognised IP address 203.0.113.9"}),
             R(401, {"name": "validation_error", "message": "API key is invalid", "statusCode": 401}))
    assert es.email_provider_status() == "degraded"
    details = es.email_provider_details()
    assert details == {"brevo": "HTTP 401 unauthorized", "resend": "HTTP 401 validation_error"}
    assert "203.0.113.9" not in str(details)          # origin IP stays out of the public status
    assert "unrecognised IP address" in caplog.text   # but the operator sees why in the log
    assert "xkeysib-test" not in caplog.text and "re_test" not in caplog.text


def test_resend_send_only_key_counts_as_valid(monkeypatch):
    _answers(monkeypatch,
             R(401, {"code": "unauthorized", "message": "Key not found"}),
             R(401, {"name": "restricted_api_key", "message": "This API key is restricted to only send emails"}))
    assert es.email_provider_status() == "ok"


def test_one_rejected_one_unreachable_is_unreachable(monkeypatch):
    _answers(monkeypatch, R(401, {"code": "unauthorized", "message": "Key not found"}), httpx.ConnectError("dns"))
    assert es.email_provider_status() == "unreachable"


@pytest.mark.parametrize("brevo,resend,status,needle", [
    (R(200, {}), R(200, {}), OK, "key accepted"),
    (httpx.ConnectTimeout("t"), httpx.ConnectTimeout("t"), DEGRADED, "could be reached"),
    (R(401, {"code": "unauthorized", "message": "Key not found"}), R(403, {"name": "invalid_api_key"}),
     DOWN, "Brevo HTTP 401 unauthorized"),
])
def test_probe_email_maps_states(monkeypatch, brevo, resend, status, needle):
    _answers(monkeypatch, brevo, resend)
    res = asyncio.run(probe_email(ProbeContext(meter={}, daily={})))
    assert res.status == status and needle in res.detail


# A rejected fallback key used to hide behind an accepted primary: the row read
# "Brevo + Resend key accepted" while Resend answered HTTP 400 "API key is invalid".
_RESEND_INVALID = R(400, {"name": "validation_error", "message": "API key is invalid"})


def test_probe_reports_a_rejected_fallback_key(monkeypatch):
    _answers(monkeypatch, R(200, {}), _RESEND_INVALID)
    res = asyncio.run(probe_email(ProbeContext(meter={}, daily={})))
    assert res.status == DEGRADED
    assert "Brevo key accepted" in res.detail
    assert "Resend key rejected (HTTP 400 validation_error)" in res.detail
    assert "Brevo + Resend key accepted" not in res.detail
    assert "API key is invalid" not in res.detail  # provider message stays in the server log
    assert res.meta == {"providers": {"brevo": "HTTP 200", "resend": "HTTP 400 validation_error"}}


def test_probe_does_not_show_last_ok_for_a_rejected_provider(monkeypatch):
    _answers(monkeypatch, R(200, {}), _RESEND_INVALID)
    ctx = ProbeContext(meter={"brevo": {"last_ok_at": 0.0}, "resend": {"last_ok_at": 0.0}}, daily={})
    ctx.meter["brevo"]["last_ok_at"] = ctx.now() - 60
    ctx.meter["resend"]["last_ok_at"] = ctx.now() - 60
    res = asyncio.run(probe_email(ctx))
    assert "brevo last OK" in res.detail and "resend last OK" not in res.detail


def test_probe_stays_ok_when_the_other_provider_was_only_unreachable(monkeypatch):
    _answers(monkeypatch, R(200, {}), httpx.ConnectTimeout("t"))
    res = asyncio.run(probe_email(ProbeContext(meter={}, daily={})))
    assert res.status == OK
    assert "Brevo key accepted" in res.detail and "Resend could not be reached" in res.detail


def test_health_state_is_still_ok_with_one_accepted_key(monkeypatch):
    # /health gates the deploy check: mail can still go out through Brevo.
    _answers(monkeypatch, R(200, {}), _RESEND_INVALID)
    assert es.email_provider_status() == "ok"
    assert es.email_provider_verdicts() == {"brevo": es.KEY_OK, "resend": es.KEY_REJECTED}


@pytest.mark.parametrize("provider,status,ok", [
    ("resend", 400, False), ("resend", 422, False), ("brevo", 400, False),
    ("resend", 200, True), ("brevo", 201, True),
    ("finnhub", 400, True), ("yahoo", 404, True),  # an unknown symbol is not an outage
])
def test_meter_counts_a_refused_email_call_as_failed(provider, status, ok):
    from app.services.provider_meter import classify
    assert classify(provider, status)[0] is ok


def test_snapshot_values_come_from_one_check(monkeypatch):
    _answers(monkeypatch, R(200, {}), _RESEND_INVALID)
    state, verdicts, details = es.email_provider_snapshot()
    assert state == "ok" and verdicts == {"brevo": es.KEY_OK, "resend": es.KEY_REJECTED}
    assert details == {"brevo": "HTTP 200", "resend": "HTTP 400 validation_error"}


def test_an_unreachable_fallback_is_rechecked_after_a_minute(monkeypatch):
    seen = _answers(monkeypatch, R(200, {}), httpx.ConnectTimeout("t"))
    assert es.email_provider_status() == "ok"
    first = len(seen)
    es._key_check_cache["at"] -= es._KEY_RETRY_TTL + 1
    es.email_provider_status()
    assert len(seen) > first  # not held for the 15 minute TTL


def test_two_definite_answers_are_held_for_the_long_ttl(monkeypatch):
    seen = _answers(monkeypatch, R(200, {}), _RESEND_INVALID)
    es.email_provider_status()
    first = len(seen)
    es._key_check_cache["at"] -= es._KEY_RETRY_TTL + 1
    es.email_provider_status()
    assert len(seen) == first
