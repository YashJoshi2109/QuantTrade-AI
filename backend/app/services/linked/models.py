"""Linked (read-only) investment account tables, provider neutral.

Credentials live only in ``LinkedConnection.credential_enc`` (sealed). No
account mask or account number is stored anywhere.
"""
import uuid

from sqlalchemy import (
    Boolean, Column, Date, DateTime, Float, ForeignKey, Integer, String,
    Text, UniqueConstraint,
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.db.database import Base


def _uuid() -> str:
    return str(uuid.uuid4())


class LinkedConnection(Base):
    __tablename__ = "linked_connections"
    __table_args__ = (
        UniqueConstraint("provider", "provider_item_id", name="uq_linked_conn_provider_item"),
        UniqueConstraint("user_id", "provider", "institution_id", name="uq_linked_conn_user_provider_inst"),
    )

    id = Column(String(36), primary_key=True, default=_uuid)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    provider = Column(String(20), nullable=False)  # plaid | snaptrade
    provider_item_id = Column(String(255), nullable=False)
    credential_enc = Column(Text, nullable=False)
    institution_id = Column(String(255), nullable=False)
    institution_name = Column(String(255))
    broker_slug = Column(String(100))
    # active | login_required | pending_disconnect | revoked | error
    status = Column(String(30), nullable=False, default="active")
    history_ready = Column(Boolean, nullable=False, default=False)
    last_synced_at = Column(DateTime(timezone=True))
    last_error_code = Column(String(100))
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    accounts = relationship("LinkedAccount", back_populates="connection", cascade="all, delete-orphan")


class LinkedAccount(Base):
    __tablename__ = "linked_accounts"

    id = Column(String(36), primary_key=True, default=_uuid)
    connection_id = Column(String(36), ForeignKey("linked_connections.id", ondelete="CASCADE"), nullable=False, index=True)
    provider_account_id = Column(String(255), nullable=False)
    name = Column(String(255))
    type = Column(String(50))
    subtype = Column(String(50))
    currency = Column(String(16))  # 4+ letter crypto codes (USDT, DOGE)
    cash_value = Column(Float)
    total_value = Column(Float)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())

    connection = relationship("LinkedConnection", back_populates="accounts")
    holdings = relationship("LinkedHolding", back_populates="account", cascade="all, delete-orphan")
    transactions = relationship("LinkedTransaction", back_populates="account", cascade="all, delete-orphan")


class LinkedHolding(Base):
    __tablename__ = "linked_holdings"

    id = Column(String(36), primary_key=True, default=_uuid)
    account_id = Column(String(36), ForeignKey("linked_accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    symbol = Column(String(32))
    display_name = Column(String(255))
    # equity | etf | mutual_fund | option | crypto | fixed_income | cash | other
    security_type = Column(String(20), nullable=False, default="other")
    quantity = Column(Float)
    price = Column(Float)
    market_value = Column(Float)
    cost_basis = Column(Float)
    currency = Column(String(16))  # 4+ letter crypto codes (USDT, DOGE)
    option_underlying = Column(String(32))
    option_type = Column(String(10))
    option_strike = Column(Float)
    option_expiry = Column(Date)
    as_of = Column(DateTime(timezone=True))

    account = relationship("LinkedAccount", back_populates="holdings")


class LinkedTransaction(Base):
    __tablename__ = "linked_transactions"
    __table_args__ = (
        UniqueConstraint("account_id", "provider_txn_id", name="uq_linked_txn_account_provider_txn"),
    )

    id = Column(String(36), primary_key=True, default=_uuid)
    account_id = Column(String(36), ForeignKey("linked_accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    provider_txn_id = Column(String(255), nullable=False)
    date = Column(Date, nullable=False)
    # buy | sell | dividend | fee | transfer | cash | other
    type = Column(String(20), nullable=False, default="other")
    subtype = Column(String(50))
    symbol = Column(String(32))
    quantity = Column(Float)
    price = Column(Float)
    amount = Column(Float)
    currency = Column(String(16))  # 4+ letter crypto codes (USDT, DOGE)

    account = relationship("LinkedAccount", back_populates="transactions")


class LinkConsent(Base):
    """One row per user, provider and copy version; accepting again refreshes it."""
    __tablename__ = "link_consents"
    __table_args__ = (
        UniqueConstraint("user_id", "provider", "copy_version", name="uq_link_consent_user_provider_version"),
    )

    id = Column(String(36), primary_key=True, default=_uuid)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    provider = Column(String(20), nullable=False)
    copy_version = Column(String(50), nullable=False)
    accepted_at = Column(DateTime(timezone=True), server_default=func.now())
    ip_hash = Column(String(64))


class ProviderSlot(Base):
    """Per-provider capacity counter. Never deleted on disconnect; Plaid count only grows."""
    __tablename__ = "provider_slots"

    provider = Column(String(20), primary_key=True)
    used = Column(Integer, nullable=False, default=0)
    # "limit" is a SQL reserved word, so the DB column is slot_limit.
    limit = Column("slot_limit", Integer, nullable=False)


class SnapTradeUser(Base):
    """One SnapTrade user per app user. The userSecret is sealed; the id carries no PII."""
    __tablename__ = "snaptrade_users"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    snaptrade_user_id = Column(String(64), nullable=False, unique=True)
    user_secret_enc = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class LinkedUserBudget(Base):
    """Lifetime connections one user has spent per provider.

    Moves in lock-step with ProviderSlot: incremented in the same transaction as
    the slot reservation and decremented only with a definitive-rejection refund.
    Disconnecting never lowers it.
    """
    __tablename__ = "linked_user_budgets"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    provider = Column(String(20), primary_key=True)
    used = Column(Integer, nullable=False, default=0)


class LinkedPendingRemoval(Base):
    """A provider Item whose removal failed and must be retried.

    Written before the connection row is deleted, so the only copy of the item
    id and sealed credential is never lost. No foreign key to users: it must
    outlive the user's account deletion.
    """
    __tablename__ = "linked_pending_removals"

    id = Column(String(36), primary_key=True, default=_uuid)
    provider = Column(String(20), nullable=False)
    provider_item_id = Column(String(255), nullable=False)
    credential_enc = Column(Text, nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    last_error_code = Column(String(100))
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class LinkedSetting(Base):
    """Small key/value operator settings (today: ``access_mode``). Never holds secrets."""
    __tablename__ = "linked_settings"

    key = Column(String(50), primary_key=True)
    value = Column(String(100), nullable=False)
    updated_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class LinkedAccessGrant(Base):
    """An admin-granted right to create new connections, plus an optional lifetime cap.

    ``limit_override`` (1 to 5) replaces ``PLAID_USER_ITEM_LIMIT`` for this user.
    It only changes the cap; the user's counter is never touched by it.
    """
    __tablename__ = "linked_access_grants"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    granted_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    granted_at = Column(DateTime(timezone=True), server_default=func.now())
    note = Column(String(200))
    limit_override = Column(Integer)


class LinkedEvent(Base):
    """Append-only lifecycle and admin trail. No credentials, tokens or portfolio data."""
    __tablename__ = "linked_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    event_type = Column(String(40), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True)
    actor_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"))
    # No foreign key: the row outlives the connection it describes.
    connection_id = Column(String(36))
    provider = Column(String(20))
    institution_name = Column(String(255))
    detail = Column(String(100))
