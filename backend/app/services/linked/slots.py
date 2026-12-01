"""Lifetime connection budgets. Plaid slots only ever grow.

Two counters: ``ProviderSlot`` for the whole account and ``LinkedUserBudget``
per user. Both are reserved in the caller's transaction and refunded only
together, when the provider definitively rejected the exchange.
"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.services.linked.models import LinkedUserBudget, ProviderSlot

_SNAPTRADE_LIMIT = 10**9  # paid per user, effectively unlimited


class SlotsFullError(Exception):
    pass


class UserLimitError(Exception):
    pass


def _limit_for(provider: str) -> int:
    if provider == "plaid":
        return settings.PLAID_ITEM_LIMIT
    if provider == "snaptrade":
        return _SNAPTRADE_LIMIT
    raise ValueError(f"unknown provider: {provider}")


def slots_left(db: Session, provider: str) -> int:
    limit = _limit_for(provider)
    row = db.get(ProviderSlot, provider)
    if row is None:
        return limit
    return max(0, limit - row.used)


def reserve_slot(db: Session, provider: str) -> None:
    """Take one slot. Caller owns the transaction (no commit here)."""
    limit = _limit_for(provider)
    row = db.execute(
        select(ProviderSlot).where(ProviderSlot.provider == provider).with_for_update()
    ).scalar_one_or_none()
    if row is None:
        row = ProviderSlot(provider=provider, used=0, limit=limit)
        db.add(row)
    elif row.limit != limit:
        row.limit = limit
    if row.used >= row.limit:
        raise SlotsFullError(provider)
    row.used += 1
    db.flush()


def refund_slot(db: Session, provider: str) -> None:
    """Give one slot back. The only decrement of ``used``.

    Used solely when the provider definitively rejected the exchange, so no
    Item exists on its side. Never goes below 0. Flushes only; the caller commits.
    """
    row = db.execute(
        select(ProviderSlot).where(ProviderSlot.provider == provider).with_for_update()
    ).scalar_one_or_none()
    if row is None:
        return
    row.used = max(0, row.used - 1)
    db.flush()


def user_limit_for(db: Session, user_id: int, provider: str) -> int:
    """The lifetime cap for one user: an admin's per-user override, else the env default."""
    if provider == "plaid":
        from app.services.linked.access import user_limit_override  # access imports models only
        override = user_limit_override(db, user_id)
        return override if override is not None else settings.PLAID_USER_ITEM_LIMIT
    if provider == "snaptrade":
        return _SNAPTRADE_LIMIT
    raise ValueError(f"unknown provider: {provider}")


def user_slots_left(db: Session, user_id: int, provider: str) -> int:
    limit = user_limit_for(db, user_id, provider)
    row = db.get(LinkedUserBudget, (user_id, provider))
    return max(0, limit - (row.used if row is not None else 0))


def reserve_user_slot(db: Session, user_id: int, provider: str) -> None:
    """Take one of the user's lifetime slots. Caller owns the transaction."""
    limit = user_limit_for(db, user_id, provider)
    row = db.execute(
        select(LinkedUserBudget)
        .where(LinkedUserBudget.user_id == user_id, LinkedUserBudget.provider == provider)
        .with_for_update()
    ).scalar_one_or_none()
    if row is None:
        row = LinkedUserBudget(user_id=user_id, provider=provider, used=0)
        db.add(row)
    if row.used >= limit:
        raise UserLimitError(provider)
    row.used += 1
    db.flush()


def refund_user_slot(db: Session, user_id: int, provider: str) -> None:
    """Give one of the user's slots back. Called only next to ``refund_slot``."""
    row = db.execute(
        select(LinkedUserBudget)
        .where(LinkedUserBudget.user_id == user_id, LinkedUserBudget.provider == provider)
        .with_for_update()
    ).scalar_one_or_none()
    if row is None:
        return
    row.used = max(0, row.used - 1)
    db.flush()
