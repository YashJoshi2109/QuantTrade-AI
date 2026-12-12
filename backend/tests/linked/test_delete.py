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


# ---- pending removals (failed provider removals are kept and retried) -----

def _pending(db):
    from app.services.linked.models import LinkedPendingRemoval
    return db.execute(select(LinkedPendingRemoval)).scalars().all()


@pytest.mark.parametrize("error", [TimeoutError("down"), PlaidError("INVALID_API_KEYS", "bad keys", 400),
                                   ValueError("unknown linked provider: plaid")])
def test_failed_removal_records_pending_removal_and_deletes_data(db, error, caplog):
    from app.services.linked.delete import remove_connection
    from app.services.linked.models import LinkedAccount, LinkedConnection, LinkedHolding
    c = _conn(db)
    sealed = c.credential_enc
    with caplog.at_level("DEBUG"):
        assert remove_connection(db, c.id, 1, provider=Recorder(error)) is True
    assert _count(db, LinkedConnection) == 0
    assert _count(db, LinkedAccount) == 0 and _count(db, LinkedHolding) == 0
    rows = _pending(db)
    assert len(rows) == 1
    row = rows[0]
    assert (row.provider, row.provider_item_id, row.attempts) == ("plaid", "item-1", 1)
    assert row.credential_enc == sealed and crypto.open_(row.credential_enc) == "tok-item-1"
    assert row.last_error_code
    assert "item-1" in caplog.text and "tok-item-1" not in caplog.text and sealed not in caplog.text


def test_item_not_found_needs_no_pending_removal(db):
    from app.services.linked.delete import remove_connection
    c = _conn(db)
    assert remove_connection(db, c.id, 1, provider=Recorder(PlaidError("ITEM_NOT_FOUND", "gone", 400))) is True
    assert _pending(db) == []


def test_successful_removal_and_revoke_path_record_nothing(db):
    from app.services.linked.delete import remove_connection
    c1 = _conn(db, item="i1", inst="a")
    c2 = _conn(db, item="i2", inst="b")
    assert remove_connection(db, c1.id, 1, provider=Recorder()) is True
    assert remove_connection(db, c2.id, 1, provider=Recorder(TimeoutError("x")), call_provider=False) is True
    assert _pending(db) == []


def test_pending_removal_written_before_row_delete(db, monkeypatch):
    """If the delete cannot be committed, the connection row (and its credential) stays."""
    from sqlalchemy.orm import Session
    from app.services.linked.delete import remove_connection
    from app.services.linked.models import LinkedConnection
    c = _conn(db)
    cid = c.id
    real = Session.commit

    def boom(self):
        raise RuntimeError("db down")

    monkeypatch.setattr(Session, "commit", boom)
    with pytest.raises(RuntimeError):
        remove_connection(db, cid, 1, provider=Recorder(TimeoutError("x")))
    monkeypatch.setattr(Session, "commit", real)
    db.rollback()
    assert db.get(LinkedConnection, cid) is not None


def test_pending_removals_survive_account_deletion(db, monkeypatch):
    from app.models.user import User
    from app.services import account_delete_service as ads
    from app.services.linked import delete as d
    _conn(db)
    monkeypatch.setattr(d, "get_provider", lambda name: Recorder(TimeoutError("plaid down")))
    ads.delete_user_account(db, db.get(User, 1))
    assert db.get(User, 1) is None
    rows = _pending(db)
    assert len(rows) == 1 and rows[0].provider_item_id == "item-1"


def _tombstone(db, item="item-9", provider="plaid", attempts=1, token="tok-9"):
    from app.services.linked.models import LinkedPendingRemoval
    row = LinkedPendingRemoval(provider=provider, provider_item_id=item, credential_enc=crypto.seal(token),
                               attempts=attempts, last_error_code="TimeoutError")
    db.add(row)
    db.commit()
    return row


def test_retry_clears_on_success_and_on_item_not_found(db, monkeypatch):
    from app.services.linked import delete as d
    _tombstone(db, item="a", token="tok-a")
    _tombstone(db, item="b", token="tok-b")
    calls = []

    class P:
        def remove(self, credential):
            calls.append(credential)
            if credential == "tok-b":
                raise PlaidError("ITEM_NOT_FOUND", "gone", 400)

    monkeypatch.setattr(d, "get_provider", lambda name: P())
    assert d.retry_pending_removals(db) == 2
    assert sorted(calls) == ["tok-a", "tok-b"]
    assert _pending(db) == []


def test_retry_failure_counts_attempts_and_logs_item_not_token(db, monkeypatch, caplog):
    from app.services.linked import delete as d
    _tombstone(db, item="item-x", token="tok-x")
    monkeypatch.setattr(d, "get_provider", lambda name: Recorder(PlaidError("INTERNAL_SERVER_ERROR", "x", 500)))
    with caplog.at_level("DEBUG"):
        assert d.retry_pending_removals(db) == 0
    row = _pending(db)[0]
    assert row.attempts == 2 and row.last_error_code == "INTERNAL_SERVER_ERROR"
    assert "item-x" in caplog.text and "tok-x" not in caplog.text


def test_retry_at_most_five_per_run(db, monkeypatch):
    from app.services.linked import delete as d
    for i in range(7):
        _tombstone(db, item=f"i{i}", token=f"t{i}")
    rec = Recorder()
    monkeypatch.setattr(d, "get_provider", lambda name: rec)
    assert d.retry_pending_removals(db) == 5
    assert len(rec.removed) == 5 and len(_pending(db)) == 2


def test_retry_gives_up_after_30_attempts_but_keeps_row(db, monkeypatch, caplog):
    from app.services.linked import delete as d
    _tombstone(db, item="stuck", attempts=29)
    _tombstone(db, item="dead", attempts=30)
    rec = Recorder(TimeoutError("x"))
    monkeypatch.setattr(d, "get_provider", lambda name: rec)
    with caplog.at_level("DEBUG"):
        d.retry_pending_removals(db)
    assert len(rec.removed) == 1  # the 30-attempt row is no longer tried
    assert "linked_pending_removal_gave_up item=stuck" in caplog.text
    assert {r.provider_item_id: r.attempts for r in _pending(db)} == {"stuck": 30, "dead": 30}
    d.retry_pending_removals(db)
    assert len(rec.removed) == 1


def test_retry_skips_snaptrade_while_off(db, monkeypatch):
    from app.config import settings
    from app.services.linked import delete as d
    monkeypatch.setattr(settings, "SNAPTRADE_ENABLED", False)
    _tombstone(db, item="st-auth", provider="snaptrade")
    monkeypatch.setattr(d, "get_provider", lambda name: pytest.fail("nothing may reach SnapTrade"))
    assert d.retry_pending_removals(db) == 0
    assert _pending(db)[0].attempts == 1


def test_sync_all_retries_pending_removals(db, monkeypatch):
    from app.config import settings
    from app.services.linked import delete as d
    from app.services.linked import sync as s
    monkeypatch.setattr(settings, "LINKED_ENABLED", True)
    monkeypatch.setattr(settings, "PLAID_CLIENT_ID", "client-id")
    monkeypatch.setattr(settings, "PLAID_SECRET", "secret")
    _tombstone(db)
    rec = Recorder()
    monkeypatch.setattr(d, "get_provider", lambda name: rec)
    s.sync_all(db)
    assert rec.removed == ["tok-9"] and _pending(db) == []


def test_retry_success_logs_tombstone_id_not_item(db, monkeypatch, caplog):
    from app.services.linked import delete as d
    row = _tombstone(db, item="item-secretish")
    row_id = row.id
    monkeypatch.setattr(d, "get_provider", lambda name: Recorder())
    with caplog.at_level("DEBUG"):
        assert d.retry_pending_removals(db) == 1
    assert "item-secretish" not in caplog.text
    assert row_id in caplog.text


def test_retry_prefers_fewest_attempts(db, monkeypatch):
    from datetime import timedelta
    from app.services.linked import delete as d
    from app.services.linked.models import LinkedPendingRemoval
    old = datetime(2026, 1, 1)
    for i in range(5):
        r = _tombstone(db, item=f"stuck{i}", attempts=20, token=f"bad{i}")
        r.created_at = old + timedelta(minutes=i)
    db.commit()
    newer = _tombstone(db, item="fresh", attempts=1, token="good")
    newer.created_at = old + timedelta(days=10)
    db.commit()
    tried = []

    class P:
        def remove(self, credential):
            tried.append(credential)
            if credential != "good":
                raise TimeoutError("still down")

    monkeypatch.setattr(d, "get_provider", lambda name: P())
    assert d.retry_pending_removals(db) == 1
    assert tried[0] == "good" and len(tried) == 5
    assert db.execute(select(LinkedPendingRemoval).where(LinkedPendingRemoval.provider_item_id == "fresh")).first() is None


def _placeholder(db, user_id=1):
    from app.services.linked.models import LinkedConnection
    c = LinkedConnection(user_id=user_id, provider="plaid", provider_item_id="pending:abc", credential_enc="",
                         institution_id="ins_p", status="pending")
    db.add(c)
    db.commit()
    return c


def test_placeholder_removed_without_provider_call_or_tombstone(db, monkeypatch):
    from app.services.linked import delete as d
    from app.services.linked.models import LinkedConnection
    _placeholder(db)
    _conn(db)
    rec = Recorder(TimeoutError("down"))
    monkeypatch.setattr(d, "get_provider", lambda name: rec)
    assert d.remove_all_for_user(db, 1) == 2
    assert _count(db, LinkedConnection) == 0
    assert rec.removed == ["tok-item-1"]  # only the real connection reached the provider
    assert [r.provider_item_id for r in _pending(db)] == ["item-1"]


def test_remove_connection_placeholder_records_nothing(db):
    from app.services.linked.delete import remove_connection
    c = _placeholder(db)
    rec = Recorder(TimeoutError("down"))
    assert remove_connection(db, c.id, 1, provider=rec) is True
    assert rec.removed == [] and _pending(db) == []


@pytest.mark.parametrize("item,cred", [("pending:x", "sealed"), ("item-1", ""), ("", "sealed")])
def test_record_pending_removal_refuses_placeholders(db, item, cred):
    from app.services.linked.delete import record_pending_removal
    record_pending_removal(db, "plaid", item, cred, "X")
    assert _pending(db) == []


def test_account_delete_scrubs_identifying_event_fields(db, monkeypatch):
    from sqlalchemy import select
    from app.models.user import User
    from app.services import account_delete_service as ads
    from app.services.linked import delete as d
    from app.services.linked.models import LinkedEvent
    _conn(db)
    db.add(LinkedEvent(event_type="connected", user_id=1, connection_id="conn-1", provider="plaid",
                       institution_name="Fidelity"))
    db.add(LinkedEvent(event_type="connected", user_id=2, connection_id="conn-2", provider="plaid",
                       institution_name="Schwab"))
    db.commit()
    monkeypatch.setattr(d, "get_provider", lambda name: Recorder())
    ads.delete_user_account(db, db.get(User, 1))
    rows = {e.connection_id: e for e in db.execute(select(LinkedEvent)).scalars()}
    assert "conn-1" not in rows and "conn-2" in rows and rows["conn-2"].institution_name == "Schwab"
    gone = [e for e in db.execute(select(LinkedEvent)).scalars() if e.connection_id is None]
    types = sorted(e.event_type for e in gone)
    assert "connected" in types  # the user's rows stay, with only type, provider and time
    assert all(e.institution_name is None for e in gone)
    assert all(e.provider == "plaid" for e in gone if e.event_type == "connected")
