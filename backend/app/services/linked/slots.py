"""Lifetime per-provider connection budget. Plaid slots only ever grow."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.services.linked.models import ProviderSlot

_SNAPTRADE_LIMIT = 10**9  # paid per user, effectively unlimited


class SlotsFullError(Exception):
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
