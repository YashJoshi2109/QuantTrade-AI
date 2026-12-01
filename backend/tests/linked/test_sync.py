from datetime import date, datetime

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.services.linked import crypto
from app.services.linked.plaid_adapter import PlaidError
from app.services.linked.types import NormalizedAccount, NormalizedHolding, NormalizedTransaction


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    from cryptography.fernet import Fernet
    from app.config import settings
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "LINKED_ENABLED", True)
    monkeypatch.setattr(settings, "PLAID_CLIENT_ID", "client-id")
    monkeypatch.setattr(settings, "PLAID_SECRET", "secret")
    monkeypatch.setattr(settings, "LINKED_TRANSACTIONS_ENABLED", False)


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
        m.LinkedHolding.__table__, m.LinkedTransaction.__table__, m.LinkedEvent.__table__,
    ])
    s = sessionmaker(bind=eng)()
    s.add(User(id=1, email="a@example.com", username="a", is_verified=True,
               created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1)))
    s.commit()
    yield s
    s.close()


class FakeProvider:
    name = "plaid"

    def __init__(self, holdings_error=None, txn_error=None):
        self.holdings_error = holdings_error
        self.txn_error = txn_error
        self.txn_calls = []
        self.credentials = []

    def fetch_holdings(self, credential):
        self.credentials.append(credential)
        if self.holdings_error:
            raise self.holdings_error
        return (
            [NormalizedAccount(provider_account_id="a1", name="Brokerage", total_value=100.0)],
            [NormalizedHolding(provider_account_id="a1", symbol="AAPL", quantity=1, security_type="equity"),
             NormalizedHolding(provider_account_id="a1", symbol="MSFT", quantity=2, security_type="equity")],
        )

    def fetch_transactions(self, credential, start, end):
        self.txn_calls.append((start, end))
        if self.txn_error:
            raise self.txn_error
        return [NormalizedTransaction(provider_account_id="a1", provider_txn_id="t1", date=date(2026, 11, 1), type="buy"),
                NormalizedTransaction(provider_account_id="zz", provider_txn_id="t2", date=date(2026, 11, 2))]

    def remove(self, credential):
        pass


def _conn(db, **kw):
    from app.services.linked.models import LinkedConnection
    base = dict(user_id=1, provider="plaid", provider_item_id="item-1",
                credential_enc=crypto.seal("access-secret"), institution_id="ins_1")
    base.update(kw)
    c = LinkedConnection(**base)
    db.add(c)
    db.commit()
    return c


def _count(db, model):
    return db.execute(select(func.count()).select_from(model)).scalar_one()


def test_sync_replaces_holdings_not_duplicates(db):
    from app.services.linked.models import LinkedAccount, LinkedHolding
    from app.services.linked.sync import sync_connection
    c = _conn(db)
    p = FakeProvider()
    r1 = sync_connection(db, c.id, provider=p)
    r2 = sync_connection(db, c.id, provider=p)
    assert (r1.holdings, r1.status) == (2, "active")
    assert r2.holdings == 2
    assert _count(db, LinkedHolding) == 2
    assert _count(db, LinkedAccount) == 1
    db.refresh(c)
    assert c.status == "active" and c.last_synced_at is not None and c.last_error_code is None
    assert p.credentials == ["access-secret", "access-secret"]


def test_transactions_skipped_when_disabled(db):
    from app.services.linked.models import LinkedTransaction
    from app.services.linked.sync import sync_connection
    c = _conn(db, history_ready=True)
    p = FakeProvider()
    r = sync_connection(db, c.id, provider=p)
    assert p.txn_calls == [] and r.transactions == 0
    assert _count(db, LinkedTransaction) == 0


def test_transactions_upsert_idempotent(db, monkeypatch):
    from app.config import settings
    from app.services.linked.models import LinkedTransaction
    from app.services.linked.sync import sync_connection
    monkeypatch.setattr(settings, "LINKED_TRANSACTIONS_ENABLED", True)
    c = _conn(db, history_ready=True)
    p = FakeProvider()
    r1 = sync_connection(db, c.id, provider=p)
    r2 = sync_connection(db, c.id, provider=p)
    assert r1.transactions == 1 and r2.transactions == 1
    assert _count(db, LinkedTransaction) == 1
    (s1, e1), (s2, e2) = p.txn_calls
    assert (e1 - s1).days > 600       # first ready sync: 24 months
    assert (e2 - s2).days == 30       # then 30 days


def test_transactions_wait_for_history_ready(db):
    from app.services.linked.sync import sync_connection
    c = _conn(db, history_ready=False)
    p = FakeProvider()
    sync_connection(db, c.id, provider=p, include_transactions=True)
    assert p.txn_calls == []


def test_product_not_ready_is_holdings_only(db):
    from app.services.linked.sync import sync_connection
    c = _conn(db, history_ready=True)
    p = FakeProvider(txn_error=PlaidError("PRODUCT_NOT_READY", "later"))
    r = sync_connection(db, c.id, provider=p, include_transactions=True)
    assert (r.status, r.holdings, r.transactions) == ("active", 2, 0)


def test_login_required_sets_status_and_keeps_holdings(db):
    from app.services.linked.models import LinkedHolding
    from app.services.linked.sync import sync_connection
    c = _conn(db)
    sync_connection(db, c.id, provider=FakeProvider())
    r = sync_connection(db, c.id, provider=FakeProvider(holdings_error=PlaidError("ITEM_LOGIN_REQUIRED", "x")))
    assert r.status == "login_required"
    db.refresh(c)
    assert c.status == "login_required" and c.last_error_code == "ITEM_LOGIN_REQUIRED"
    assert _count(db, LinkedHolding) == 2


def test_other_error_sets_error_status(db):
    from app.services.linked.sync import sync_connection
    c = _conn(db)
    r = sync_connection(db, c.id, provider=FakeProvider(holdings_error=PlaidError("INTERNAL_SERVER_ERROR", "x")))
    assert r.status == "error"
    db.refresh(c)
    assert c.status == "error" and c.last_error_code == "INTERNAL_SERVER_ERROR"


def test_sync_vanished_connection_is_noop(db):
    from app.services.linked.sync import sync_connection
    r = sync_connection(db, "nope", provider=FakeProvider())
    assert (r.holdings, r.transactions) == (0, 0)


def test_sync_all_isolates_failures_and_skips_inactive(db, monkeypatch):
    from app.services.linked import sync as s
    good = _conn(db, provider_item_id="i1", institution_id="a")
    bad = _conn(db, provider_item_id="i2", institution_id="b")
    _conn(db, provider_item_id="i3", institution_id="c", status="revoked")
    real = s.sync_connection

    def flaky(db_, cid, **kw):
        if cid == bad.id:
            raise RuntimeError("boom")
        return real(db_, cid, provider=FakeProvider())

    monkeypatch.setattr(s, "sync_connection", flaky)
    assert s.sync_all(db) == 1
    db.refresh(good)
    assert good.status == "active"


def test_sync_all_disabled(db, monkeypatch):
    from app.config import settings
    from app.services.linked import sync as s
    _conn(db)
    monkeypatch.setattr(settings, "LINKED_ENABLED", False)
    monkeypatch.setattr(s, "sync_connection", lambda *a, **k: pytest.fail("called"))
    assert s.sync_all(db) == 0


def test_sync_all_not_ready_when_keys_missing(db, monkeypatch):
    from app.config import settings
    from app.services.linked import sync as s
    _conn(db)
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", "")
    monkeypatch.setattr(s, "sync_connection", lambda *a, **k: pytest.fail("called"))
    assert s.sync_all(db) == 0


def test_get_provider():
    from app.services.linked.plaid_adapter import PlaidProvider
    from app.services.linked.sync import get_provider
    assert isinstance(get_provider("plaid"), PlaidProvider)
    with pytest.raises(ValueError):
        get_provider("other")


def test_sync_all_retries_error_skips_login_required(db):
    from app.services.linked import sync as s
    err = _conn(db, provider_item_id="i1", institution_id="a", status="error", last_error_code="ReadTimeout")
    lr = _conn(db, provider_item_id="i2", institution_id="b", status="login_required")
    orig = s.get_provider
    s.get_provider = lambda name: FakeProvider()
    try:
        assert s.sync_all(db) == 1
    finally:
        s.get_provider = orig
    db.refresh(err)
    db.refresh(lr)
    assert err.status == "active" and err.last_error_code is None
    assert lr.status == "login_required"


def test_sync_removes_previously_stored_non_investment_accounts(db):
    """Rows stored before the investment-only filter (checking, credit) go on the next sync."""
    from app.services.linked.models import LinkedAccount, LinkedHolding
    from app.services.linked.sync import sync_connection
    c = _conn(db)
    c.accounts.append(LinkedAccount(provider_account_id="chk", name="Checking", type="depository",
                                    cash_value=5000.0, holdings=[LinkedHolding(symbol="CUR:USD")]))
    db.commit()
    assert sync_connection(db, c.id, provider=FakeProvider()).status == "active"
    rows = db.execute(select(LinkedAccount.provider_account_id)).scalars().all()
    assert rows == ["a1"]
    assert _count(db, LinkedHolding) == 2
