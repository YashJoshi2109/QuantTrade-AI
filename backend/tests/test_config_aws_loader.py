"""The real secret loader must run end to end.

On 2026-12-02 a refactor removed the module-level cache that
``load_secrets_from_aws`` uses. Every other test faked the loader, so nothing
noticed; in production the loader raised NameError, no secret was injected and
the app started without DATABASE_URL. These tests call the real functions with
only boto3 faked.
"""
import json
import sys
import types

import pytest

from app import config_aws


class _FakeSecretsManager:
    calls = 0

    def get_secret_value(self, SecretId):
        type(self).calls += 1
        return {"SecretString": json.dumps({"DATABASE_URL": "postgresql://example.invalid/db", "PLAIN_SETTING": "x"})}


@pytest.fixture
def fake_boto3(monkeypatch):
    _FakeSecretsManager.calls = 0
    mod = types.ModuleType("boto3")
    mod.client = lambda service, region_name=None: _FakeSecretsManager()
    monkeypatch.setitem(sys.modules, "boto3", mod)
    monkeypatch.setitem(config_aws._secrets_cache, "data", None)
    monkeypatch.setitem(config_aws._secrets_cache, "expires", 0)
    return mod


def test_module_state_the_loader_needs_exists():
    assert isinstance(config_aws._secrets_cache, dict)
    assert {"data", "expires"} <= set(config_aws._secrets_cache)
    assert config_aws._CACHE_TTL > 0


def test_real_loader_returns_the_secret_and_caches_it(fake_boto3):
    first = config_aws.load_secrets_from_aws("any/name", "us-east-2")
    second = config_aws.load_secrets_from_aws("any/name", "us-east-2")
    assert first == second == {"DATABASE_URL": "postgresql://example.invalid/db", "PLAIN_SETTING": "x"}
    assert _FakeSecretsManager.calls == 1


def test_inject_puts_database_url_in_the_environment(fake_boto3, monkeypatch):
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("PLAIN_SETTING", raising=False)
    config_aws.inject_aws_secrets()
    import os
    try:
        assert os.environ.get("DATABASE_URL") == "postgresql://example.invalid/db"
        assert os.environ.get("PLAIN_SETTING") == "x"
    finally:
        os.environ.pop("DATABASE_URL", None)
        os.environ.pop("PLAIN_SETTING", None)
