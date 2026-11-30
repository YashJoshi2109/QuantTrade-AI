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
