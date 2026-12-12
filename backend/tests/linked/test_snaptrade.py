import base64
import hashlib
import hmac
import json
import time
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.services.linked import crypto

FIX = Path(__file__).parent / "fixtures"
POSITIONS = json.loads((FIX / "snaptrade_positions.json").read_text())
TXNS = json.loads((FIX / "snaptrade_transactions.json").read_text())

SECRET = "USER-SECRET-DO-NOT-LEAK"
PORTAL = "https://app.snaptrade.com/snapTrade/redeemToken?token=SESSION-TOKEN"
KEY = "consumer-key-xyz"


# ---- normalizers -----------------------------------------------------------

def _norm():
    from app.services.linked.snaptrade_adapter import normalize_holdings
    return normalize_holdings(POSITIONS["accounts"], POSITIONS["positions"], authorization_id="auth-1")


def test_positions_normalize_options_by_kind():
    accounts, holdings = _norm()
    by_sym = {h.symbol: h for h in holdings if h.symbol}
    opt = next(h for h in holdings if h.security_type == "option")
    assert opt.symbol is None
    assert opt.option_underlying == "AAPL"
    assert opt.option_type == "call"
    assert opt.option_strike == 200.0
    assert opt.option_expiry == date(2026, 12, 18)
    assert opt.quantity == 2 and opt.price == 7.5 and opt.market_value == 15.0
    assert opt.display_name == "AAPL Dec 18 2026 200 Call"
    assert by_sym["AAPL"].security_type == "equity"
    assert by_sym["AAPL"].market_value == 1900.0 and by_sym["AAPL"].cost_basis == 1500.0
    assert by_sym["AAPL"].as_of == datetime(2026, 11, 27, 21, 0, tzinfo=timezone.utc)
    assert by_sym["SPY"].security_type == "etf"  # falls back to raw_symbol
    assert by_sym["BTC"].security_type == "crypto" and by_sym["BTC"].currency == "USD"


def test_cash_equivalents_fold_into_cash_value():
    accounts, holdings = _norm()
    assert not any(h.security_type == "cash" or h.symbol == "SGOV" for h in holdings)
    acct = next(a for a in accounts if a.provider_account_id == "st-acct-1")
    assert acct.cash_value == pytest.approx(1250.5)
    assert acct.total_value == 9000.5 and acct.currency == "USD"
    assert acct.name == "Robinhood Individual"


def test_accounts_scoped_to_connection_and_carry_no_number():
    accounts, holdings = _norm()
    assert {a.provider_account_id for a in accounts} == {"st-acct-1", "st-acct-2"}
    assert "9876" not in repr(accounts) and "9876" not in repr(holdings)
    blank = next(a for a in accounts if a.provider_account_id == "st-acct-2")
    assert blank.cash_value is None and blank.total_value is None


def test_unpriced_position_keeps_row_without_value():
    _, holdings = _norm()
    unpriced = next(h for h in holdings if h.symbol == "UNPR")
    assert unpriced.market_value is None and unpriced.quantity == 3


def test_transactions_normalize_types_and_amounts():
    from app.services.linked.snaptrade_adapter import normalize_transactions
    out = {t.provider_txn_id: t for t in normalize_transactions("st-acct-1", TXNS["st-acct-1"])}
    assert {k: out[k].type for k in out} == {
        "t1": "buy", "t2": "sell", "t3": "dividend", "t4": "fee", "t5": "transfer", "t6": "transfer",
        "t7": "cash", "t8": "dividend", "t9": "other", "t11": "transfer",
    }
    assert "t10" not in out  # no date at all
    assert out["t1"].amount == 950.0 and out["t1"].symbol == "AAPL" and out["t1"].currency == "USD"
    assert out["t1"].date == date(2026, 11, 20) and out["t1"].provider_account_id == "st-acct-1"
    assert out["t2"].symbol == "SPY" and out["t2"].amount == 600.0
    assert out["t4"].date == date(2026, 11, 23)
    assert out["t11"].date == date(2026, 11, 27)
    assert out["t1"].subtype == "buy"


# ---- webhook verification --------------------------------------------------

NOW = 1_800_000_000.0


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _payload(ts=NOW, **over):
    p = {"userId": "qt-1", "eventType": "ACCOUNT_HOLDINGS_UPDATED", "brokerageAuthorizationId": "auth-1",
         "eventTimestamp": _iso(ts), "webhookId": "w1"}
    p.update(over)
    return p


def _sig(payload, key=KEY):
    canon = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return base64.b64encode(hmac.new(key.encode(), canon.encode(), hashlib.sha256).digest()).decode()


def _raw(payload):
    return json.dumps(payload, indent=2).encode()  # sender formatting must not matter


def test_webhook_hmac_valid():
    from app.services.linked.snaptrade_webhook import verify_snaptrade_webhook
    p = _payload()
    out = verify_snaptrade_webhook(_raw(p), _sig(p), consumer_key=KEY, now=NOW + 5)
    assert out == p


def test_webhook_hmac_tampered_rejected():
    from app.services.linked.snaptrade_webhook import WebhookAuthError, verify_snaptrade_webhook
    p = _payload()
    sig = _sig(p)
    with pytest.raises(WebhookAuthError):
        verify_snaptrade_webhook(_raw({**p, "userId": "qt-2"}), sig, consumer_key=KEY, now=NOW)
    with pytest.raises(WebhookAuthError):
        verify_snaptrade_webhook(_raw(p), _sig(p, key="other"), consumer_key=KEY, now=NOW)
    with pytest.raises(WebhookAuthError):
        verify_snaptrade_webhook(_raw(p), None, consumer_key=KEY, now=NOW)
    with pytest.raises(WebhookAuthError):
        verify_snaptrade_webhook(_raw(p), _sig(p), consumer_key="", now=NOW)
    with pytest.raises(WebhookAuthError):
        verify_snaptrade_webhook(b"not json", _sig(p), consumer_key=KEY, now=NOW)


def test_webhook_stale_rejected():
    from app.services.linked.snaptrade_webhook import WebhookAuthError, verify_snaptrade_webhook
    p = _payload(ts=NOW - 301)
    with pytest.raises(WebhookAuthError):
        verify_snaptrade_webhook(_raw(p), _sig(p), consumer_key=KEY, now=NOW)
    ok = _payload(ts=NOW - 299)
    verify_snaptrade_webhook(_raw(ok), _sig(ok), consumer_key=KEY, now=NOW)


def test_webhook_missing_or_future_timestamp_rejected():
    from app.services.linked.snaptrade_webhook import WebhookAuthError, verify_snaptrade_webhook
    p = _payload()
    del p["eventTimestamp"]
    with pytest.raises(WebhookAuthError):
        verify_snaptrade_webhook(_raw(p), _sig(p), consumer_key=KEY, now=NOW)
    f = _payload(ts=NOW + 400)
    with pytest.raises(WebhookAuthError):
        verify_snaptrade_webhook(_raw(f), _sig(f), consumer_key=KEY, now=NOW)


# ---- adapter with a fake SDK -------------------------------------------------

class _Resp:
    def __init__(self, body):
        self.response = type("R", (), {"data": json.dumps(body).encode()})()


class _Api:
    def __init__(self, owner, name):
        self._owner, self._name = owner, name

    def __getattr__(self, method):
        def call(**kw):
            self._owner.calls.append((self._name, method, kw))
            out = self._owner.replies[method]
            if isinstance(out, Exception):
                raise out
            return _Resp(out(kw) if callable(out) else out)
        return call


class FakeSDK:
    def __init__(self, replies):
        self.replies = replies
        self.calls = []
        for n in ("authentication", "account_information", "connections"):
            setattr(self, n, _Api(self, n))


def _provider(replies):
    from app.services.linked.snaptrade_adapter import SnapTradeProvider
    sdk = FakeSDK(replies)
    return SnapTradeProvider(client=sdk), sdk


CRED = json.dumps({"user_id": "qt-1", "user_secret": SECRET, "authorization_id": "auth-1"})


def _replies():
    return {
        "list_brokerage_authorizations": [{"id": "auth-1", "disabled": False}, {"id": "auth-other", "disabled": False}],
        "list_all_user_accounts": {"results": POSITIONS["accounts"]},
        "get_all_account_positions": lambda kw: {"results": POSITIONS["positions"][kw["account_id"]], "data_freshness": {}},
        "get_account_transactions": lambda kw: {
            "data": TXNS["st-acct-1"][kw["offset"]:kw["offset"] + kw["limit"]] if kw["account_id"] == "st-acct-1" else [],
            "pagination": {"offset": kw["offset"], "limit": kw["limit"], "total": len(TXNS["st-acct-1"])},
        },
        "delete_connection": {"status": "deleted"},
        "delete_snap_trade_user": {"status": "deleted"},
        "register_snap_trade_user": {"userId": "qt-1", "userSecret": SECRET},
        "login_snap_trade_user": {"redirectURI": PORTAL, "sessionId": "s"},
    }


def test_provider_fetch_holdings_only_for_own_connection():
    prov, sdk = _provider(_replies())
    accounts, holdings = prov.fetch_holdings(CRED)
    assert {a.provider_account_id for a in accounts} == {"st-acct-1", "st-acct-2"}
    asked = [kw["account_id"] for _, m, kw in sdk.calls if m == "get_all_account_positions"]
    assert sorted(asked) == ["st-acct-1", "st-acct-2"]
    assert len(holdings) == 5
    assert all(kw.get("user_id") == "qt-1" and kw.get("user_secret") == SECRET for _, _, kw in sdk.calls)


def test_provider_disabled_connection_raises_code():
    from app.services.linked.snaptrade_adapter import SnapTradeError
    r = _replies()
    r["list_brokerage_authorizations"] = [{"id": "auth-1", "disabled": True}]
    prov, _ = _provider(r)
    with pytest.raises(SnapTradeError) as ei:
        prov.fetch_holdings(CRED)
    assert ei.value.code == "CONNECTION_DISABLED"


def test_provider_transactions_page_by_offset(monkeypatch):
    from app.services.linked import snaptrade_adapter as sa
    monkeypatch.setattr(sa, "_PAGE_SIZE", 4)
    prov, sdk = _provider(_replies())
    out = prov.fetch_transactions(CRED, date(2026, 1, 1), date(2026, 11, 30))
    assert len(out) == 10  # t10 has no date
    offs = [kw["offset"] for _, m, kw in sdk.calls if m == "get_account_transactions" and kw["account_id"] == "st-acct-1"]
    assert offs == [0, 4, 8]
    first = next(kw for _, m, kw in sdk.calls if m == "get_account_transactions")
    assert first["start_date"] == date(2026, 1, 1) and first["end_date"] == date(2026, 11, 30)


def test_provider_create_link_read_only_and_reconnect():
    from app.services.linked.catalog import get_broker
    prov, sdk = _provider(_replies())
    out = prov.create_link(1, broker=get_broker("robinhood"), user_secret=SECRET)
    assert out == {"portal_url": PORTAL}
    kw = next(kw for _, m, kw in sdk.calls if m == "login_snap_trade_user")
    assert kw["connection_type"] == "read" and kw["broker"] == "ROBINHOOD"
    assert kw["user_id"] == "qt-1" and kw["user_secret"] == SECRET and kw.get("reconnect") is None

    class Upd:
        provider_item_id = "auth-1"
    prov.create_link(1, broker=get_broker("robinhood"), update_for=Upd(), user_secret=SECRET)
    kw = [kw for _, m, kw in sdk.calls if m == "login_snap_trade_user"][-1]
    assert kw["reconnect"] == "auth-1"


def test_provider_remove_and_list_connections():
    prov, sdk = _provider(_replies())
    prov.remove(CRED)
    kw = next(kw for _, m, kw in sdk.calls if m == "delete_connection")
    assert kw["connection_id"] == "auth-1" and kw["user_id"] == "qt-1" and kw["user_secret"] == SECRET
    assert prov.list_connection_ids("qt-1", SECRET) == {"auth-1", "auth-other"}


def test_provider_error_never_carries_secret():
    from app.services.linked.snaptrade_adapter import SnapTradeError

    class ApiExc(Exception):
        status = 401
        body = json.dumps({"detail": f"bad {SECRET} {KEY}", "code": "1076"})

        def __str__(self):
            return f"401 {SECRET} {KEY}"

    r = _replies()
    r["list_all_user_accounts"] = ApiExc()
    prov, _ = _provider(r)
    with pytest.raises(SnapTradeError) as ei:
        prov.fetch_holdings(CRED)
    assert ei.value.status == 401 and ei.value.code == "1076"
    text = repr(ei.value) + str(ei.value)
    assert SECRET not in text and KEY not in text
    assert ei.value.__cause__ is None and ei.value.__suppress_context__

    class DictBody(ApiExc):
        body = {"detail": f"bad {SECRET}", "code": "1005"}

    r["list_all_user_accounts"] = DictBody()  # the SDK hands over an already-parsed dict
    prov, _ = _provider(r)
    with pytest.raises(SnapTradeError) as ei:
        prov.fetch_holdings(CRED)
    assert ei.value.code == "1005" and SECRET not in repr(ei.value)


# ---- DB / API --------------------------------------------------------------

class FakeSnapTrade:
    name = "snaptrade"

    def __init__(self):
        self.registered = []
        self.links = []
        self.removed = []
        self.deleted_users = []
        self.conn_ids = {"auth-1"}
        self.fetches = 0

    def register_user(self, snaptrade_user_id):
        self.registered.append(snaptrade_user_id)
        return SECRET

    def create_link(self, user_id, *, broker, update_for=None, user_secret):
        self.links.append((user_id, broker.slug, update_for, user_secret))
        return {"portal_url": PORTAL}

    def list_connection_ids(self, snaptrade_user_id, user_secret):
        return set(self.conn_ids)

    def fetch_holdings(self, credential):
        self.fetches += 1
        return [], []

    def fetch_transactions(self, credential, start, end):
        return []

    def remove(self, credential):
        self.removed.append(json.loads(credential))

    def delete_user(self, snaptrade_user_id):
        self.deleted_users.append(snaptrade_user_id)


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
    monkeypatch.setattr(settings, "SNAPTRADE_ENABLED", True)
    monkeypatch.setattr(settings, "SNAPTRADE_CONSUMER_KEY", KEY)
    monkeypatch.setattr(settings, "SNAPTRADE_CLIENT_ID", "client-id")
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "", raising=False)

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(eng, "connect")
    def _fk_on(dbapi_conn, _rec):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    import app.main  # noqa: F401
    Base.metadata.create_all(bind=eng)
    SL = sessionmaker(bind=eng)
    s = SL()
    for uid in (1, 2):
        s.add(User(id=uid, email=f"u{uid}@example.com", username=f"u{uid}", is_verified=True,
                   created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1)))
    s.commit()
    s.close()

    fake = FakeSnapTrade()
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")

    def _db():
        d = SL()
        try:
            yield d
        finally:
            d.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[api.get_snaptrade_provider] = lambda: fake
    monkeypatch.setattr(api, "_session_factory", SL)
    api._local_hits.clear()

    c = TestClient(app)
    c.a = {"Authorization": f"Bearer {create_access_token(1)}"}
    c.b = {"Authorization": f"Bearer {create_access_token(2)}"}
    c.fake, c.SL, c.api, c.settings = fake, SL, api, settings
    return c


def _consent(c, provider="snaptrade", headers=None):
    r = c.post("/api/v1/linked/consent", json={"provider": provider, "copy_version": "2026-11-30"},
               headers=headers or c.a)
    assert r.status_code == 204, r.text


def _complete(c, headers=None, **over):
    body = {"authorization_id": "auth-1", "broker_slug": "robinhood", **over}
    return c.post("/api/v1/linked/snaptrade/complete", json=body, headers=headers or c.a)


def test_routes_404_when_disabled(env):
    env.settings.SNAPTRADE_ENABLED = False
    _consent(env)
    r = _complete(env)
    assert r.status_code == 404
    r = env.post("/api/v1/linked/snaptrade/webhook", content=b"{}")
    assert r.status_code == 404
    r = env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    # robinhood prefers snaptrade, but with it off it routes to plaid only
    assert r.status_code != 200 or r.json()["provider"] == "plaid"
    assert env.fake.registered == [] and env.fake.links == []


def test_get_provider_gated_by_flag(monkeypatch):
    from app.config import settings
    from app.services.linked.snaptrade_adapter import SnapTradeProvider
    from app.services.linked.sync import get_provider
    monkeypatch.setattr(settings, "SNAPTRADE_ENABLED", False)
    with pytest.raises(ValueError):
        get_provider("snaptrade")
    monkeypatch.setattr(settings, "SNAPTRADE_ENABLED", True)
    assert isinstance(get_provider("snaptrade"), SnapTradeProvider)


def test_link_requires_snaptrade_consent(env):
    _consent(env, provider="plaid")
    r = env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    assert r.status_code == 428


def test_link_returns_portal_url_and_registers_once(env):
    _consent(env)
    r = env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    assert r.status_code == 200, r.text
    assert r.json() == {"provider": "snaptrade", "link_token": None, "portal_url": PORTAL}
    env.post("/api/v1/linked/link", json={"broker_slug": "webull"}, headers=env.a)
    assert env.fake.registered == ["qt-1"]  # second link reuses the stored user
    assert env.fake.links[0][3] == SECRET and env.fake.links[0][0] == 1


def test_user_secret_sealed(env):
    from app.services.linked.models import SnapTradeUser
    _consent(env)
    env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    s = env.SL()
    row = s.execute(select(SnapTradeUser)).scalar_one()
    assert row.user_id == 1 and row.snaptrade_user_id == "qt-1"
    assert SECRET not in row.user_secret_enc and crypto.open_(row.user_secret_enc) == SECRET
    s.close()


def test_complete_verifies_inserts_and_syncs(env):
    from app.services.linked.models import LinkedConnection, ProviderSlot
    _consent(env)
    env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    r = _complete(env)
    assert r.status_code == 200, r.text
    cid = r.json()["connection_id"]
    s = env.SL()
    conn = s.get(LinkedConnection, cid)
    assert conn.provider == "snaptrade" and conn.provider_item_id == "auth-1"
    assert conn.institution_id == "ROBINHOOD" and conn.broker_slug == "robinhood"
    assert conn.status == "active"
    assert json.loads(crypto.open_(conn.credential_enc)) == {"user_id": "qt-1"}
    assert SECRET not in conn.credential_enc
    assert s.get(ProviderSlot, "snaptrade").used == 1
    s.close()
    assert env.fake.fetches == 1  # background first sync ran
    assert SECRET not in r.text and PORTAL not in r.text


def test_complete_rejects_foreign_authorization(env):
    from app.services.linked.models import LinkedConnection
    _consent(env)
    env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    r = _complete(env, authorization_id="someone-elses")
    assert r.status_code == 404
    s = env.SL()
    assert s.execute(select(func.count()).select_from(LinkedConnection)).scalar_one() == 0
    s.close()


def test_complete_needs_consent_registered_user_and_known_broker(env):
    assert _complete(env).status_code == 428
    _consent(env)
    assert _complete(env).status_code == 404  # never started a link: no SnapTrade user
    env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    assert _complete(env, broker_slug="nope").status_code == 404
    assert _complete(env, broker_slug="merrill").status_code == 404  # no SnapTrade slug


def test_complete_duplicate_and_reconnect(env):
    from app.services.linked.models import LinkedConnection
    _consent(env)
    env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    cid = _complete(env).json()["connection_id"]
    again = _complete(env)  # same authorization again (reconnect): same row, reactivated
    assert again.status_code == 200 and again.json()["connection_id"] == cid
    env.fake.conn_ids.add("auth-2")
    dup = _complete(env, authorization_id="auth-2")
    assert dup.status_code == 409 and dup.json()["detail"]["code"] == "already_linked"
    r = env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    assert r.status_code == 409
    s = env.SL()
    assert s.execute(select(func.count()).select_from(LinkedConnection)).scalar_one() == 1
    s.close()


def test_link_reconnect_passes_authorization(env):
    _consent(env)
    env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    cid = _complete(env).json()["connection_id"]
    r = env.post("/api/v1/linked/link", json={"broker_slug": "robinhood", "connection_id": cid}, headers=env.a)
    assert r.status_code == 200 and r.json()["provider"] == "snaptrade"
    assert env.fake.links[-1][2].provider_item_id == "auth-1"


def test_sync_and_delete_use_snaptrade_provider(env):
    from app.services.linked.models import LinkedConnection, SnapTradeUser
    _consent(env)
    env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    cid = _complete(env).json()["connection_id"]
    assert env.post(f"/api/v1/linked/connections/{cid}/sync", headers=env.a).status_code == 200
    assert env.fake.fetches == 2
    assert env.delete(f"/api/v1/linked/connections/{cid}", headers=env.a).status_code == 204
    assert env.fake.removed == [{"user_id": "qt-1", "user_secret": SECRET, "authorization_id": "auth-1"}]
    s = env.SL()
    assert s.execute(select(func.count()).select_from(LinkedConnection)).scalar_one() == 0
    assert s.get(SnapTradeUser, 1) is not None  # the SnapTrade user outlives one connection
    s.close()


def _post_webhook(c, payload, sig=None, key=KEY):
    raw = _raw(payload)
    return c.post("/api/v1/linked/snaptrade/webhook", content=raw,
                  headers={"Signature": sig if sig is not None else _sig(payload, key),
                           "Content-Type": "application/json"})


def test_webhook_route_auth_and_events(env):
    from app.services.linked.models import LinkedConnection
    _consent(env)
    env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    cid = _complete(env).json()["connection_id"]
    now = time.time()
    bad = _post_webhook(env, _payload(ts=now), sig="AAAA")
    assert bad.status_code == 401
    assert _post_webhook(env, _payload(ts=now, eventType="CONNECTION_BROKEN")).json() == {"ok": True}
    s = env.SL()
    assert s.get(LinkedConnection, cid).status == "login_required"
    s.close()
    assert _post_webhook(env, _payload(ts=now - 1000)).status_code == 401


def test_webhook_route_rate_limited(env):
    env.api.WEBHOOK_LIMIT_PER_MINUTE = 2
    p = _payload(ts=time.time())
    codes = [_post_webhook(env, p, sig="bad").status_code for _ in range(4)]
    assert codes == [401, 401, 429, 429]


# ---- event handler ---------------------------------------------------------

@pytest.fixture
def db(env):
    s = env.SL()
    yield s
    s.close()


def _linked(env, db):
    _consent(env)
    env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    return _complete(env).json()["connection_id"]


def test_handle_event_actions(env, db):
    from app.services.linked.models import LinkedConnection
    from app.services.linked.snaptrade_webhook import handle_snaptrade_event
    cid = _linked(env, db)
    synced = []
    sync = lambda d, c, **k: synced.append(c)  # noqa: E731

    def ev(t, **over):
        return handle_snaptrade_event(db, _payload(eventType=t, **over), sync=sync)

    assert ev("CONNECTION_BROKEN") == "login_required"
    db.expire_all()
    assert db.get(LinkedConnection, cid).status == "login_required"
    assert ev("CONNECTION_FIXED") == "repaired" and synced == [cid]
    db.expire_all()
    assert db.get(LinkedConnection, cid).status == "active"
    assert ev("ACCOUNT_HOLDINGS_UPDATED") == "synced"
    assert ev("ACCOUNT_TRANSACTIONS_INITIAL_UPDATE") == "history_ready"
    assert ev("ACCOUNT_TRANSACTIONS_UPDATED") == "synced"
    assert len(synced) == 4
    assert ev("SOMETHING_ELSE") == "ignored"
    assert ev("CONNECTION_DELETED") == "revoked"
    assert db.get(LinkedConnection, cid) is None


def test_handle_event_ignores_unknown_and_foreign(env, db):
    from app.services.linked.snaptrade_webhook import handle_snaptrade_event
    cid = _linked(env, db)
    assert handle_snaptrade_event(db, _payload(brokerageAuthorizationId="nope"), sync=lambda *a, **k: 1 / 0) == "ignored"
    assert handle_snaptrade_event(db, _payload(userId="qt-2"), sync=lambda *a, **k: 1 / 0) == "ignored"
    assert handle_snaptrade_event(db, {"eventType": "CONNECTION_DELETED"}, sync=lambda *a, **k: 1 / 0) == "ignored"
    assert cid


# ---- credential assembly + account deletion --------------------------------

def test_open_credential_assembles_snaptrade_json(env, db):
    from app.services.linked.models import LinkedConnection
    from app.services.linked.sync import open_credential
    cid = _linked(env, db)
    conn = db.get(LinkedConnection, cid)
    assert json.loads(open_credential(db, conn)) == {
        "user_id": "qt-1", "user_secret": SECRET, "authorization_id": "auth-1"}
    plaid = LinkedConnection(user_id=1, provider="plaid", provider_item_id="i", institution_id="x",
                             credential_enc=crypto.seal("tok"))
    assert open_credential(db, plaid) == "tok"


def test_remove_all_for_user_deletes_snaptrade_user(env, db):
    from app.services.linked.delete import remove_all_for_user
    from app.services.linked.models import LinkedConnection, SnapTradeUser
    _linked(env, db)
    assert remove_all_for_user(db, 1, snaptrade=env.fake) == 1
    assert env.fake.removed and env.fake.deleted_users == ["qt-1"]
    assert db.execute(select(func.count()).select_from(SnapTradeUser)).scalar_one() == 0
    assert db.execute(select(func.count()).select_from(LinkedConnection)).scalar_one() == 0


def test_remove_all_for_user_survives_snaptrade_failure(env, db):
    from app.services.linked.delete import remove_all_for_user
    from app.services.linked.models import SnapTradeUser

    class Boom(FakeSnapTrade):
        def delete_user(self, snaptrade_user_id):
            raise RuntimeError("down")

        def remove(self, credential):
            raise RuntimeError("down")

    _linked(env, db)
    assert remove_all_for_user(db, 1, snaptrade=Boom()) == 1
    assert db.execute(select(func.count()).select_from(SnapTradeUser)).scalar_one() == 0


def test_remove_all_for_user_inert_without_snaptrade_user(env, db):
    from app.services.linked.delete import remove_all_for_user
    env.settings.SNAPTRADE_ENABLED = False
    boom = FakeSnapTrade()
    boom.delete_user = lambda *_: pytest.fail("must not call SnapTrade for a user without a row")
    assert remove_all_for_user(db, 2, snaptrade=boom) == 0


def test_delete_while_snaptrade_off_records_pending_removal(env, monkeypatch):
    from app.services.linked import delete as d
    from app.services.linked.models import LinkedConnection, LinkedPendingRemoval
    _consent(env)
    env.post("/api/v1/linked/link", json={"broker_slug": "robinhood"}, headers=env.a)
    cid = _complete(env).json()["connection_id"]
    env.settings.SNAPTRADE_ENABLED = False
    assert env.delete(f"/api/v1/linked/connections/{cid}", headers=env.a).status_code == 204
    assert env.fake.removed == []  # nothing reached SnapTrade
    s = env.SL()
    assert s.get(LinkedConnection, cid) is None
    row = s.execute(select(LinkedPendingRemoval)).scalar_one()
    assert row.provider == "snaptrade" and row.provider_item_id == "auth-1"
    assert json.loads(crypto.open_(row.credential_enc)) == {
        "user_id": "qt-1", "user_secret": SECRET, "authorization_id": "auth-1"}
    assert d.retry_pending_removals(s) == 0  # still off: waits, no attempt spent
    assert s.execute(select(LinkedPendingRemoval.attempts)).scalar_one() == 1
    env.settings.SNAPTRADE_ENABLED = True
    monkeypatch.setattr(d, "get_provider", lambda name: env.fake)
    assert d.retry_pending_removals(s) == 1
    assert env.fake.removed == [{"user_id": "qt-1", "user_secret": SECRET, "authorization_id": "auth-1"}]
    assert s.execute(select(LinkedPendingRemoval)).first() is None
    s.close()


def test_provider_transactions_stop_at_page_cap(monkeypatch, caplog):
    from app.services.linked import snaptrade_adapter as sa
    r = _replies()
    r["get_account_transactions"] = lambda kw: {
        "data": [{"id": f"t{kw['offset']}", "trade_date": "2026-11-01", "type": "FEE", "amount": 1}],
        "pagination": {"offset": kw["offset"], "limit": kw["limit"], "total": 10**9},
    }
    prov, sdk = _provider(r)
    with caplog.at_level("WARNING"):
        prov.fetch_transactions(CRED, date(2026, 1, 1), date(2026, 11, 30))
    per_acct = [kw["account_id"] for _, m, kw in sdk.calls if m == "get_account_transactions"]
    assert per_acct.count("st-acct-1") == sa._MAX_PAGES == 50
    assert "linked_pagination_capped provider=snaptrade" in caplog.text


def test_snaptrade_client_pins_sdk_loggers(monkeypatch):
    import logging
    from app.services.linked.snaptrade_adapter import SnapTradeProvider
    monkeypatch.setattr("app.config.settings.SNAPTRADE_CONSUMER_KEY", "ck")
    monkeypatch.setattr("app.config.settings.SNAPTRADE_CLIENT_ID", "cid")
    for name in ("snaptrade_client", "snaptrade_client.rest"):
        logging.getLogger(name).setLevel(logging.DEBUG)
    SnapTradeProvider().client  # builds the real SDK client; no network call
    for name in ("snaptrade_client", "snaptrade_client.rest"):
        assert logging.getLogger(name).level == logging.WARNING, name
