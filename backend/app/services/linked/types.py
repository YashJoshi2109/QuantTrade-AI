"""Provider-neutral value types and the provider protocol for linked accounts.

Normalized rows mirror the Linked* table columns. Accounts carry no mask or
account number; ``provider_account_id`` joins holdings and transactions to them.
"""
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Protocol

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


class LinkedProvider(Protocol):
    name: str

    def create_link(
        self, user_id: str, *, broker: "BrokerEntry", update_for: "LinkedConnection | None" = None
    ) -> dict: ...

    def fetch_holdings(self, credential: str) -> tuple[list[NormalizedAccount], list[NormalizedHolding]]: ...

    def fetch_transactions(self, credential: str, start: date, end: date) -> list[NormalizedTransaction]: ...

    def remove(self, credential: str) -> None: ...
