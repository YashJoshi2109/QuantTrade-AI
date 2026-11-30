from datetime import datetime

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@pytest.fixture
def db():
    from app.db.database import Base
    from app.models.user import User
    from app.services.linked import models as m

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(eng, "connect")
    def _fk_on(dbapi_conn, _rec):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(bind=eng, tables=[
        User.__table__, m.LinkedConnection.__table__, m.LinkedAccount.__table__,
        m.LinkedHolding.__table__, m.LinkedTransaction.__table__,
        m.LinkConsent.__table__, m.ProviderSlot.__table__,
    ])
    s = sessionmaker(bind=eng)()
    s.add(User(id=1, email="a@example.com", username="a", is_verified=True,
               created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1)))
    s.commit()
    yield s
    s.close()


def _conn(**kw):
    from app.services.linked.models import LinkedConnection
    base = dict(user_id=1, provider="plaid", provider_item_id="item-1",
                credential_enc="sealed", institution_id="ins_1", institution_name="Bank")
    base.update(kw)
    return LinkedConnection(**base)


def _count(db, model):
    return db.execute(select(func.count()).select_from(model)).scalar_one()


def test_cascade_on_connection_delete(db):
    from datetime import date
    from app.services.linked.models import LinkedAccount, LinkedHolding, LinkedTransaction

    c = _conn()
    a = LinkedAccount(provider_account_id="acc-1", name="Brokerage")
    a.holdings.append(LinkedHolding(symbol="AAPL", security_type="equity", quantity=1.0))
    a.transactions.append(LinkedTransaction(provider_txn_id="t1", date=date(2026, 1, 2), type="buy"))
    c.accounts.append(a)
    db.add(c)
    db.commit()
    assert (_count(db, LinkedAccount), _count(db, LinkedHolding), _count(db, LinkedTransaction)) == (1, 1, 1)

    db.delete(c)
    db.commit()
    assert (_count(db, LinkedAccount), _count(db, LinkedHolding), _count(db, LinkedTransaction)) == (0, 0, 0)


def test_cascade_on_raw_sql_delete(db):
    from sqlalchemy import text
    from app.services.linked.models import LinkedAccount, LinkedHolding

    c = _conn()
    a = LinkedAccount(provider_account_id="acc-1", name="Brokerage")
    a.holdings.append(LinkedHolding(symbol="AAPL", security_type="equity"))
    c.accounts.append(a)
    db.add(c)
    db.commit()

    db.execute(text("DELETE FROM linked_connections"))
    db.commit()
    assert _count(db, LinkedAccount) == 0
    assert _count(db, LinkedHolding) == 0


def test_unique_user_provider_institution(db):
    db.add(_conn())
    db.commit()
    db.add(_conn(provider_item_id="item-2"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_provider_slot_survives_connection_delete(db):
    from app.services.linked.models import LinkedConnection, ProviderSlot

    db.add_all([_conn(), ProviderSlot(provider="plaid", used=1, limit=100)])
    db.commit()
    db.delete(db.query(LinkedConnection).one())
    db.commit()
    slot = db.get(ProviderSlot, "plaid")
    assert (slot.used, slot.limit) == (1, 100)
