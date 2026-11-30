"""Provider-neutral value types and the provider protocol for linked accounts.

Normalized rows mirror the Linked* table columns. Accounts carry no mask or
account number; ``provider_account_id`` joins holdings and transactions to them.
"""
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Protocol

# Lengths of the bounded string columns in models.py. Every normalized row is
# clipped to them on construction, so a long provider value cannot fail a sync.
CURRENCY_LEN = 16  # Plaid unofficial codes can be 4+ letters (USDT, DOGE)
# The join key is clipped identically on all three rows, so a holding or a
# transaction still finds its (clipped) account.
ACCOUNT_ID_LEN = 255
_ACCOUNT_LENGTHS = {"provider_account_id": ACCOUNT_ID_LEN, "name": 255, "type": 50, "subtype": 50,
                    "currency": CURRENCY_LEN}
_HOLDING_LENGTHS = {"provider_account_id": ACCOUNT_ID_LEN, "security_type": 20, "symbol": 32,
                    "display_name": 255, "currency": CURRENCY_LEN, "option_underlying": 32, "option_type": 10}
_TXN_LENGTHS = {"provider_account_id": ACCOUNT_ID_LEN, "provider_txn_id": 255, "type": 20, "subtype": 50,
                "symbol": 32, "currency": CURRENCY_LEN}


def _clip(row, lengths: dict[str, int]) -> None:
    for name, limit in lengths.items():
        value = getattr(row, name)
        if isinstance(value, str) and len(value) > limit:
            object.__setattr__(row, name, value[:limit])

if TYPE_CHECKING:
    from app.services.linked.catalog import BrokerEntry
    from app.services.linked.models import LinkedConnection


@dataclass(frozen=True)
class NormalizedAccount:
    provider_account_id: str
    name: str | None = None
    type: str | None = None
    subtype: str | None = None
    currency: str | None = None
    cash_value: float | None = None
    total_value: float | None = None

    def __post_init__(self):
        _clip(self, _ACCOUNT_LENGTHS)


@dataclass(frozen=True)
class NormalizedHolding:
    provider_account_id: str
    security_type: str = "other"
    symbol: str | None = None
    display_name: str | None = None
    quantity: float | None = None
    price: float | None = None
    market_value: float | None = None
    cost_basis: float | None = None
    currency: str | None = None
    option_underlying: str | None = None
    option_type: str | None = None
    option_strike: float | None = None
    option_expiry: date | None = None
    as_of: datetime | None = None

    def __post_init__(self):
        _clip(self, _HOLDING_LENGTHS)


@dataclass(frozen=True)
class NormalizedTransaction:
    provider_account_id: str
    provider_txn_id: str
    date: date
    type: str = "other"
    subtype: str | None = None
    symbol: str | None = None
    quantity: float | None = None
    price: float | None = None
    amount: float | None = None
    currency: str | None = None

    def __post_init__(self):
        _clip(self, _TXN_LENGTHS)


class LinkedProvider(Protocol):
    name: str

    def create_link(
        self, user_id: str, *, broker: "BrokerEntry", update_for: "LinkedConnection | None" = None
    ) -> dict: ...

    def fetch_holdings(self, credential: str) -> tuple[list[NormalizedAccount], list[NormalizedHolding]]: ...

    def fetch_transactions(self, credential: str, start: date, end: date) -> list[NormalizedTransaction]: ...

    def remove(self, credential: str) -> None: ...
