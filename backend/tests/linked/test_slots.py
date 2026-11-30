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
