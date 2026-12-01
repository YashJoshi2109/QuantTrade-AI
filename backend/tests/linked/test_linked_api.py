import hashlib
import json
import time
from datetime import date, datetime

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.services.linked import crypto
from app.services.linked.plaid_adapter import PlaidError

RAW_TOKEN = "access-sandbox-RAWSECRET"


class FakePlaid:
    name = "plaid"

    def __init__(self):
        self.exchanged = []
        self.link_calls = []
        self.removed = []
        self.exchange_error = None
        self.holdings_error = None
        self.institution = (None, None)  # what /item/get reports
        self.institution_error = None
        self.remove_error = None

    def create_link(self, user_id, *, broker, update_for=None):
        self.link_calls.append((user_id, broker.slug if broker else None, update_for))
        return {"link_token": "link-sandbox-abc"}

    def exchange(self, public_token):
        self.exchanged.append(public_token)
        if self.exchange_error:
            raise self.exchange_error
        return RAW_TOKEN, f"item-{len(self.exchanged)}"

    def fetch_holdings(self, credential):
        if self.holdings_error:
            raise self.holdings_error
        return [], []

    def fetch_transactions(self, credential, start, end):
        return []

    def remove(self, credential):
        self.removed.append(credential)
        if self.remove_error:
            raise self.remove_error

    def item_institution(self, access_token):
        if self.institution_error:
            raise self.institution_error
        return self.institution


@pytest.fixture
def env(monkeypatch):
    from cryptography.fernet import Fernet
    from app.api import linked as api
    from app.api.auth import create_access_token
    from app.config import settings
    from app.db.database import Base, get_db
    from app.models.user import User

    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "LINKED_ENABLED", True)
    monkeypatch.setattr(settings, "PLAID_CLIENT_ID", "client-id")
    monkeypatch.setattr(settings, "PLAID_SECRET", "secret")

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(eng, "connect")
    def _fk_on(dbapi_conn, _rec):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    import app.main  # noqa: F401  registers all tables
    Base.metadata.create_all(bind=eng)
    SL = sessionmaker(bind=eng)
    s = SL()
    for uid in (1, 2):
        s.add(User(id=uid, email=f"u{uid}@example.com", username=f"u{uid}", is_verified=True,
                   created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1)))
    s.commit()
    s.close()

    fake = FakePlaid()
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")

    def _db():
        d = SL()
        try:
            yield d
        finally:
            d.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[api.get_plaid_provider] = lambda: fake
    monkeypatch.setattr(api, "_session_factory", SL)
    api._local_hits.clear()

    c = TestClient(app)
    c.a = {"Authorization": f"Bearer {create_access_token(1)}"}
    c.b = {"Authorization": f"Bearer {create_access_token(2)}"}
    c.fake = fake
    c.SL = SL
    c.app_ = app
    c.api = api
    return c


def _consent(c, headers=None):
    r = c.post("/api/v1/linked/consent", json={"provider": "plaid", "copy_version": "2026-11-30"},
               headers=headers or c.a)
    assert r.status_code == 204, r.text


EXCH = {"public_token": "public-sandbox-x", "institution_id": "ins_12",
        "institution_name": "Fidelity", "broker_slug": "fidelity"}


def _exchange(c, headers=None, **over):
    return c.post("/api/v1/linked/plaid/exchange", json={**EXCH, **over}, headers=headers or c.a)


def _seed_conn(c, user_id=1, inst="ins_12", item="item-seed", slug="fidelity", status="active", name="Fidelity"):
    from app.services.linked.models import (
        LinkedAccount, LinkedConnection, LinkedHolding, LinkedTransaction,
    )
    s = c.SL()
    conn = LinkedConnection(user_id=user_id, provider="plaid", provider_item_id=item,
                            credential_enc=crypto.seal("tok-secret"), institution_id=inst,
                            institution_name=name, broker_slug=slug, status=status)
    conn.accounts.append(LinkedAccount(
        provider_account_id="acct-secret-1", name="Brokerage", type="investment", currency="USD",
        cash_value=100.0, total_value=1100.0,
        holdings=[
            LinkedHolding(symbol="AAPL", security_type="equity", quantity=5, market_value=1000.0),
            LinkedHolding(symbol="CUR:USD", security_type="cash", market_value=100.0),
        ],
        transactions=[LinkedTransaction(provider_txn_id="txn-secret", date=date.today(),
                                        type="buy", symbol="AAPL", amount=-1000.0)],
    ))
    s.add(conn)
    s.commit()
    cid = conn.id
    s.close()
    return cid


def _slot_used(c):
    from app.services.linked.models import ProviderSlot
    s = c.SL()
    row = s.get(ProviderSlot, "plaid")
    used = row.used if row else 0
    s.close()
    return used


# ---- consent / link -------------------------------------------------------

def test_link_requires_consent(env):
    r = env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a)
    assert r.status_code == 428
    assert r.json()["detail"]["code"] == "consent_required"


def test_consent_stores_hashed_ip(env):
    from app.config import settings
    from app.services.linked.models import LinkConsent
    _consent(env)
    s = env.SL()
    row = s.execute(select(LinkConsent)).scalar_one()
    assert row.user_id == 1 and row.copy_version == "2026-11-30"
    assert row.ip_hash == hashlib.sha256(("testclient" + settings.SECRET_KEY).encode()).hexdigest()
    s.close()


def test_link_returns_token(env):
    _consent(env)
    r = env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a)
    assert r.status_code == 200, r.text
    assert r.json() == {"provider": "plaid", "link_token": "link-sandbox-abc", "portal_url": None}


def test_link_unknown_broker_404(env):
    _consent(env)
    r = env.post("/api/v1/linked/link", json={"broker_slug": "nope"}, headers=env.a)
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "unknown_broker"


def test_link_duplicate_institution_409(env):
    _consent(env)
    _seed_conn(env)
    r = env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "already_linked"


def test_link_slots_full_409(env, monkeypatch):
    from app.config import settings
    _consent(env)
    monkeypatch.setattr(settings, "PLAID_ITEM_LIMIT", 0)
    r = env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "slots_full"


def test_link_snaptrade_route_needs_its_own_consent(env, monkeypatch):
    from app.config import settings
    _consent(env)  # a Plaid consent does not cover SnapTrade
    monkeypatch.setattr(settings, "SNAPTRADE_ENABLED", True)
    r = env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    assert r.status_code == 428
    assert r.json()["detail"]["code"] == "consent_required"


def test_link_snaptrade_route_routes_to_plaid_while_off(env):
    _consent(env)
    r = env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    assert r.status_code == 200 and r.json()["provider"] == "plaid"


def test_update_mode_skips_slot_and_duplicate_checks(env, monkeypatch):
    from app.config import settings
    _consent(env)
    cid = _seed_conn(env)
    monkeypatch.setattr(settings, "PLAID_ITEM_LIMIT", 0)
    r = env.post("/api/v1/linked/link", json={"broker_slug": "fidelity", "connection_id": cid},
                 headers=env.a)
    assert r.status_code == 200, r.text
    assert env.fake.link_calls[-1][2] is not None
    assert env.fake.link_calls[-1][2].id == cid


def test_update_mode_other_users_connection_404(env):
    _consent(env)
    cid = _seed_conn(env, user_id=2)
    r = env.post("/api/v1/linked/link", json={"broker_slug": "fidelity", "connection_id": cid},
                 headers=env.a)
    assert r.status_code == 404
    assert env.fake.link_calls == []


@pytest.mark.parametrize("slug", [None, "other", "nope"])
def test_update_mode_needs_no_known_broker_slug(env, slug):
    _consent(env)
    cid = _seed_conn(env, inst="ins_tartan", slug="other")
    body = {"connection_id": cid} if slug is None else {"broker_slug": slug, "connection_id": cid}
    r = env.post("/api/v1/linked/link", json=body, headers=env.a)
    assert r.status_code == 200, r.text
    assert env.fake.link_calls[-1][2].id == cid


def test_new_link_still_needs_known_broker(env):
    _consent(env)
    assert env.post("/api/v1/linked/link", json={}, headers=env.a).json()["detail"]["code"] == "unknown_broker"
    r = env.post("/api/v1/linked/link", json={"broker_slug": "other"}, headers=env.a)
    assert r.status_code == 404 and r.json()["detail"]["code"] == "unknown_broker"


# ---- brokers --------------------------------------------------------------

@pytest.mark.parametrize("inst,slug,linked", [
    ("ins_tartan", "fidelity", set()),        # legacy row: picked Fidelity, linked another bank
    ("ins_12", "other", {"fidelity"}),        # catalog institution id wins over the slug
    ("ins_vg", "vanguard", {"vanguard"}),     # broker without a catalog id matches by slug
    ("ins_tartan", "other", set()),           # "other" never marks a broker
])
def test_brokers_linked_by_institution(env, inst, slug, linked):
    _seed_conn(env, inst=inst, slug=slug)
    rows = env.get("/api/v1/linked/brokers", headers=env.a).json()
    assert {b["slug"] for b in rows if b["status"] == "linked"} == linked


def test_brokers_statuses(env, monkeypatch):
    from app.config import settings
    _seed_conn(env)
    r = env.get("/api/v1/linked/brokers", headers=env.a)
    assert r.status_code == 200
    by = {b["slug"]: b for b in r.json()}
    assert by["fidelity"]["status"] == "linked"
    assert by["schwab"]["status"] == "available" and by["schwab"]["provider"] == "plaid"
    monkeypatch.setattr(settings, "PLAID_ITEM_LIMIT", 0)
    by = {b["slug"]: b for b in env.get("/api/v1/linked/brokers", headers=env.a).json()}
    assert by["schwab"]["status"] == "waitlist" and by["schwab"]["provider"] is None
    assert by["fidelity"]["status"] == "linked"


# ---- exchange -------------------------------------------------------------

def test_exchange_requires_consent(env):
    r = _exchange(env)
    assert r.status_code == 428
    assert r.json()["detail"]["code"] == "consent_required"
    assert env.fake.exchanged == []


def test_exchange_unknown_broker_404(env):
    _consent(env)
    r = _exchange(env, broker_slug="nope")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "unknown_broker"
    assert env.fake.exchanged == []
    assert _slot_used(env) == 0


def test_exchange_reserves_slot_and_stores_sealed_token(env):
    from app.services.linked.models import LinkedConnection
    _consent(env)
    r = _exchange(env)
    assert r.status_code == 200, r.text
    assert set(r.json()) == {"connection_id"}
    assert RAW_TOKEN not in r.text
    assert _slot_used(env) == 1
    s = env.SL()
    conn = s.execute(select(LinkedConnection)).scalar_one()
    assert conn.credential_enc != RAW_TOKEN and RAW_TOKEN not in conn.credential_enc
    assert crypto.open_(conn.credential_enc) == RAW_TOKEN
    assert conn.provider_item_id == "item-1" and conn.user_id == 1
    assert conn.institution_id == "ins_12" and conn.broker_slug == "fidelity"
    s.close()


@pytest.mark.parametrize("inst,picked,stored", [
    ("ins_12", "fidelity", "fidelity"),
    ("ins_tartan", "fidelity", "other"),     # user chose another bank inside Plaid
    ("ins_54", "fidelity", "robinhood"),     # the institution decides, not the pick
])
def test_exchange_derives_broker_from_institution(env, inst, picked, stored):
    from app.services.linked.models import LinkedConnection
    _consent(env)
    r = _exchange(env, institution_id=inst, broker_slug=picked)
    assert r.status_code == 200, r.text
    s = env.SL()
    assert s.execute(select(LinkedConnection.broker_slug)).scalar_one() == stored
    s.close()


def test_duplicate_institution_409_and_exchange_not_called(env):
    _consent(env)
    _seed_conn(env)
    r = _exchange(env)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "already_linked"
    assert env.fake.exchanged == []
    assert _slot_used(env) == 0


def test_slots_full_at_exchange_409(env, monkeypatch):
    from app.config import settings
    _consent(env)
    monkeypatch.setattr(settings, "PLAID_ITEM_LIMIT", 0)
    r = _exchange(env)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "slots_full"
    assert env.fake.exchanged == []


def test_exchange_failure_spends_no_slot(env):
    _consent(env)
    env.fake.exchange_error = PlaidError("INVALID_PUBLIC_TOKEN", "bad token " + "public-sandbox-x", status=400)
    r = _exchange(env)
    assert r.status_code == 502
    assert r.json()["detail"]["code"] == "provider_error"
    assert "public-sandbox-x" not in r.text
    assert _slot_used(env) == 0


def test_exchange_commit_failure_keeps_slot_removes_item_no_token_logged(env, monkeypatch, caplog):
    from sqlalchemy.orm import Session
    _consent(env)
    real = Session.commit

    def boom(self):
        if any(type(o).__name__ == "LinkedConnection" for o in self.dirty):
            raise RuntimeError("db down " + RAW_TOKEN)
        return real(self)

    monkeypatch.setattr(Session, "commit", boom)
    with caplog.at_level("DEBUG"):
        r = _exchange(env)
    monkeypatch.setattr(Session, "commit", real)
    assert r.status_code == 500
    assert RAW_TOKEN not in r.text
    assert RAW_TOKEN not in caplog.text
    assert "linked_slot_spent_unbacked" in caplog.text
    assert _slot_used(env) == 1
    assert env.fake.removed == [RAW_TOKEN]
    assert _conn_rows(env) == []


def _conn_rows(c):
    from app.services.linked.models import LinkedConnection
    s = c.SL()
    rows = s.execute(select(LinkedConnection)).scalars().all()
    s.expunge_all()
    s.close()
    return rows


def test_exchange_persist_unique_violation_409_keeps_slot(env, monkeypatch):
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session
    _consent(env)
    real = Session.commit

    class Diag:
        constraint_name = "uq_linked_conn_user_provider_inst"

    class Orig(Exception):
        diag = Diag()

    def boom(self):
        if any(type(o).__name__ == "LinkedConnection" for o in self.dirty):
            raise IntegrityError("update", {}, Orig("dup"))
        return real(self)

    monkeypatch.setattr(Session, "commit", boom)
    r = _exchange(env)
    monkeypatch.setattr(Session, "commit", real)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "already_linked"
    assert _slot_used(env) == 1
    assert env.fake.removed == [RAW_TOKEN]


def test_orphan_remove_failure_logged(env, monkeypatch, caplog):
    from sqlalchemy.orm import Session
    _consent(env)
    real = Session.commit

    def boom(self):
        if any(type(o).__name__ == "LinkedConnection" for o in self.dirty):
            raise RuntimeError("db down")
        return real(self)

    def bad_remove(cred):
        raise TimeoutError("x")

    monkeypatch.setattr(env.fake, "remove", bad_remove)
    monkeypatch.setattr(Session, "commit", boom)
    with caplog.at_level("DEBUG"):
        r = _exchange(env)
    monkeypatch.setattr(Session, "commit", real)
    assert r.status_code == 500
    assert "linked_orphan_item_not_removed code=TimeoutError" in caplog.text
    assert RAW_TOKEN not in caplog.text


def test_concurrent_double_submit_exchanges_once(env):
    _consent(env)
    inner = {}
    real = env.fake.exchange

    def exchange_with_second_request(public_token):
        inner["r"] = _exchange(env)  # second submit while the first is in flight
        return real(public_token)

    env.fake.exchange = exchange_with_second_request
    r = _exchange(env)
    assert r.status_code == 200, r.text
    assert inner["r"].status_code == 409
    assert inner["r"].json()["detail"]["code"] == "already_linked"
    assert env.fake.exchanged == ["public-sandbox-x"]
    assert _slot_used(env) == 1


def test_placeholder_becomes_active_with_sealed_credential(env):
    _consent(env)
    seen = {}
    real = env.fake.exchange

    def spy(public_token):
        seen["rows"] = [(r.status, r.credential_enc, r.provider_item_id) for r in _conn_rows(env)]
        return real(public_token)

    env.fake.exchange = spy
    r = _exchange(env)
    assert seen["rows"][0][0] == "pending" and seen["rows"][0][1] == ""
    assert seen["rows"][0][2].startswith("pending:")
    rows = _conn_rows(env)
    assert len(rows) == 1 and rows[0].id == r.json()["connection_id"]
    assert rows[0].status == "active" and rows[0].provider_item_id == "item-1"
    assert crypto.open_(rows[0].credential_enc) == RAW_TOKEN


def test_pending_rows_invisible_and_not_addressable(env):
    from app.services.linked.models import LinkedConnection
    s = env.SL()
    s.add(LinkedConnection(id="pend-1", user_id=1, provider="plaid", provider_item_id="pending:x",
                           credential_enc="", institution_id="ins_12", broker_slug="fidelity",
                           status="pending"))
    s.commit()
    s.close()
    assert env.get("/api/v1/linked/connections", headers=env.a).json() == []
    by = {b["slug"]: b for b in env.get("/api/v1/linked/brokers", headers=env.a).json()}
    assert by["fidelity"]["status"] == "available"
    assert env.post("/api/v1/linked/connections/pend-1/sync", headers=env.a).status_code == 404
    assert env.delete("/api/v1/linked/connections/pend-1", headers=env.a).status_code == 404
    _consent(env)
    r = env.post("/api/v1/linked/link", json={"broker_slug": "fidelity", "connection_id": "pend-1"},
                 headers=env.a)
    assert r.status_code == 404
    assert env.get("/api/v1/linked/holdings", headers=env.a).json()["accounts"] == []
    r = _exchange(env)  # a young marker blocks a new exchange
    assert r.status_code == 409
    assert "in progress" in r.json()["detail"]["message"]
    assert env.fake.exchanged == []
    assert _slot_used(env) == 0


def test_stale_pending_placeholder_cleaned_and_link_proceeds(env):
    from datetime import timedelta
    from app.services.linked.models import LinkedConnection
    _consent(env)
    s = env.SL()
    s.add(LinkedConnection(id="stale-1", user_id=1, provider="plaid", provider_item_id="pending:old",
                           credential_enc="", institution_id="ins_12", broker_slug="fidelity",
                           status="pending", created_at=datetime.utcnow() - timedelta(minutes=11)))
    s.commit()
    s.close()
    r = _exchange(env)
    assert r.status_code == 200, r.text
    rows = _conn_rows(env)
    assert [x.status for x in rows] == ["active"] and rows[0].id != "stale-1"


def test_exchange_plaid_rejection_refunds_slot_and_drops_placeholder(env):
    _consent(env)
    assert _exchange(env).status_code == 200
    assert _slot_used(env) == 1
    env.fake.exchange_error = PlaidError("INVALID_PUBLIC_TOKEN", "bad", status=400)
    r = _exchange(env, institution_id="ins_11", broker_slug="schwab")
    assert r.status_code == 502
    assert r.json()["detail"]["code"] == "provider_error"
    assert _slot_used(env) == 1
    assert [x.institution_id for x in _conn_rows(env)] == ["ins_12"]


def test_exchange_non_definitive_plaid_error_keeps_slot(env):
    _consent(env)
    env.fake.exchange_error = PlaidError("PLAID_ERROR", "Plaid request failed", status=502)
    r = _exchange(env)
    assert r.status_code == 502
    assert _slot_used(env) == 1
    assert _conn_rows(env) == []


def test_exchange_transport_error_keeps_slot(env):
    _consent(env)
    env.fake.exchange_error = TimeoutError("read timed out")
    r = _exchange(env)
    assert r.status_code == 502
    assert r.json()["detail"]["code"] == "provider_error"
    assert _slot_used(env) == 1
    assert _conn_rows(env) == []


def test_exchange_duplicate_appearing_under_slot_lock_409(env, monkeypatch):
    _consent(env)
    real_reserve = env.api.reserve_slot

    def reserve_then_dup(db, provider):
        from app.services.linked.models import LinkedConnection
        real_reserve(db, provider)
        # concurrent request's row becomes visible once we hold the slot lock
        db.add(LinkedConnection(user_id=1, provider="plaid", provider_item_id="item-race",
                                credential_enc=crypto.seal("t"), institution_id="ins_12"))
        db.flush()

    monkeypatch.setattr(env.api, "reserve_slot", reserve_then_dup)
    r = _exchange(env)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "already_linked"
    assert env.fake.exchanged == []
    assert _slot_used(env) == 0


def test_exchange_reservation_committed_before_exchange(env):
    _consent(env)
    seen = {}
    real = env.fake.exchange

    def spy(public_token):
        seen["used"] = _slot_used(env)  # read through a separate session
        return real(public_token)

    env.fake.exchange = spy
    assert _exchange(env).status_code == 200
    assert seen["used"] == 1


def test_webhook_buckets_and_ip_hash_use_forwarded_client(env, keypair):
    from app.config import settings
    from app.services.linked.models import LinkConsent
    _, jwk = keypair
    env.app_.dependency_overrides[env.api.get_webhook_key_lookup] = lambda: (lambda kid: jwk)
    inner = env.app_

    async def from_loopback(scope, receive, send):  # peer is a trusted proxy
        if scope["type"] == "http":
            scope = {**scope, "client": ("127.0.0.1", 5000)}
        await inner(scope, receive, send)

    proxy = TestClient(from_loopback)
    h = {"Plaid-Verification": "junk"}
    for _ in range(60):
        r = proxy.post("/api/v1/linked/plaid/webhook", content=b"{}",
                       headers={**h, "X-Forwarded-For": "203.0.113.7"})
        assert r.status_code == 401
    assert proxy.post("/api/v1/linked/plaid/webhook", content=b"{}",
                      headers={**h, "X-Forwarded-For": "203.0.113.7"}).status_code == 429
    assert proxy.post("/api/v1/linked/plaid/webhook", content=b"{}",
                      headers={**h, "X-Forwarded-For": "198.51.100.9"}).status_code == 401

    hashes = []
    for xff in ("203.0.113.7", "198.51.100.9"):
        r = proxy.post("/api/v1/linked/consent", json={"provider": "plaid", "copy_version": "2026-11-30"},
                       headers={**env.a, "X-Forwarded-For": xff})
        assert r.status_code == 204
        s = env.SL()
        hashes.append(s.execute(select(LinkConsent.ip_hash)).scalar_one())  # one upserted row
        s.close()
    assert len(set(hashes)) == 2
    assert hashes[0] == hashlib.sha256(("203.0.113.7" + settings.SECRET_KEY).encode()).hexdigest()


def test_exchange_first_use_race_returns_retry(env, monkeypatch):
    from sqlalchemy.exc import IntegrityError
    _consent(env)

    def racing(db, provider):
        raise IntegrityError("insert", {}, Exception("dup"))

    monkeypatch.setattr(env.api, "reserve_slot", racing)
    r = _exchange(env)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "slots_full_retry"
    assert env.fake.exchanged == []


# ---- connections / sync / delete -----------------------------------------

def test_connections_listing_has_no_credentials(env):
    _seed_conn(env)
    _seed_conn(env, user_id=2, inst="ins_11", item="item-other", slug="schwab")
    r = env.get("/api/v1/linked/connections", headers=env.a)
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 1
    assert set(rows[0]) == {"id", "provider", "broker_slug", "institution_name", "status",
                            "last_synced_at", "history_ready"}


def test_other_user_cannot_delete(env):
    cid = _seed_conn(env, user_id=1)
    r = env.delete(f"/api/v1/linked/connections/{cid}", headers=env.b)
    assert r.status_code == 404
    assert len(env.get("/api/v1/linked/connections", headers=env.a).json()) == 1


def test_owner_delete_204(env):
    cid = _seed_conn(env)
    r = env.delete(f"/api/v1/linked/connections/{cid}", headers=env.a)
    assert r.status_code == 204
    assert env.get("/api/v1/linked/connections", headers=env.a).json() == []
    assert env.fake.removed == ["tok-secret"]


def test_sync_rate_limited(env):
    cid = _seed_conn(env)
    r1 = env.post(f"/api/v1/linked/connections/{cid}/sync", headers=env.a)
    assert r1.status_code == 200, r1.text
    assert set(r1.json()) == {"holdings", "transactions", "status"}
    r2 = env.post(f"/api/v1/linked/connections/{cid}/sync", headers=env.a)
    assert r2.status_code == 429
    assert r2.json()["detail"]["code"] == "rate_limited"


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock(env, monkeypatch):
    c = Clock()
    monkeypatch.setattr(env.api, "_now", c)
    return c


class FakeRedis:
    """Enough of redis.asyncio for the limiter, with expiry on an injected clock."""

    def __init__(self, clock, fail_expire=False):
        self.clock, self.fail_expire = clock, fail_expire
        self.data = {}  # key -> [value, expires_at or None]
        self.calls = []

    def _live(self, key):
        item = self.data.get(key)
        if item and item[1] is not None and item[1] <= self.clock():
            del self.data[key]
            return None
        return item

    async def set(self, key, val, nx=False, ex=None):
        self.calls.append(("set", key, nx, ex))
        if nx and self._live(key):
            return None
        self.data[key] = [val, self.clock() + ex if ex else None]
        return True

    async def ttl(self, key):
        item = self._live(key)
        if item is None:
            return -2
        return -1 if item[1] is None else int(item[1] - self.clock())

    async def expire(self, key, seconds):
        self.calls.append(("expire", key, seconds))
        if self.fail_expire:
            raise ConnectionError("expire failed")
        item = self._live(key)
        if item:
            item[1] = self.clock() + seconds
        return bool(item)

    async def incr(self, key):
        item = self._live(key)
        if item is None:
            item = self.data[key] = [0, None]
        item[0] = int(item[0]) + 1
        return item[0]

    def pipeline(self, transaction=True):
        redis, ops = self, []

        class Pipe:
            def set(self, *a, **k):
                ops.append(("set", a, k))
                return self

            def incr(self, *a, **k):
                ops.append(("incr", a, k))
                return self

            async def execute(self):
                return [await getattr(redis, name)(*a, **k) for name, a, k in ops]

        return Pipe()


def test_failed_sync_keeps_short_cooldown(env, clock):
    cid = _seed_conn(env)
    url = f"/api/v1/linked/connections/{cid}/sync"
    env.fake.holdings_error = PlaidError("ITEM_LOGIN_REQUIRED", "login", 400)
    r1 = env.post(url, headers=env.a)
    assert r1.status_code == 200 and r1.json()["status"] == "login_required"
    env.fake.holdings_error = None
    assert env.post(url, headers=env.a).status_code == 429  # never released
    clock.t += 59
    assert env.post(url, headers=env.a).status_code == 429
    clock.t += 2
    r2 = env.post(url, headers=env.a)
    assert r2.status_code == 200 and r2.json()["status"] == "active"
    clock.t += 599
    assert env.post(url, headers=env.a).status_code == 429  # success keeps 600 s


def test_sync_exception_keeps_short_cooldown(env, clock, monkeypatch):
    cid = _seed_conn(env)
    url = f"/api/v1/linked/connections/{cid}/sync"

    def boom(*a, **k):
        raise RuntimeError("boom")

    # A context, not monkeypatch.undo(): undo would also revert the fixture's settings
    # patches (LINKED_ENABLED, keys), making every route 404.
    with monkeypatch.context() as m:
        m.setattr(env.api, "sync_connection", boom)
        with pytest.raises(RuntimeError):
            env.post(url, headers=env.a)
    monkeypatch.setattr(env.api, "_now", clock)
    assert env.post(url, headers=env.a).status_code == 429
    clock.t += 61
    assert env.post(url, headers=env.a).status_code == 200


def test_update_mode_link_shortens_sync_cooldown(env, clock):
    _consent(env)
    cid = _seed_conn(env)
    url = f"/api/v1/linked/connections/{cid}/sync"
    assert env.post(url, headers=env.a).status_code == 200
    assert env.post(url, headers=env.a).status_code == 429
    assert env.post("/api/v1/linked/link", json={"connection_id": cid}, headers=env.a).status_code == 200
    assert env.post(url, headers=env.a).status_code == 429  # shortened, not cleared
    clock.t += 31
    assert env.post(url, headers=env.a).status_code == 200


def test_update_mode_link_never_lengthens_or_creates_cooldown(env, clock):
    _consent(env)
    cid = _seed_conn(env)
    url = f"/api/v1/linked/connections/{cid}/sync"
    assert env.post("/api/v1/linked/link", json={"connection_id": cid}, headers=env.a).status_code == 200
    assert env.post(url, headers=env.a).status_code == 200  # no cooldown was created
    env.fake.holdings_error = PlaidError("ITEM_LOGIN_REQUIRED", "login", 400)
    clock.t += 601
    assert env.post(url, headers=env.a).json()["status"] == "login_required"  # 60 s cooldown
    clock.t += 50
    assert env.post("/api/v1/linked/link", json={"connection_id": cid}, headers=env.a).status_code == 200
    assert env.post(url, headers=env.a).status_code == 429
    clock.t += 11
    assert env.post(url, headers=env.a).status_code == 200  # 60 s, not stretched to 30 more


def test_update_mode_link_shortens_redis_cooldown(env, clock):
    r = FakeRedis(clock)
    env.app_.state.redis = r
    _consent(env)
    cid = _seed_conn(env)
    url = f"/api/v1/linked/connections/{cid}/sync"
    assert env.post(url, headers=env.a).status_code == 200
    assert env.post("/api/v1/linked/link", json={"connection_id": cid}, headers=env.a).status_code == 200
    assert ("expire", f"linked:sync:{cid}", 30) in r.calls
    assert env.post(url, headers=env.a).status_code == 429
    clock.t += 31
    assert env.post(url, headers=env.a).status_code == 200


def test_failed_sync_sets_redis_short_cooldown(env, clock):
    r = FakeRedis(clock)
    env.app_.state.redis = r
    cid = _seed_conn(env)
    env.fake.holdings_error = PlaidError("ITEM_LOGIN_REQUIRED", "login", 400)
    env.post(f"/api/v1/linked/connections/{cid}/sync", headers=env.a)
    assert ("set", f"linked:sync:{cid}", False, 60) in r.calls
    assert env.post(f"/api/v1/linked/connections/{cid}/sync", headers=env.a).status_code == 429


def test_update_mode_link_limited_per_connection(env):
    _consent(env)
    cid = _seed_conn(env)
    other = _seed_conn(env, inst="ins_11", item="item-2", slug="schwab")
    codes = [env.post("/api/v1/linked/link", json={"connection_id": cid}, headers=env.a).status_code
             for _ in range(7)]
    assert codes == [200] * 6 + [429]
    assert env.post("/api/v1/linked/link", json={"connection_id": other}, headers=env.a).status_code == 200


def test_webhook_limiter_atomic_when_expire_fails(env, keypair, clock):
    _, jwk = keypair
    env.app_.dependency_overrides[env.api.get_webhook_key_lookup] = lambda: (lambda kid: jwk)
    r = FakeRedis(clock, fail_expire=True)
    env.app_.state.redis = r
    codes = [env.post("/api/v1/linked/plaid/webhook", content=b"{}",
                      headers={"Plaid-Verification": "junk"}).status_code for _ in range(61)]
    assert codes[:60] == [401] * 60 and codes[60] == 429
    key = "linked:wh:testclient"
    assert r.data[key][1] is not None  # the counter carries a TTL; it cannot stick
    assert not any(c[0] == "expire" for c in r.calls)
    clock.t += 61
    assert env.post("/api/v1/linked/plaid/webhook", content=b"{}",
                    headers={"Plaid-Verification": "junk"}).status_code == 401


def test_sync_other_users_connection_404(env):
    cid = _seed_conn(env, user_id=1)
    assert env.post(f"/api/v1/linked/connections/{cid}/sync", headers=env.b).status_code == 404


def test_sync_uses_redis_when_present(env):
    class R:
        def __init__(self):
            self.calls = []
            self.seen = set()

        async def set(self, key, val, nx=False, ex=None):
            self.calls.append((key, nx, ex))
            if key in self.seen:
                return None
            self.seen.add(key)
            return True

    r = R()
    env.app_.state.redis = r
    cid = _seed_conn(env)
    assert env.post(f"/api/v1/linked/connections/{cid}/sync", headers=env.a).status_code == 200
    assert env.post(f"/api/v1/linked/connections/{cid}/sync", headers=env.a).status_code == 429
    assert r.calls[0] == (f"linked:sync:{cid}", True, 600)


# ---- holdings / transactions ---------------------------------------------

def test_holdings_response_has_no_credentials(env):
    _seed_conn(env)
    _seed_conn(env, user_id=2, inst="ins_11", item="item-other", slug="schwab")
    r = env.get("/api/v1/linked/holdings", headers=env.a)
    assert r.status_code == 200
    body = r.json()
    text = r.text.lower()
    for bad in ("access", "secret", "item_id", "credential", "provider_account_id", "user_id", "token"):
        assert bad not in text, bad
    assert len(body["accounts"]) == 1 and len(body["holdings"]) == 2
    assert body["totals"]["market_value"] == pytest.approx(1100.0)
    assert body["totals"]["cash_value"] == pytest.approx(100.0)
    assert body["totals"]["by_type"] == {"equity": 1000.0, "cash": 100.0}


def test_holdings_carry_institution_name(env):
    _seed_conn(env)
    _seed_conn(env, inst="ins_tartan", item="item-2", slug="other", name="Tartan Bank")
    r = env.get("/api/v1/linked/holdings", headers=env.a)
    names = sorted(h["institution_name"] for h in r.json()["holdings"] if h["symbol"] == "AAPL")
    assert names == ["Fidelity", "Tartan Bank"]
    assert "ins_" not in r.text and "item-" not in r.text


def test_transactions_clamped_and_clean(env):
    _seed_conn(env)
    r = env.get("/api/v1/linked/transactions?days=99999", headers=env.a)
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 1
    assert "txn-secret" not in r.text and "provider_txn_id" not in r.text
    assert env.get("/api/v1/linked/transactions?days=0", headers=env.a).status_code == 200


# ---- flag / auth ----------------------------------------------------------

def test_disabled_flag_404(env, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "LINKED_ENABLED", False)
    assert env.get("/api/v1/linked/brokers", headers=env.a).status_code == 404
    assert env.get("/api/v1/linked/holdings", headers=env.a).status_code == 404
    assert env.post("/api/v1/linked/plaid/webhook", content=b"{}").status_code == 404


@pytest.mark.parametrize("name,value", [
    ("LINKED_TOKEN_KEYS", ""), ("LINKED_TOKEN_KEYS", "not-a-key"), ("PLAID_CLIENT_ID", ""), ("PLAID_SECRET", ""),
])
def test_not_ready_404_and_never_exchanges(env, monkeypatch, name, value):
    from app.config import settings
    _consent(env)
    monkeypatch.setattr(settings, name, value)
    r = env.get("/api/v1/linked/brokers", headers=env.a)
    assert r.status_code == 404 and r.json()["detail"] == "Not found"
    assert _exchange(env).status_code == 404
    assert env.fake.exchanged == []


def test_ready_brokers_200(env):
    assert env.get("/api/v1/linked/brokers", headers=env.a).status_code == 200


def test_requires_auth(env):
    assert env.get("/api/v1/linked/brokers").status_code in (401, 403)


# ---- webhook --------------------------------------------------------------

def _b64(n):
    import base64
    return base64.urlsafe_b64encode(n.to_bytes(32, "big")).rstrip(b"=").decode()


@pytest.fixture
def keypair():
    priv = ec.generate_private_key(ec.SECP256R1())
    nums = priv.public_key().public_numbers()
    pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()
    jwk = {"kty": "EC", "crv": "P-256", "x": _b64(nums.x), "y": _b64(nums.y),
           "alg": "ES256", "use": "sig", "kid": "k1", "created_at": 1, "expired_at": None}
    return pem, jwk


def _signed(pem, body):
    return jwt.encode({"iat": int(time.time()), "request_body_sha256": hashlib.sha256(body).hexdigest()},
                      pem, algorithm="ES256", headers={"kid": "k1"})


def test_webhook_bad_signature_401(env, keypair):
    _, jwk = keypair
    env.app_.dependency_overrides[env.api.get_webhook_key_lookup] = lambda: (lambda kid: jwk)
    r = env.post("/api/v1/linked/plaid/webhook", content=b"{}", headers={"Plaid-Verification": "junk"})
    assert r.status_code == 401
    assert r.json() == {"detail": {"code": "unauthorized", "message": "Webhook could not be verified."}}
    assert env.post("/api/v1/linked/plaid/webhook", content=b"{}").status_code == 401


def test_webhook_valid_signature_runs_handler_on_raw_bytes(env, keypair, monkeypatch):
    pem, jwk = keypair
    env.app_.dependency_overrides[env.api.get_webhook_key_lookup] = lambda: (lambda kid: jwk)
    seen = {}

    def fake_handle(db, payload):
        seen["payload"] = payload
        return "ignored"

    monkeypatch.setattr(env.api, "handle_plaid_event", fake_handle)
    body = b'{ "webhook_type" :"ITEM",  "item_id":"i-1" }'  # odd spacing: must not be re-serialised
    r = env.post("/api/v1/linked/plaid/webhook", content=body,
                 headers={"Plaid-Verification": _signed(pem, body)})
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    assert seen["payload"] == json.loads(body)


def test_webhook_handler_error_returns_500(env, keypair, monkeypatch):
    pem, jwk = keypair
    env.app_.dependency_overrides[env.api.get_webhook_key_lookup] = lambda: (lambda kid: jwk)

    def boom(db, payload):
        raise RuntimeError("boom")

    monkeypatch.setattr(env.api, "handle_plaid_event", boom)
    body = b'{"item_id":"i-1"}'
    r = env.post("/api/v1/linked/plaid/webhook", content=body,
                 headers={"Plaid-Verification": _signed(pem, body)})
    assert r.status_code == 500


def test_webhook_per_ip_rate_limit_429(env, keypair):
    _, jwk = keypair
    env.app_.dependency_overrides[env.api.get_webhook_key_lookup] = lambda: (lambda kid: jwk)
    codes = [env.post("/api/v1/linked/plaid/webhook", content=b"{}",
                      headers={"Plaid-Verification": "junk"}).status_code for _ in range(61)]
    assert codes[:60] == [401] * 60
    assert codes[60] == 429
