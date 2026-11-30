import pytest
from pydantic import ValidationError

from app.config import Settings


@pytest.mark.parametrize("raw,expected", [
    ("sandbox", "sandbox"), ("Sandbox", "sandbox"), (" Production ", "production"), ("PRODUCTION", "production"),
])
def test_plaid_env_is_normalized(raw, expected):
    assert Settings(_env_file=None, SECRET_KEY="k", PLAID_ENV=raw).PLAID_ENV == expected


@pytest.mark.parametrize("raw", ["prod", "development", ""])
def test_plaid_env_other_values_fail(raw):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, SECRET_KEY="k", PLAID_ENV=raw)


def test_linked_enabled_defaults_off(monkeypatch):
    monkeypatch.delenv("LINKED_ENABLED", raising=False)
    assert Settings(_env_file=None, SECRET_KEY="k").LINKED_ENABLED is False


def test_user_item_limit_default(monkeypatch):
    monkeypatch.delenv("PLAID_USER_ITEM_LIMIT", raising=False)
    assert Settings(_env_file=None, SECRET_KEY="k").PLAID_USER_ITEM_LIMIT == 2


@pytest.mark.parametrize("name,default", [("PLAID_ITEM_LIMIT", 10), ("PLAID_USER_ITEM_LIMIT", 2)])
@pytest.mark.parametrize("raw", ["abc", "", "-1", "2.5", " "])
def test_invalid_limits_fall_back_to_default_with_warning(name, default, raw, caplog):
    with caplog.at_level("WARNING"):
        s = Settings(_env_file=None, SECRET_KEY="k", **{name: raw})
    assert getattr(s, name) == default
    assert name in caplog.text


@pytest.mark.parametrize("name", ["PLAID_ITEM_LIMIT", "PLAID_USER_ITEM_LIMIT"])
def test_valid_limits_parse(name):
    assert getattr(Settings(_env_file=None, SECRET_KEY="k", **{name: " 7 "}), name) == 7
    assert getattr(Settings(_env_file=None, SECRET_KEY="k", **{name: 0}), name) == 0


def test_beta_user_ids_default_empty(monkeypatch):
    monkeypatch.delenv("LINKED_BETA_USER_IDS", raising=False)
    assert Settings(_env_file=None, SECRET_KEY="k").LINKED_BETA_USER_IDS == ""


@pytest.mark.parametrize("name", ["LINKED_ENABLED", "LINKED_TRANSACTIONS_ENABLED", "SNAPTRADE_ENABLED"])
@pytest.mark.parametrize("raw,expected,warns", [
    ("", False, True), ("   ", False, True), ("enable", False, True),
    ("1", True, False), ("true", True, False), ("0", False, False),
])
def test_linked_flags_fail_closed(name, raw, expected, warns, caplog):
    with caplog.at_level("WARNING"):
        s = Settings(_env_file=None, SECRET_KEY="k", **{name: raw})
    assert getattr(s, name) is expected
    assert (name in caplog.text) is warns
