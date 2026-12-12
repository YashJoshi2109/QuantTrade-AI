import hashlib
import json
import time
from datetime import datetime

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from jose import jwt
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.services.linked import crypto
from app.services.linked.plaid_webhook import (
    PlaidKeyCache,
    WebhookAuthError,
    handle_plaid_event,
    verify_plaid_webhook,
)

NOW = 1_800_000_000.0
BODY = b'{"webhook_type":"HOLDINGS","webhook_code":"DEFAULT_UPDATE","item_id":"item-1"}'


def _b64(n: int) -> str:
    import base64
    return base64.urlsafe_b64encode(n.to_bytes(32, "big")).rstrip(b"=").decode()


@pytest.fixture(scope="module")
def keypair():
    from cryptography.hazmat.primitives import serialization
    priv = ec.generate_private_key(ec.SECP256R1())
    nums = priv.public_key().public_numbers()
    pem = priv.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    jwk = {"kty": "EC", "crv": "P-256", "x": _b64(nums.x), "y": _b64(nums.y),
           "alg": "ES256", "use": "sig", "kid": "k1", "created_at": 1, "expired_at": None}
    return pem, jwk


def _sign(pem, body=BODY, iat=NOW, kid="k1", claims=None):
    c = {"iat": int(iat), "request_body_sha256": hashlib.sha256(body).hexdigest()}
    if claims is not None:
        c = claims
    return jwt.encode(c, pem, algorithm="ES256", headers={"kid": kid})


def _lookup(jwk):
    return lambda kid: jwk


def test_valid_signature_passes(keypair):
    pem, jwk = keypair
    verify_plaid_webhook(BODY, _sign(pem), key_lookup=_lookup(jwk), now=NOW)


def test_wrong_alg_rejected(keypair):
    _, jwk = keypair
    tok = jwt.encode({"iat": int(NOW), "request_body_sha256": hashlib.sha256(BODY).hexdigest()},
                     "secret", algorithm="HS256", headers={"kid": "k1"})
    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(BODY, tok, key_lookup=_lookup(jwk), now=NOW)


def test_stale_iat_rejected(keypair):
    pem, jwk = keypair
    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(BODY, _sign(pem), key_lookup=_lookup(jwk), now=NOW + 301)


def test_iat_300_boundary_ok(keypair):
    pem, jwk = keypair
    verify_plaid_webhook(BODY, _sign(pem), key_lookup=_lookup(jwk), now=NOW + 300)


def test_future_iat_rejected(keypair):
    pem, jwk = keypair
    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(BODY, _sign(pem, iat=NOW + 301), key_lookup=_lookup(jwk), now=NOW)


def test_missing_iat_rejected(keypair):
    pem, jwk = keypair
    tok = _sign(pem, claims={"request_body_sha256": hashlib.sha256(BODY).hexdigest()})
    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(BODY, tok, key_lookup=_lookup(jwk), now=NOW)


def test_body_hash_mismatch_rejected(keypair):
    pem, jwk = keypair
    tampered = BODY[:-1] + b" "
    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(tampered, _sign(pem), key_lookup=_lookup(jwk), now=NOW)


def test_missing_hash_claim_rejected(keypair):
    pem, jwk = keypair
    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(BODY, _sign(pem, claims={"iat": int(NOW)}), key_lookup=_lookup(jwk), now=NOW)


@pytest.mark.parametrize("header", [None, "", "not-a-jwt", "a.b.c"])
def test_missing_or_malformed_header_rejected(keypair, header):
    _, jwk = keypair
    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(BODY, header, key_lookup=_lookup(jwk), now=NOW)


def test_missing_kid_rejected(keypair):
    pem, jwk = keypair
    tok = jwt.encode({"iat": int(NOW), "request_body_sha256": hashlib.sha256(BODY).hexdigest()},
                     pem, algorithm="ES256")
    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(BODY, tok, key_lookup=_lookup(jwk), now=NOW)


def test_key_lookup_failure_rejected(keypair):
    pem, _ = keypair

    def boom(kid):
        raise RuntimeError("plaid down")

    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(BODY, _sign(pem), key_lookup=boom, now=NOW)


def test_expired_key_rejected(keypair):
    pem, jwk = keypair
    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(BODY, _sign(pem), key_lookup=_lookup({**jwk, "expired_at": 1700000000}), now=NOW)


def test_wrong_key_signature_rejected(keypair):
    pem, jwk = keypair
    other = ec.generate_private_key(ec.SECP256R1()).public_key().public_numbers()
    bad = {**jwk, "x": _b64(other.x), "y": _b64(other.y)}
    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(BODY, _sign(pem), key_lookup=_lookup(bad), now=NOW)


def test_key_cached_by_kid(keypair):
    pem, jwk = keypair
    calls = []

    def fetch(kid):
        calls.append(kid)
        return jwk

    cache = PlaidKeyCache(fetch)
    for _ in range(2):
        verify_plaid_webhook(BODY, _sign(pem), key_lookup=cache.get, now=NOW)
    assert calls == ["k1"]


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_key_failure_negative_cached_for_60s(keypair):
    _, jwk = keypair
    state = {"n": 0}
    clock = Clock()

    def fetch(kid):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("transient")
        return jwk

    cache = PlaidKeyCache(fetch, clock=clock)
    with pytest.raises(RuntimeError):
        cache.get("k1")
    clock.t += 59
    with pytest.raises(WebhookAuthError):
        cache.get("k1")
    assert state["n"] == 1  # refused without calling Plaid
    clock.t += 2
    assert cache.get("k1") == jwk
    assert state["n"] == 2


@pytest.mark.parametrize("kid", ["", "a" * 65, "k 1", "k/1", "../x", "k1\n", None, 5])
def test_bad_kid_rejected_before_lookup(keypair, kid):
    calls = []
    cache = PlaidKeyCache(lambda k: calls.append(k) or {}, clock=Clock())
    with pytest.raises(WebhookAuthError):
        cache.get(kid)
    assert calls == []


@pytest.mark.parametrize("kid", ["a" * 65, "k 1", "k/1"])
def test_bad_kid_in_header_rejected_before_lookup(keypair, kid):
    pem, jwk = keypair
    calls = []
    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(BODY, _sign(pem, kid=kid), key_lookup=lambda k: calls.append(k) or jwk, now=NOW)
    assert calls == []


def test_good_kid_shapes_accepted(keypair):
    cache = PlaidKeyCache(lambda k: {"expired_at": None}, clock=Clock())
    for kid in ("k1", "a" * 64, "6c5516e1-92dc-479e-a8ff-5a51992e0001", "A.b_c-9"):
        assert cache.get(kid) == {"expired_at": None}


def test_uncached_fetches_share_a_global_bucket():
    clock = Clock()
    calls = []
    cache = PlaidKeyCache(lambda k: calls.append(k) or {"expired_at": None}, clock=clock)
    for i in range(8):  # unknown kids may spend 8 of the 10 tokens
        cache.get(f"kid{i}")
    with pytest.raises(WebhookAuthError):
        cache.get("kid8")
    assert len(calls) == 8
    assert cache.get("kid3") == {"expired_at": None}  # cached keys are not limited
    clock.t += 6  # one token refills every 6 s
    cache.get("kid8")
    assert len(calls) == 9
    with pytest.raises(WebhookAuthError):
        cache.get("kid9")


def test_failed_fetches_spend_bucket_tokens():
    clock = Clock()
    calls = []

    def fetch(kid):
        calls.append(kid)
        raise RuntimeError("no such key")

    cache = PlaidKeyCache(fetch, clock=clock)
    for i in range(8):
        with pytest.raises(RuntimeError):
            cache.get(f"forged{i}")
    with pytest.raises(WebhookAuthError):
        cache.get("forged8")
    assert len(calls) == 8


def test_cached_key_refetched_after_24h_and_dropped_when_expired():
    clock = Clock()
    answers = [{"kid": "k1", "expired_at": None}, {"kid": "k1", "expired_at": 1700000000},
               {"kid": "k1", "expired_at": 1700000000}]
    calls = []

    def fetch(kid):
        calls.append(kid)
        return answers[len(calls) - 1]

    cache = PlaidKeyCache(fetch, clock=clock)
    assert cache.get("k1")["expired_at"] is None
    clock.t += 24 * 3600 - 1
    assert cache.get("k1")["expired_at"] is None
    assert len(calls) == 1
    clock.t += 2
    assert cache.get("k1")["expired_at"] == 1700000000  # refetched, now expired
    assert cache.get("k1")["expired_at"] == 1700000000  # not served from cache
    assert len(calls) == 3


@pytest.mark.parametrize("iat", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_iat_rejected(keypair, iat):
    from app.services.linked import plaid_webhook as pw
    _, jwk = keypair
    orig = pw.jwt.decode
    try:
        pw.jwt.decode = lambda *a, **k: {"iat": iat, "request_body_sha256": hashlib.sha256(BODY).hexdigest()}
        with pytest.raises(WebhookAuthError):
            verify_plaid_webhook(BODY, _sign(keypair[0]), key_lookup=_lookup(jwk), now=NOW)
    finally:
        pw.jwt.decode = orig


def test_default_key_lookup_is_callable():
    from app.services.linked.plaid_webhook import default_key_lookup
    assert callable(default_key_lookup())


# ---- event handling ----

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


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    from cryptography.fernet import Fernet
    from app.config import settings
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", Fernet.generate_key().decode())


def _conn(db, **kw):
    from app.services.linked.models import LinkedConnection
    base = dict(user_id=1, provider="plaid", provider_item_id="item-1",
                credential_enc=crypto.seal("access-secret"), institution_id="ins_1")
    base.update(kw)
    c = LinkedConnection(**base)
    db.add(c)
    db.commit()
    return c


class SyncSpy:
    def __init__(self):
        self.calls = []

    def __call__(self, db, connection_id, **kw):
        self.calls.append(connection_id)


def _ev(t, c, **extra):
    return {"webhook_type": t, "webhook_code": c, "item_id": "item-1", **extra}


def test_default_update_syncs(db):
    c = _conn(db)
    spy = SyncSpy()
    assert handle_plaid_event(db, _ev("HOLDINGS", "DEFAULT_UPDATE"), sync=spy) == "synced"
    assert spy.calls == [c.id]


def test_historical_update_marks_ready(db):
    c = _conn(db)
    spy = SyncSpy()
    assert handle_plaid_event(db, _ev("INVESTMENTS_TRANSACTIONS", "HISTORICAL_UPDATE"), sync=spy) == "history_ready"
    db.refresh(c)
    assert c.history_ready is True
    assert spy.calls == [c.id]
    handle_plaid_event(db, _ev("INVESTMENTS_TRANSACTIONS", "HISTORICAL_UPDATE"), sync=spy)
    db.refresh(c)
    assert c.history_ready is True


def test_login_required(db):
    c = _conn(db)
    ev = _ev("ITEM", "ERROR", error={"error_code": "ITEM_LOGIN_REQUIRED"})
    assert handle_plaid_event(db, ev, sync=SyncSpy()) == "login_required"
    db.refresh(c)
    assert (c.status, c.last_error_code) == ("login_required", "ITEM_LOGIN_REQUIRED")


def test_other_item_error(db):
    c = _conn(db)
    ev = _ev("ITEM", "ERROR", error={"error_code": "INTERNAL_SERVER_ERROR"})
    assert handle_plaid_event(db, ev, sync=SyncSpy()) == "error"
    db.refresh(c)
    assert (c.status, c.last_error_code) == ("error", "INTERNAL_SERVER_ERROR")


def test_item_error_without_error_object(db):
    c = _conn(db)
    assert handle_plaid_event(db, _ev("ITEM", "ERROR"), sync=SyncSpy()) == "error"
    db.refresh(c)
    assert c.status == "error"


def test_pending_disconnect(db):
    c = _conn(db)
    assert handle_plaid_event(db, _ev("ITEM", "PENDING_DISCONNECT"), sync=SyncSpy()) == "pending_disconnect"
    db.refresh(c)
    assert c.status == "pending_disconnect"


def test_login_repaired_clears_error(db):
    c = _conn(db, status="login_required", last_error_code="ITEM_LOGIN_REQUIRED")
    assert handle_plaid_event(db, _ev("ITEM", "LOGIN_REPAIRED"), sync=SyncSpy()) == "repaired"
    db.refresh(c)
    assert (c.status, c.last_error_code) == ("active", None)
    assert handle_plaid_event(db, _ev("ITEM", "LOGIN_REPAIRED"), sync=SyncSpy()) == "repaired"


@pytest.mark.parametrize("code", ["USER_PERMISSION_REVOKED", "USER_ACCOUNT_REVOKED"])
def test_revoked_deletes_data(db, code):
    from app.services.linked.models import LinkedConnection
    _conn(db)
    assert handle_plaid_event(db, _ev("ITEM", code), sync=SyncSpy()) == "revoked"
    assert db.execute(select(func.count()).select_from(LinkedConnection)).scalar_one() == 0
    assert handle_plaid_event(db, _ev("ITEM", code), sync=SyncSpy()) == "ignored"


def test_revoke_does_not_call_provider(db, monkeypatch):
    _conn(db)

    def boom(*a, **k):
        raise AssertionError("provider called")

    monkeypatch.setattr("app.services.linked.delete.get_provider", boom)
    assert handle_plaid_event(db, _ev("ITEM", "USER_PERMISSION_REVOKED"), sync=SyncSpy()) == "revoked"


def test_unknown_item_ignored(db):
    spy = SyncSpy()
    ev = {**_ev("HOLDINGS", "DEFAULT_UPDATE"), "item_id": "nope"}
    assert handle_plaid_event(db, ev, sync=spy) == "ignored"
    assert spy.calls == []


def test_missing_item_id_ignored(db):
    _conn(db)
    assert handle_plaid_event(db, {"webhook_type": "ITEM", "webhook_code": "ERROR"}, sync=SyncSpy()) == "ignored"


def test_unknown_type_ignored(db):
    _conn(db)
    assert handle_plaid_event(db, _ev("TRANSACTIONS", "SYNC_UPDATES_AVAILABLE"), sync=SyncSpy()) == "ignored"


def test_other_provider_item_not_matched(db):
    _conn(db, provider="snaptrade")
    assert handle_plaid_event(db, _ev("HOLDINGS", "DEFAULT_UPDATE"), sync=SyncSpy()) == "ignored"


def _flood(cache, n=50, prefix="forged"):
    for i in range(n):
        try:
            cache.get(f"{prefix}{i}")
        except Exception:
            pass


def test_stale_key_served_when_bucket_empty(keypair):
    pem, jwk = keypair
    clock = Clock(NOW)
    calls = []

    def fetch(kid):
        calls.append(kid)
        if kid != "k1":
            raise RuntimeError("no such key")
        return jwk

    cache = PlaidKeyCache(fetch, clock=clock)
    verify_plaid_webhook(BODY, _sign(pem, iat=clock.t), key_lookup=cache.get, now=clock.t)
    clock.t += 24 * 3600 + 1  # stale; the bucket has fully refilled
    _flood(cache)  # attacker spends every token unknown kids may use
    cache._tokens = 0  # and suppose the reserve is gone too
    verify_plaid_webhook(BODY, _sign(pem, iat=clock.t), key_lookup=cache.get, now=clock.t)
    assert calls.count("k1") == 1  # served stale, no refresh possible


def test_stale_key_served_when_refresh_fails_and_retried_later(keypair):
    pem, jwk = keypair
    clock = Clock(NOW)
    state = {"fail": False, "n": 0}

    def fetch(kid):
        state["n"] += 1
        if state["fail"]:
            raise RuntimeError("plaid down")
        return jwk

    cache = PlaidKeyCache(fetch, clock=clock)
    cache.get("k1")
    clock.t += 24 * 3600 + 1
    state["fail"] = True
    verify_plaid_webhook(BODY, _sign(pem, iat=clock.t), key_lookup=cache.get, now=clock.t)
    assert state["n"] == 2  # refresh tried and failed; stale key served
    verify_plaid_webhook(BODY, _sign(pem, iat=clock.t), key_lookup=cache.get, now=clock.t)
    assert state["n"] == 2  # not retried inside the 60 s back-off
    clock.t += 61
    state["fail"] = False
    assert cache.get("k1") == jwk
    assert state["n"] == 3  # retried later and replaced
    clock.t += 10
    cache.get("k1")
    assert state["n"] == 3  # fresh again


def test_refreshed_key_marked_expired_is_rejected_and_removed(keypair):
    pem, jwk = keypair
    clock = Clock(NOW)
    answers = [jwk, {**jwk, "expired_at": 1700000000}, {**jwk, "expired_at": 1700000000}]
    calls = []

    def fetch(kid):
        calls.append(kid)
        return answers[min(len(calls), 3) - 1]

    cache = PlaidKeyCache(fetch, clock=clock)
    cache.get("k1")
    clock.t += 24 * 3600 + 1
    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(BODY, _sign(pem, iat=clock.t), key_lookup=cache.get, now=clock.t)
    assert "k1" not in cache._keys
    with pytest.raises(WebhookAuthError):
        verify_plaid_webhook(BODY, _sign(pem, iat=clock.t), key_lookup=cache.get, now=clock.t)
    assert len(calls) == 3  # never served from cache again


def test_unknown_kid_flood_cannot_spend_reserved_tokens(keypair):
    _, jwk = keypair
    clock = Clock(NOW)
    calls = []

    def fetch(kid):
        calls.append(kid)
        if kid.startswith("forged"):
            raise RuntimeError("no such key")
        return jwk

    cache = PlaidKeyCache(fetch, clock=clock)
    for kid in ("k1", "k2"):
        cache.get(kid)
    clock.t += 24 * 3600 + 1  # both stale; bucket full again
    _flood(cache)
    assert sum(k.startswith("forged") for k in calls) == 8
    cache.get("k1")
    cache.get("k2")
    assert calls.count("k1") == 2 and calls.count("k2") == 2  # both refreshed from the reserve
