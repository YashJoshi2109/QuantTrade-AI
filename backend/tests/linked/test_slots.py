import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@pytest.fixture
def db():
    from app.db.database import Base
    from app.services.linked import models as m

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=eng, tables=[m.ProviderSlot.__table__])
    s = sessionmaker(bind=eng)()
    yield s
    s.close()


def _set_limit(monkeypatch, n):
    from app.config import settings
    monkeypatch.setattr(settings, "PLAID_ITEM_LIMIT", n)


def test_slots_left_full_limit_without_row(db, monkeypatch):
    from app.services.linked.slots import slots_left
    _set_limit(monkeypatch, 10)
    assert slots_left(db, "plaid") == 10
    assert slots_left(db, "snaptrade") == 10**9


def test_reserve_until_limit_then_raises(db, monkeypatch):
    from app.services.linked.slots import SlotsFullError, reserve_slot, slots_left
    _set_limit(monkeypatch, 2)
    reserve_slot(db, "plaid")
    reserve_slot(db, "plaid")
    assert slots_left(db, "plaid") == 0
    with pytest.raises(SlotsFullError):
        reserve_slot(db, "plaid")
    from app.services.linked.models import ProviderSlot
    assert db.get(ProviderSlot, "plaid").used == 2


def test_reserve_does_not_commit(db, monkeypatch):
    from app.services.linked.slots import reserve_slot
    from app.services.linked.models import ProviderSlot
    _set_limit(monkeypatch, 5)
    reserve_slot(db, "plaid")
    db.rollback()
    assert db.get(ProviderSlot, "plaid") is None


def test_raised_setting_updates_stored_limit(db, monkeypatch):
    from app.services.linked.slots import SlotsFullError, reserve_slot, slots_left
    _set_limit(monkeypatch, 1)
    reserve_slot(db, "plaid")
    with pytest.raises(SlotsFullError):
        reserve_slot(db, "plaid")
    _set_limit(monkeypatch, 3)
    assert slots_left(db, "plaid") == 2
    reserve_slot(db, "plaid")
    assert slots_left(db, "plaid") == 1


def test_snaptrade_limit_huge(db):
    from app.services.linked.slots import reserve_slot, slots_left
    reserve_slot(db, "snaptrade")
    assert slots_left(db, "snaptrade") == 10**9 - 1


def test_unknown_provider_rejected(db):
    from app.services.linked.slots import reserve_slot
    with pytest.raises(ValueError):
        reserve_slot(db, "bogus")


def test_refund_slot_decrements_and_floors_at_zero(db, monkeypatch):
    from app.services.linked.models import ProviderSlot
    from app.services.linked.slots import refund_slot, reserve_slot
    _set_limit(monkeypatch, 3)
    refund_slot(db, "plaid")  # no row: no-op
    reserve_slot(db, "plaid")
    reserve_slot(db, "plaid")
    refund_slot(db, "plaid")
    assert db.get(ProviderSlot, "plaid").used == 1
    refund_slot(db, "plaid")
    refund_slot(db, "plaid")
    assert db.get(ProviderSlot, "plaid").used == 0


@pytest.fixture
def udb():
    from app.db.database import Base
    from app.models.user import User  # noqa: F401  (FK target)
    from app.services.linked import models as m

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=eng, tables=[m.ProviderSlot.__table__, m.LinkedUserBudget.__table__, m.LinkedAccessGrant.__table__])
    s = sessionmaker(bind=eng)()
    yield s
    s.close()


def test_user_budget_reserve_until_limit_then_raises(udb, monkeypatch):
    from app.config import settings
    from app.services.linked.models import LinkedUserBudget
    from app.services.linked.slots import UserLimitError, reserve_user_slot, user_slots_left
    monkeypatch.setattr(settings, "PLAID_USER_ITEM_LIMIT", 2)
    assert user_slots_left(udb, 1, "plaid") == 2
    reserve_user_slot(udb, 1, "plaid")
    reserve_user_slot(udb, 1, "plaid")
    assert user_slots_left(udb, 1, "plaid") == 0
    with pytest.raises(UserLimitError):
        reserve_user_slot(udb, 1, "plaid")
    assert udb.get(LinkedUserBudget, (1, "plaid")).used == 2
    assert user_slots_left(udb, 2, "plaid") == 2  # per user


def test_user_budget_refund_floors_at_zero(udb, monkeypatch):
    from app.config import settings
    from app.services.linked.models import LinkedUserBudget
    from app.services.linked.slots import refund_user_slot, reserve_user_slot
    monkeypatch.setattr(settings, "PLAID_USER_ITEM_LIMIT", 2)
    refund_user_slot(udb, 1, "plaid")  # no row: no-op
    reserve_user_slot(udb, 1, "plaid")
    refund_user_slot(udb, 1, "plaid")
    refund_user_slot(udb, 1, "plaid")
    assert udb.get(LinkedUserBudget, (1, "plaid")).used == 0


def test_user_budget_lowered_limit_blocks(udb, monkeypatch):
    from app.config import settings
    from app.services.linked.slots import UserLimitError, reserve_user_slot, user_slots_left
    monkeypatch.setattr(settings, "PLAID_USER_ITEM_LIMIT", 0)
    assert user_slots_left(udb, 1, "plaid") == 0
    with pytest.raises(UserLimitError):
        reserve_user_slot(udb, 1, "plaid")
