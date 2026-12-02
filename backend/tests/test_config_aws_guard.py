"""inject_aws_secrets must not let static AWS credentials from the application
secret shadow the instance role. Fake loader only; nothing calls AWS."""
import logging

import pytest

from app import config_aws

TOKEN = "bedrock-api-key-FAKE-VALUE-0123456789"
BLOCKED = ("AWS_BEARER_TOKEN_BEDROCK", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.delenv("APP_ENV", raising=False)
    for k in BLOCKED + ("BEDROCK_API_KEY_AUTH", "AWS_STATIC_CREDENTIALS_FROM_SECRET", "SOME_OTHER_KEY"):
        monkeypatch.delenv(k, raising=False)
    payload = {"AWS_BEARER_TOKEN_BEDROCK": TOKEN, "AWS_ACCESS_KEY_ID": "AKIAFAKEFAKE",
               "AWS_SECRET_ACCESS_KEY": "secret-FAKE-VALUE", "AWS_SESSION_TOKEN": "session-FAKE-VALUE",
               "SOME_OTHER_KEY": "kept"}
    monkeypatch.setattr(config_aws, "load_secrets_from_aws", lambda *a, **k: dict(payload))
    return payload


def test_bearer_token_not_injected_by_default(secret, monkeypatch, caplog):
    import os
    with caplog.at_level(logging.INFO, logger=config_aws.logger.name):
        config_aws.inject_aws_secrets()
    assert "AWS_BEARER_TOKEN_BEDROCK" not in os.environ
    assert os.environ["SOME_OTHER_KEY"] == "kept"
    warns = [r for r in caplog.records if r.levelno == logging.WARNING and "AWS_BEARER_TOKEN_BEDROCK" in r.getMessage()]
    assert len(warns) == 1
    for value in (TOKEN, str(len(TOKEN)), "AKIAFAKEFAKE", "secret-FAKE-VALUE", "session-FAKE-VALUE"):
        assert value not in caplog.text


def test_warns_once_across_calls(secret, caplog):
    config_aws._warned_ignored.clear()
    with caplog.at_level(logging.WARNING, logger=config_aws.logger.name):
        config_aws.inject_aws_secrets()
        config_aws.inject_aws_secrets()
    assert len([r for r in caplog.records if "AWS_BEARER_TOKEN_BEDROCK" in r.getMessage()]) == 1


def test_bearer_token_injected_when_opted_in(secret, monkeypatch):
    import os
    monkeypatch.setenv("BEDROCK_API_KEY_AUTH", "1")
    config_aws.inject_aws_secrets()
    assert os.environ["AWS_BEARER_TOKEN_BEDROCK"] == TOKEN


def test_existing_process_value_is_untouched(secret, monkeypatch, caplog):
    import os
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "from-real-env")
    config_aws.inject_aws_secrets()
    assert os.environ["AWS_BEARER_TOKEN_BEDROCK"] == "from-real-env"


@pytest.mark.parametrize("name", ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"])
def test_static_credentials_not_injected_by_default(secret, name, caplog):
    import os
    with caplog.at_level(logging.INFO, logger=config_aws.logger.name):
        config_aws.inject_aws_secrets()
    assert name not in os.environ
    assert not any(secret[name] in r.getMessage() for r in caplog.records)


def test_static_credentials_injected_when_opted_in(secret, monkeypatch):
    import os
    monkeypatch.setenv("AWS_STATIC_CREDENTIALS_FROM_SECRET", "1")
    config_aws.inject_aws_secrets()
    assert os.environ["AWS_ACCESS_KEY_ID"] == "AKIAFAKEFAKE"
    assert "AWS_BEARER_TOKEN_BEDROCK" not in os.environ  # separate opt-in


def test_static_credentials_in_real_env_untouched(secret, monkeypatch):
    import os
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "real-env-id")
    config_aws.inject_aws_secrets()
    assert os.environ["AWS_ACCESS_KEY_ID"] == "real-env-id"
