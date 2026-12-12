import pytest
from cryptography.fernet import Fernet

from app.config import settings
from app.services.linked.crypto import LinkedCryptoError, open_, seal


@pytest.fixture
def key_a():
    return Fernet.generate_key().decode()


@pytest.fixture
def key_b():
    return Fernet.generate_key().decode()


def test_round_trip(monkeypatch, key_a):
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", key_a)
    assert open_(seal("access-sandbox-x")) == "access-sandbox-x"


def test_ciphertext_differs_each_call(monkeypatch, key_a):
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", key_a)
    assert seal("access-sandbox-x") != seal("access-sandbox-x")


def test_rotation(monkeypatch, key_a, key_b):
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", key_a)
    token = seal("access-sandbox-x")
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", f"{key_b},{key_a}")
    assert open_(token) == "access-sandbox-x"


def test_missing_keys_raises(monkeypatch):
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", "")
    with pytest.raises(LinkedCryptoError):
        seal("x")
    with pytest.raises(LinkedCryptoError):
        open_("x")


def test_bad_token_raises(monkeypatch, key_a, key_b):
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", key_a)
    token = seal("secret")
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", key_b)
    with pytest.raises(LinkedCryptoError):
        open_(token)
