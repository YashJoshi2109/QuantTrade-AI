from datetime import datetime

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.services.linked import crypto
from app.services.linked.plaid_adapter import PlaidError


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    from cryptography.fernet import Fernet
    from app.config import settings
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "", raising=False)


@pytest.fixture
def db():
    from app.db.database import Base
    from app.models.user import User
    from app.services.linked import models as m

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(eng, "connect")
    def _fk_on(dbapi_conn, _rec):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    import app.main  # noqa: F401  registers every table the User relationships cascade into
    Base.metadata.create_all(bind=eng)
    s = sessionmaker(bind=eng)()
    for uid in (1, 2):
        s.add(User(id=uid, email=f"u{uid}@example.com", username=f"u{uid}", is_verified=True,
                   created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1)))
    s.commit()
    yield s
    s.close()


class Recorder:
    name = "plaid"

    def __init__(self, error=None):
        self.removed = []
        self.error = error

    def remove(self, credential):
        self.removed.append(credential)
        if self.error:
            raise self.error


def _conn(db, user_id=1, item="item-1", inst="ins_1"):
    from app.services.linked.models import LinkedAccount, LinkedConnection, LinkedHolding
    c = LinkedConnection(user_id=user_id, provider="plaid", provider_item_id=item,
                         credential_enc=crypto.seal("tok-" + item), institution_id=inst)
    c.accounts.append(LinkedAccount(provider_account_id="a", holdings=[LinkedHolding(symbol="X")]))
    db.add(c)
    db.commit()
    return c


def _count(db, model):
    return db.execute(select(func.count()).select_from(model)).scalar_one()


def test_remove_calls_provider_then_deletes(db):
    from app.services.linked.delete import remove_connection
    from app.services.linked.models import LinkedConnection, LinkedHolding, ProviderSlot
    db.add(ProviderSlot(provider="plaid", used=3, limit=10))
    c = _conn(db)
    p = Recorder()
    assert remove_connection(db, c.id, 1, provider=p) is True
    assert p.removed == ["tok-item-1"]
    assert _count(db, LinkedConnection) == 0 and _count(db, LinkedHolding) == 0
    assert db.get(ProviderSlot, "plaid").used == 3


def test_remove_survives_provider_error(db):
    from app.services.linked.delete import remove_connection
    from app.services.linked.models import LinkedConnection
    c = _conn(db)
    assert remove_connection(db, c.id, 1, provider=Recorder(PlaidError("ITEM_NOT_FOUND", "gone"))) is True
    assert _count(db, LinkedConnection) == 0


def test_remove_wrong_user_or_missing(db):
    from app.services.linked.delete import remove_connection
    from app.services.linked.models import LinkedConnection
    c = _conn(db)
    p = Recorder()
    assert remove_connection(db, c.id, 2, provider=p) is False
    assert remove_connection(db, "missing", 1, provider=p) is False
    assert p.removed == [] and _count(db, LinkedConnection) == 1


def test_remove_without_provider_call(db):
    from app.services.linked.delete import remove_connection
    c = _conn(db)
    p = Recorder()
    assert remove_connection(db, c.id, 1, provider=p, call_provider=False) is True
    assert p.removed == []


def test_remove_all_for_user_counts_and_isolates(db, monkeypatch):
    from app.services.linked import delete as d
    from app.services.linked.models import LinkedConnection
    _conn(db, item="i1", inst="a")
    _conn(db, item="i2", inst="b")
    _conn(db, user_id=2, item="i3", inst="c")
    monkeypatch.setattr(d, "get_provider", lambda name: Recorder(RuntimeError("boom")))
    assert d.remove_all_for_user(db, 1) == 2
    assert _count(db, LinkedConnection) == 1


def test_account_delete_removes_linked(db, monkeypatch):
    from app.models.user import User
    from app.services import account_delete_service as ads
    from app.services.linked import delete as d
    from app.services.linked.models import LinkedAccount, LinkedConnection, LinkedHolding
    _conn(db)
    monkeypatch.setattr(d, "get_provider", lambda name: Recorder())
    ads.delete_user_account(db, db.get(User, 1))
    assert _count(db, LinkedConnection) == 0
    assert _count(db, LinkedAccount) == 0 and _count(db, LinkedHolding) == 0
    assert db.get(User, 1) is None


def test_account_delete_survives_linked_failure(db, monkeypatch):
    from app.models.billing import BillingCustomer
    from app.models.user import User
    from app.services import account_delete_service as ads
    from app.services.linked import delete as d
    db.add(BillingCustomer(user_id=1, stripe_customer_id="cus_1"))
    db.commit()

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(d, "remove_all_for_user", boom)
    ads.delete_user_account(db, db.get(User, 1))
    assert db.get(User, 1) is None
    assert _count(db, BillingCustomer) == 0


def test_account_delete_survives_linked_db_error(db, monkeypatch):
    """A cleanup whose statement failed leaves the session needing a rollback
    (on Postgres the whole transaction is aborted); the delete must still finish."""
    from app.models.user import User
    from app.services import account_delete_service as ads
    from app.services.linked import delete as d
    from app.services.linked.models import LinkedConnection

    def failing_statement(db_, user_id):
        db_.add(LinkedConnection(user_id=user_id, provider="plaid", provider_item_id=None,
                                 credential_enc="", institution_id="x"))
        db_.flush()  # NOT NULL violation: IntegrityError, session now needs rollback

    monkeypatch.setattr(d, "remove_all_for_user", failing_statement)
    ads.delete_user_account(db, db.get(User, 1))
    assert db.get(User, 1) is None
