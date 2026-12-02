"""The one-time code is never written to the log in production, whatever DEBUG and EMAIL_DEV_LOG_OTP say."""
from __future__ import annotations

import logging

import pytest

from app.services import otp_service as osv


@pytest.fixture
def mail_fails(monkeypatch):
    from app.services import email_service as es
    monkeypatch.setattr(es, "send_email_sync", lambda *a, **k: (False, "provider down"))
    monkeypatch.setattr(es, "send_redundant_transactional_email_sync", lambda *a, **k: (False, "provider down"))
    monkeypatch.setattr(osv.settings, "DEBUG", True, raising=False)
    monkeypatch.setattr(osv.settings, "EMAIL_DEV_LOG_OTP", True, raising=False)


@pytest.mark.parametrize("app_env", [None, "", "production", "prod", "staging"])
@pytest.mark.parametrize("sender", ["send_otp_email", "send_delete_account_otp_email"])
def test_code_is_never_logged_in_production(monkeypatch, caplog, mail_fails, app_env, sender):
    if app_env is None:
        monkeypatch.delenv("APP_ENV", raising=False)
    else:
        monkeypatch.setenv("APP_ENV", app_env)
    caplog.set_level(logging.DEBUG)
    ok, err = getattr(osv, sender)("jane@example.com", "483920")
    assert ok is False and err
    assert "483920" not in caplog.text and "EMAIL_DEV_LOG_OTP] OTP" not in caplog.text


@pytest.mark.parametrize("app_env", ["development", "dev", "local"])
@pytest.mark.parametrize("sender", ["send_otp_email", "send_delete_account_otp_email"])
def test_code_is_logged_in_local_development_when_both_flags_are_on(monkeypatch, caplog, mail_fails, app_env, sender):
    monkeypatch.setenv("APP_ENV", app_env)
    caplog.set_level(logging.DEBUG)
    ok, _ = getattr(osv, sender)("jane@example.com", "483920")
    assert ok is True and "483920" in caplog.text and "jane@" not in caplog.text


def test_startup_warning_when_the_flag_is_on_in_production(monkeypatch, caplog):
    monkeypatch.setattr(osv.settings, "EMAIL_DEV_LOG_OTP", True, raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    caplog.set_level(logging.WARNING)
    assert osv.check_dev_otp_config() is True
    assert "EMAIL_DEV_LOG_OTP" in caplog.text and "ignored" in caplog.text
    caplog.clear()
    monkeypatch.setenv("APP_ENV", "development")
    assert osv.check_dev_otp_config() is False and caplog.text == ""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setattr(osv.settings, "EMAIL_DEV_LOG_OTP", False, raising=False)
    assert osv.check_dev_otp_config() is False and caplog.text == ""


def test_main_runs_the_startup_check():
    import inspect
    import app.main as m
    assert "check_dev_otp_config" in inspect.getsource(m.lifespan)
