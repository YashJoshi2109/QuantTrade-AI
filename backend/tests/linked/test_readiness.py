"""Readiness gate: the feature is on only when every setting it needs is valid."""
import pytest
from cryptography.fernet import Fernet

from app.config import settings


@pytest.fixture
def ready(monkeypatch):
    monkeypatch.setattr(settings, "LINKED_ENABLED", True)
    monkeypatch.setattr(settings, "PLAID_CLIENT_ID", "client-id")
    monkeypatch.setattr(settings, "PLAID_SECRET", "secret")
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", Fernet.generate_key().decode())


def test_keys_valid(monkeypatch):
    from app.services.linked import crypto
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", "")
    assert crypto.keys_valid() is False
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", "not-a-fernet-key")
    assert crypto.keys_valid() is False
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", f"{Fernet.generate_key().decode()},bad")
    assert crypto.keys_valid() is False
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", Fernet.generate_key().decode())
    assert crypto.keys_valid() is True


def test_linked_ready_all_set(ready):
    from app.services.linked.readiness import linked_ready
    assert linked_ready() is True


@pytest.mark.parametrize("name,value", [
    ("LINKED_ENABLED", False),
    ("PLAID_CLIENT_ID", ""),
    ("PLAID_SECRET", ""),
    ("LINKED_TOKEN_KEYS", ""),
    ("LINKED_TOKEN_KEYS", "garbage"),
])
def test_linked_ready_missing_one(ready, monkeypatch, name, value):
    from app.services.linked.readiness import linked_ready
    monkeypatch.setattr(settings, name, value)
    assert linked_ready() is False
