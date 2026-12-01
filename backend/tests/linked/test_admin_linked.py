"""Admin brokerage page: access modes, per-user cap, authz, privacy, audit, removals."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.services.linked import crypto
from test_linked_api import (  # noqa: F401  (env is a fixture)
    RAW_TOKEN, _consent, _exchange, _seed_conn, _slot_used, env,
)
from test_linked_access import _budget_used, _pending_removals  # noqa: F401

BASE = "/api/v1/admin/linked"
REASON = {"reason": "owner request for tests"}


@pytest.fixture
def adm(env, monkeypatch):
    """env plus the admin router; user 1 is an admin, users 2 and 3 are not."""
    from app.api import admin_linked
    from app.config import settings
    from app.models.user import User
    from app.api.auth import create_access_token

    monkeypatch.setattr(settings, "ADMIN_EMAILS", "u1@example.com")
    monkeypatch.setattr(settings, "PLAID_ENV", "production")
    monkeypatch.setattr(settings, "LINKED_BETA_USER_IDS", "")
    env.app_.include_router(admin_linked.router, prefix=BASE)
    s = env.SL()
    s.add(User(id=3, email="u3@example.com", username="u3", is_verified=True,
               created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1)))
    s.add(User(id=4, email="u4@example.com", username="u4", is_verified=False,
               created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1)))
    s.commit()
    s.close()
    env.c = {"Authorization": f"Bearer {create_access_token(3)}"}
    env.d = {"Authorization": f"Bearer {create_access_token(4)}"}
    env.settings = settings
    return env


def _set_mode(c, mode, headers=None, **extra):
    return c.put(f"{BASE}/access/mode", json={"mode": mode, **REASON, **extra}, headers=headers or c.a)


def _grant(c, **body):
    return c.put(f"{BASE}/access/grants", json={"reason": "owner request for tests", **body}, headers=c.a)


def _can_link(c, headers):
    r = c.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=headers)
    if r.status_code == 403:
        assert r.json()["detail"]["code"] == "beta_only"
        return False
    assert r.status_code in (200, 428, 409), r.text  # past the access check
    return True


# ---- access truth table ------------------------------------------------------

USERS = {"admin": 1, "granted": 2, "env_listed": 3, "other": 4}
# (mode, who) -> may create in production. None = no setting row (today's behavior).
# Env list in this table: user 3 only. Grant: user 2. Unverified other: user 4.
TABLE = {
    (None, "admin"): False,          # a non-empty env list excludes unlisted admins, as before
    (None, "granted"): False,        # a grant is ignored until an admin sets a mode
    (None, "env_listed"): True,
    (None, "other"): False,
    ("admins_only", "admin"): True,
    ("admins_only", "granted"): False,
    ("admins_only", "env_listed"): False,
    ("admins_only", "other"): False,
    ("allowlist", "admin"): True,
    ("allowlist", "granted"): True,
    ("allowlist", "env_listed"): True,
    ("allowlist", "other"): False,
    ("everyone", "admin"): True,
    ("everyone", "granted"): True,
    ("everyone", "env_listed"): True,
    ("everyone", "other"): False,    # user 4 is not verified
}


@pytest.mark.parametrize("mode,who", list(TABLE))
def test_access_truth_table_production(adm, mode, who):
    from app.api.auth import create_access_token
    from app.services.linked import access
    adm.settings.LINKED_BETA_USER_IDS = "3"
    if mode:
        s = adm.SL()
        s.add(access.LinkedSetting(key=access.MODE_KEY, value=mode))
        s.commit()
        s.close()
    assert _grant(adm, user_id=2).status_code == 200
    uid = USERS[who]
    # the "other" user for everyone mode: verified vs unverified is covered below
    hdr = {"Authorization": f"Bearer {create_access_token(uid)}"}
    assert _can_link(adm, hdr) is TABLE[(mode, who)]


def test_everyone_admits_any_verified_user(adm):
    assert _set_mode(adm, "everyone", confirm_slots_remaining=10).status_code == 200
    assert _can_link(adm, adm.c) is True       # user 3, verified, no grant, not listed
    assert _can_link(adm, adm.d) is False      # unverified


def test_default_with_empty_env_list_is_admins_only(adm):
    assert _can_link(adm, adm.a) is True
    assert _can_link(adm, adm.b) is False
    assert _can_link(adm, adm.c) is False


@pytest.mark.parametrize("mode", [None, "admins_only", "allowlist", "everyone"])
def test_sandbox_is_open_in_every_mode(adm, mode):
    from app.services.linked import access
    adm.settings.PLAID_ENV = "sandbox"
    if mode:
        s = adm.SL()
        s.add(access.LinkedSetting(key=access.MODE_KEY, value=mode))
        s.commit()
        s.close()
    assert _can_link(adm, adm.d) is True


def test_unknown_stored_mode_fails_closed(adm):
    from app.services.linked import access
    s = adm.SL()
    s.add(access.LinkedSetting(key=access.MODE_KEY, value="bogus"))
    s.commit()
    s.close()
    assert _can_link(adm, adm.a) is True
    assert _can_link(adm, adm.b) is False


def test_brokers_list_follows_mode(adm):
    def statuses(h):
        return {b["status"] for b in adm.get("/api/v1/linked/brokers", headers=h).json()}
    assert statuses(adm.b) == {"waitlist"}
    assert _set_mode(adm, "everyone", confirm_slots_remaining=10).status_code == 200
    assert "available" in statuses(adm.b)


def test_losing_access_keeps_existing_connection_working(adm):
    cid = _seed_conn(adm, user_id=2)
    assert _set_mode(adm, "admins_only").status_code == 200
    assert adm.get("/api/v1/linked/connections", headers=adm.b).json()[0]["id"] == cid
    assert adm.get("/api/v1/linked/holdings", headers=adm.b).status_code == 200
    assert adm.post(f"/api/v1/linked/connections/{cid}/sync", headers=adm.b).status_code == 200
    assert adm.post("/api/v1/linked/link", json={"connection_id": cid}, headers=adm.b).status_code in (200, 428)
    assert adm.delete(f"/api/v1/linked/connections/{cid}", headers=adm.b).status_code == 204


# ---- everyone does not weaken the exchange checks ------------------------------------

def test_everyone_still_enforces_global_slots(adm):
    from app.services.linked.models import ProviderSlot
    assert _set_mode(adm, "everyone", confirm_slots_remaining=10).status_code == 200
    s = adm.SL()
    s.add(ProviderSlot(provider="plaid", used=10, limit=10))
    s.commit()
    s.close()
    _consent(adm, adm.b)
    r = _exchange(adm, headers=adm.b)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "slots_full"
    assert adm.fake.exchanged == []


def test_everyone_still_enforces_user_cap_and_consent_and_rate_limit(adm):
    adm.settings.PLAID_USER_ITEM_LIMIT = 1
    assert _set_mode(adm, "everyone", confirm_slots_remaining=10).status_code == 200
    r = _exchange(adm, headers=adm.b)
    assert r.status_code == 428 and r.json()["detail"]["code"] == "consent_required"
    _consent(adm, adm.b)
    assert _exchange(adm, headers=adm.b).status_code == 200
    r = _exchange(adm, headers=adm.b, institution_id="ins_11", broker_slug="schwab")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "user_limit"
    assert _budget_used(adm, 2) == 1 and _slot_used(adm) == 1


def test_everyone_exchange_rate_limit(adm):
    adm.settings.PLAID_USER_ITEM_LIMIT = 5
    assert _set_mode(adm, "everyone", confirm_slots_remaining=10).status_code == 200
    _consent(adm, adm.b)
    codes = [_exchange(adm, headers=adm.b, institution_id=f"ins_{i}", broker_slug="schwab").status_code
             for i in range(4)]
    assert codes == [200, 200, 200, 429]


# ---- per-user limit override ----------------------------------------------------------

def test_limit_override_raises_one_users_cap(adm):
    adm.settings.PLAID_USER_ITEM_LIMIT = 1
    assert _set_mode(adm, "allowlist").status_code == 200
    assert _grant(adm, user_id=2, limit_override=2).status_code == 200
    _consent(adm, adm.b)
    assert _exchange(adm, headers=adm.b).status_code == 200
    assert _exchange(adm, headers=adm.b, institution_id="ins_11", broker_slug="schwab").status_code == 200
    r = _exchange(adm, headers=adm.b, institution_id="ins_13", broker_slug="vanguard")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "user_limit"
    assert _budget_used(adm, 2) == 2 and _slot_used(adm) == 2


def test_limit_override_does_not_lower_or_reset_counter(adm):
    adm.settings.PLAID_USER_ITEM_LIMIT = 2
    _grant(adm, user_id=1, limit_override=1)
    _consent(adm)
    adm.settings.PLAID_ENV = "sandbox"
    assert _exchange(adm).status_code == 200
    assert _budget_used(adm, 1) == 1
    assert adm.patch(f"{BASE}/access/grants/1", json={"limit_override": 5, **REASON}, headers=adm.a).status_code == 200
    assert adm.patch(f"{BASE}/access/grants/1", json={"limit_override": None, **REASON}, headers=adm.a).status_code == 200
    assert _budget_used(adm, 1) == 1


@pytest.mark.parametrize("bad", [0, 6, -1, 2.5, "x"])
def test_limit_override_bounds(adm, bad):
    assert _grant(adm, user_id=2, limit_override=bad).status_code == 422
    _grant(adm, user_id=2)
    assert adm.patch(f"{BASE}/access/grants/2", json={"limit_override": bad, **REASON}, headers=adm.a).status_code == 422


# ---- mode change -----------------------------------------------------------------------

def test_everyone_requires_confirmation_with_remaining_slots(adm):
    r = _set_mode(adm, "everyone")
    assert r.status_code == 409
    d = r.json()["detail"]
    assert d["code"] == "confirmation_required" and d["slots_remaining"] == 10
    assert _set_mode(adm, "everyone", confirm_slots_remaining=9).status_code == 409  # stale number
    assert adm.get(f"{BASE}/access", headers=adm.a).json()["source"] == "default"
    assert _set_mode(adm, "everyone", confirm_slots_remaining=10).status_code == 200
    assert adm.get(f"{BASE}/access", headers=adm.a).json()["mode"] == "everyone"


def test_mode_change_is_idempotent_and_audited(adm):
    from app.models.admin import AdminAuditLog
    assert _set_mode(adm, "allowlist").json()["changed"] is True
    assert _set_mode(adm, "allowlist").json()["changed"] is False
    s = adm.SL()
    rows = s.execute(select(AdminAuditLog).where(AdminAuditLog.action == "linked.mode_change")).scalars().all()
    assert len(rows) == 1
    assert rows[0].actor_user_id == 1 and rows[0].details["after"] == "allowlist"
    assert rows[0].reason == REASON["reason"]
    s.close()


@pytest.mark.parametrize("body", [{"mode": "nope"}, {"mode": "allowlist"}, {"mode": "allowlist", "reason": "x"}])
def test_mode_validation(adm, body):
    assert adm.put(f"{BASE}/access/mode", json=body, headers=adm.a).status_code == 422


# ---- grants ---------------------------------------------------------------------------------

def test_grant_by_email_or_id_and_validation(adm):
    r = _grant(adm, email="U2@Example.com", note="friend", limit_override=3)
    assert r.status_code == 200 and r.json()["created"] is True
    assert _grant(adm, email="u2@example.com").json() == {
        "user": {"id": 2, "email_masked": "u•••@e•••.com", "username": "u2"}, "created": False, "changed": False,
        "limit_override": 3}
    assert _grant(adm, user_id=2, reason=None).status_code == 422
    assert _grant(adm, user_id=2, reason="abc").status_code == 422
    assert _grant(adm, user_id=999).status_code == 404
    assert _grant(adm, email="nobody@example.com").status_code == 404
    assert _grant(adm).status_code == 422
    assert _grant(adm, user_id=2, email="u2@example.com").status_code == 422
    assert _grant(adm, user_id=2, note="x" * 201).status_code == 422
    g = adm.get(f"{BASE}/access", headers=adm.a).json()["grants"]
    assert len(g) == 1 and g[0]["granted_by"]["id"] == 1 and g[0]["note"] == "friend"
    assert g[0]["limit"] == 3 and g[0]["used"] == 0


def test_revoke_is_idempotent_and_audited(adm):
    from app.models.admin import AdminAuditLog
    _grant(adm, user_id=2)
    url = f"{BASE}/access/grants/2/revoke"
    assert adm.post(url, json=REASON, headers=adm.a).json()["revoked"] is True
    assert adm.post(url, json=REASON, headers=adm.a).json()["revoked"] is False
    assert adm.post(url, json={}, headers=adm.a).status_code == 422
    s = adm.SL()
    actions = [r.action for r in s.execute(select(AdminAuditLog)).scalars()]
    assert actions.count("linked.grant_revoke") == 1 and actions.count("linked.grant_add") == 1
    s.close()


def test_env_listed_users_are_shown(adm):
    adm.settings.LINKED_BETA_USER_IDS = "3, 999"
    rows = adm.get(f"{BASE}/access", headers=adm.a).json()["env_listed"]
    assert [r["user"]["id"] for r in rows] == [3]


# ---- authz: every route is admin only ----------------------------------------------------------

def _routes():
    from app.api import admin_linked
    out = []
    for r in admin_linked.router.routes:
        for m in r.methods:
            out.append((m, r.path))
    return out


def _fill(path):
    return (path.replace("{connection_id}", "x").replace("{user_id}", "2")
            .replace("{removal_id}", "x"))


def test_route_list_is_nonempty_and_complete():
    assert sorted(_routes()) == sorted([
        ("GET", "/overview"), ("GET", "/connections"), ("GET", "/connections/{connection_id}"),
        ("POST", "/connections/{connection_id}/sync"), ("POST", "/connections/{connection_id}/disconnect"),
        ("GET", "/access"), ("PUT", "/access/mode"), ("PUT", "/access/grants"),
        ("PATCH", "/access/grants/{user_id}"), ("POST", "/access/grants/{user_id}/revoke"),
        ("GET", "/pending-removals"), ("POST", "/pending-removals/{removal_id}/retry"), ("GET", "/activity"),
    ])


def test_admin_responses_are_no_store(adm):
    assert adm.get(f"{BASE}/overview", headers=adm.a).headers["cache-control"] == "no-store"


@pytest.mark.parametrize("method,path", _routes())
def test_every_route_404_for_non_admin_401_anonymous(adm, method, path):
    url = BASE + _fill(path)
    anon = adm.request(method, url, json={})
    assert anon.status_code == 401
    r = adm.request(method, url, json={**REASON, "mode": "allowlist", "user_id": 2}, headers=adm.b)
    assert r.status_code == 404 and r.json() == {"detail": "Not Found"}


def test_unverified_admin_email_is_not_admin(adm):
    adm.settings.ADMIN_EMAILS = "u4@example.com"
    assert adm.get(f"{BASE}/overview", headers=adm.d).status_code == 404


# ---- overview ---------------------------------------------------------------------------------------

def test_overview_reports_state_without_values(adm):
    _seed_conn(adm, user_id=2)
    _seed_conn(adm, user_id=3, inst="ins_11", item="item-b", status="login_required", name="Schwab")
    from app.services.linked.models import LinkedConnection, ProviderSlot, LinkedPendingRemoval
    s = adm.SL()
    s.add(ProviderSlot(provider="plaid", used=4, limit=10))
    s.add(LinkedConnection(user_id=1, provider="plaid", provider_item_id="pending:z", credential_enc="",
                           institution_id="ins_9", status="pending"))
    s.add(LinkedPendingRemoval(provider="plaid", provider_item_id="item-x", credential_enc="sealed", attempts=2))
    s.commit()
    s.close()
    o = adm.get(f"{BASE}/overview", headers=adm.a).json()
    assert o["ready"] is True and o["missing"] == {"flag": False, "plaid_keys": False, "encryption_key": False}
    assert o["plaid_env"] == "production" and o["transactions_enabled"] is False
    plaid = next(x for x in o["slots"] if x["provider"] == "plaid")
    assert plaid == {"provider": "plaid", "used": 4, "limit": 10, "remaining": 6, "enabled": True}
    assert o["users_with_connection"] == 2 and o["connections_total"] == 2
    assert o["connections_by_status"] == {"active": 1, "login_required": 1}
    assert o["in_progress"] == 1 and o["pending_removals"] == 1
    assert o["access"]["mode"] is None and o["access"]["source"] == "default"
    assert o["access"]["default_rule"] == "admins_only"
    text = json.dumps(o)
    for secret in ("client-id", "secret", RAW_TOKEN):
        assert f'"{secret}"' not in text


def test_overview_when_not_ready_still_loads_and_names_the_gap(adm, monkeypatch):
    monkeypatch.setattr(adm.settings, "LINKED_ENABLED", False)
    monkeypatch.setattr(adm.settings, "PLAID_SECRET", "")
    r = adm.get(f"{BASE}/overview", headers=adm.a)
    assert r.status_code == 200
    o = r.json()
    assert o["ready"] is False and o["missing"]["flag"] is True and o["missing"]["plaid_keys"] is True
    assert adm.get("/api/v1/linked/connections", headers=adm.a).status_code == 404  # users still gated
    assert adm.get(f"{BASE}/connections", headers=adm.a).status_code == 200
    assert adm.get(f"{BASE}/access", headers=adm.a).status_code == 200
    assert adm.post(f"{BASE}/connections/x/sync", headers=adm.a).status_code == 409


# ---- connections table: filters, sort, pagination, privacy -------------------------------------------------

def _seed_many(c):
    _seed_conn(c, user_id=2, inst="ins_1", item="i1", name="Alpha Brokerage", status="active")
    _seed_conn(c, user_id=2, inst="ins_2", item="i2", name="Bravo Bank", status="error")
    _seed_conn(c, user_id=3, inst="ins_3", item="i3", name="Charlie Invest", status="login_required")
    _seed_conn(c, user_id=3, inst="ins_4", item="i4", name="Delta 100%", status="active")


def test_connections_pagination_sort_filters(adm):
    _seed_many(adm)
    r = adm.get(f"{BASE}/connections?page_size=2&sort=institution&order=asc", headers=adm.a).json()
    assert r["total"] == 4 and r["page"] == 1 and r["page_size"] == 2
    assert [i["institution_name"] for i in r["items"]] == ["Alpha Brokerage", "Bravo Bank"]
    r = adm.get(f"{BASE}/connections?page_size=2&page=2&sort=institution&order=asc", headers=adm.a).json()
    assert [i["institution_name"] for i in r["items"]] == ["Charlie Invest", "Delta 100%"]
    assert adm.get(f"{BASE}/connections?page=3&page_size=2", headers=adm.a).json()["items"] == []
    r = adm.get(f"{BASE}/connections?status=active", headers=adm.a).json()
    assert r["total"] == 2
    r = adm.get(f"{BASE}/connections?provider=snaptrade", headers=adm.a).json()
    assert r["total"] == 0
    r = adm.get(f"{BASE}/connections?q=U3@EXAMPLE", headers=adm.a).json()
    assert {i["user"]["id"] for i in r["items"]} == {3} and r["total"] == 2
    r = adm.get(f"{BASE}/connections?q=bravo", headers=adm.a).json()
    assert r["total"] == 1
    r = adm.get(f"{BASE}/connections?q=100%25", headers=adm.a).json()  # % is literal, not a wildcard
    assert r["total"] == 1
    r = adm.get(f"{BASE}/connections?q=%25", headers=adm.a).json()
    assert r["total"] == 1  # only "Delta 100%" contains a percent sign


@pytest.mark.parametrize("qs", ["page=0", "page_size=0", "page_size=101", "sort=credential_enc",
                                "order=up", "status=pending", "status=nope", "provider=x", "q=" + "a" * 101])
def test_connections_rejects_bad_params(adm, qs):
    assert adm.get(f"{BASE}/connections?{qs}", headers=adm.a).status_code == 422


def test_pending_placeholders_are_hidden(adm):
    from app.services.linked.models import LinkedConnection
    s = adm.SL()
    s.add(LinkedConnection(user_id=2, provider="plaid", provider_item_id="pending:z", credential_enc="",
                           institution_id="ins_9", status="pending"))
    s.commit()
    s.close()
    assert adm.get(f"{BASE}/connections", headers=adm.a).json()["total"] == 0
    cid = None
    s = adm.SL()
    cid = s.execute(select(LinkedConnection.id)).scalar_one()
    s.close()
    assert adm.get(f"{BASE}/connections/{cid}", headers=adm.a).status_code == 404
    assert adm.post(f"{BASE}/connections/{cid}/disconnect", json=REASON, headers=adm.a).status_code == 404


FORBIDDEN_KEYS = {"credential_enc", "access_token", "token", "secret", "holdings_list", "quantity", "cost_basis",
                  "market_value", "total_value", "cash_value", "price", "name", "balance", "symbol",
                  "provider_account_id", "user_secret_enc", "public_token"}


def _all_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _all_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _all_keys(v)


def test_no_response_contains_credentials_holdings_or_values(adm):
    from app.services.linked.models import LinkedPendingRemoval
    cid = _seed_conn(adm, user_id=2)
    s = adm.SL()
    s.add(LinkedPendingRemoval(provider="plaid", provider_item_id="item-x", credential_enc="sealed-cred"))
    s.commit()
    s.close()
    _grant(adm, user_id=2, note="n")
    _seed_conn(adm, user_id=3, inst="ins_77", item="item-snap", name="Snap Co")
    bodies = [adm.get(f"{BASE}{p}", headers=adm.a) for p in (
        "/overview", "/connections", f"/connections/{cid}", "/access", "/pending-removals", "/activity")]
    for r in bodies:
        assert r.status_code == 200, r.text
        assert not (set(_all_keys(r.json())) & FORBIDDEN_KEYS), r.url
        raw = r.text
        for leak in (RAW_TOKEN, "tok-secret", "sealed-cred", "acct-secret-1", "txn-secret", "AAPL", "1100.0",
                     "1000.0", "Brokerage"):
            assert leak not in raw, (r.url, leak)
    row = bodies[1].json()["items"][0]
    assert row["accounts"] == 1 and row["holdings"] == 2
    assert set(row) == {"id", "user", "institution_name", "broker_slug", "provider", "status", "created_at",
                        "last_synced_at", "last_error_code", "accounts", "holdings", "user_budget_used",
                        "user_limit"}


def test_provider_item_id_only_in_detail_and_pending_removals(adm):
    from app.services.linked.models import LinkedPendingRemoval
    cid = _seed_conn(adm, user_id=2, item="item-visible")
    s = adm.SL()
    s.add(LinkedPendingRemoval(provider="plaid", provider_item_id="item-gone", credential_enc="c"))
    s.commit()
    s.close()
    for p in ("/overview", "/connections", "/access", "/activity"):
        assert "item-visible" not in adm.get(f"{BASE}{p}", headers=adm.a).text
    assert adm.get(f"{BASE}/connections/{cid}", headers=adm.a).json()["provider_item_id"] == "item-visible"
    assert adm.get(f"{BASE}/pending-removals", headers=adm.a).json()["items"][0]["provider_item_id"] == "item-gone"
    # the user's own list never carries it
    assert "item-visible" not in adm.get("/api/v1/linked/connections", headers=adm.b).text


def test_connections_query_count_is_flat(adm):
    from sqlalchemy import event
    for i in range(12):
        _seed_conn(adm, user_id=2 if i % 2 else 3, inst=f"ins_{i}", item=f"it{i}", name=f"B{i}")
    eng = adm.SL.kw["bind"]
    n = {"q": 0}

    @event.listens_for(eng, "before_cursor_execute")
    def _count(*a, **k):
        n["q"] += 1
    adm.get(f"{BASE}/connections?page_size=100", headers=adm.a)
    assert n["q"] <= 8, n


# ---- admin actions ------------------------------------------------------------------------------------------

def test_admin_disconnect_deletes_data_audits_and_keeps_slots(adm):
    from app.models.admin import AdminAuditLog
    from app.services.linked.models import (
        LinkedAccount, LinkedConnection, LinkedEvent, LinkedHolding, LinkedTransaction, LinkedUserBudget,
        ProviderSlot,
    )
    adm.settings.PLAID_ENV = "sandbox"
    _consent(adm, adm.b)
    cid = _exchange(adm, headers=adm.b).json()["connection_id"]
    used_before, budget_before = _slot_used(adm), _budget_used(adm, 2)
    assert (used_before, budget_before) == (1, 1)
    r = adm.post(f"{BASE}/connections/{cid}/disconnect", json={"reason": "x"}, headers=adm.a)
    assert r.status_code == 422  # reason needs 5 characters
    r = adm.post(f"{BASE}/connections/{cid}/disconnect", json=REASON, headers=adm.a)
    assert r.status_code == 200 and r.json() == {"disconnected": True}
    assert adm.fake.removed == [RAW_TOKEN]
    s = adm.SL()
    for model in (LinkedConnection, LinkedAccount, LinkedHolding, LinkedTransaction):
        assert s.execute(select(model)).first() is None
    assert s.get(ProviderSlot, "plaid").used == used_before
    assert s.get(LinkedUserBudget, (2, "plaid")).used == budget_before
    audit = s.execute(select(AdminAuditLog).where(AdminAuditLog.action == "linked.disconnect")).scalar_one()
    assert audit.actor_user_id == 1 and audit.target_id == cid and audit.reason == REASON["reason"]
    assert RAW_TOKEN not in json.dumps(audit.details)
    ev = s.execute(select(LinkedEvent).where(LinkedEvent.event_type == "disconnected")).scalar_one()
    assert ev.actor_user_id == 1 and ev.user_id == 2 and ev.detail == "admin"
    s.close()
    assert adm.post(f"{BASE}/connections/{cid}/disconnect", json=REASON, headers=adm.a).status_code == 404


def test_admin_disconnect_records_pending_removal_when_provider_fails(adm):
    from app.services.linked.plaid_adapter import PlaidError
    cid = _seed_conn(adm, user_id=2, item="item-keep")
    adm.fake.remove_error = PlaidError("INTERNAL_SERVER_ERROR", "boom", status=500)
    assert adm.post(f"{BASE}/connections/{cid}/disconnect", json=REASON, headers=adm.a).status_code == 200
    rows = _pending_removals(adm)
    assert [r.provider_item_id for r in rows] == ["item-keep"]


def test_admin_sync_runs_audits_and_shares_cooldown(adm):
    from app.models.admin import AdminAuditLog
    cid = _seed_conn(adm, user_id=2)
    r = adm.post(f"{BASE}/connections/{cid}/sync", headers=adm.a)
    assert r.status_code == 200 and r.json()["status"] == "active"
    assert adm.post(f"{BASE}/connections/{cid}/sync", headers=adm.a).status_code == 429
    s = adm.SL()
    a = s.execute(select(AdminAuditLog).where(AdminAuditLog.action == "linked.sync")).scalar_one()
    assert a.actor_user_id == 1 and a.target_id == cid
    s.close()
    assert adm.post(f"{BASE}/connections/nope/sync", headers=adm.a).status_code == 404


def test_pending_removal_retry(adm):
    from app.models.admin import AdminAuditLog
    from app.services.linked.models import LinkedPendingRemoval
    from app.services.linked.plaid_adapter import PlaidError
    s = adm.SL()
    row = LinkedPendingRemoval(provider="plaid", provider_item_id="item-r", credential_enc=crypto.seal("tok-r"),
                               attempts=3, last_error_code="X")
    s.add(row)
    s.commit()
    rid = row.id
    s.close()
    adm.fake.remove_error = PlaidError("INTERNAL_SERVER_ERROR", "boom", status=500)
    r = adm.post(f"{BASE}/pending-removals/{rid}/retry", headers=adm.a)
    assert r.status_code == 200 and r.json() == {"cleared": False}
    item = adm.get(f"{BASE}/pending-removals", headers=adm.a).json()["items"][0]
    assert item["attempts"] == 4 and item["last_error_code"] == "INTERNAL_SERVER_ERROR"
    adm.fake.remove_error = None
    assert adm.post(f"{BASE}/pending-removals/{rid}/retry", headers=adm.a).json() == {"cleared": True}
    assert adm.fake.removed[-1] == "tok-r"
    assert adm.get(f"{BASE}/pending-removals", headers=adm.a).json()["items"] == []
    assert adm.post(f"{BASE}/pending-removals/{rid}/retry", headers=adm.a).status_code == 404
    s = adm.SL()
    assert len(s.execute(select(AdminAuditLog).where(AdminAuditLog.action == "linked.removal_retry")).all()) == 2
    s.close()


def test_retry_snaptrade_row_while_off_is_refused(adm):
    from app.services.linked.models import LinkedPendingRemoval
    s = adm.SL()
    row = LinkedPendingRemoval(provider="snaptrade", provider_item_id="auth-1", credential_enc="c")
    s.add(row)
    s.commit()
    rid = row.id
    s.close()
    assert adm.post(f"{BASE}/pending-removals/{rid}/retry", headers=adm.a).status_code == 409


# ---- activity -----------------------------------------------------------------------------------------------------

def test_activity_records_lifecycle_and_admin_actions(adm):
    adm.settings.PLAID_ENV = "sandbox"
    _consent(adm, adm.b)
    cid = _exchange(adm, headers=adm.b).json()["connection_id"]
    adm.fake.holdings_error = __import__("app.services.linked.plaid_adapter", fromlist=["x"]).PlaidError(
        "ITEM_LOGIN_REQUIRED", "x", status=400)
    adm.post(f"/api/v1/linked/connections/{cid}/sync", headers=adm.b)
    _set_mode(adm, "allowlist")
    _grant(adm, user_id=2)
    adm.delete(f"/api/v1/linked/connections/{cid}", headers=adm.b)
    items = adm.get(f"{BASE}/activity", headers=adm.a).json()["items"]
    types = [i["event_type"] for i in items]
    assert types == ["disconnected", "admin_grant_added", "admin_mode_changed", "status_changed", "connected"]
    assert items[3]["detail"] == "active>login_required ITEM_LOGIN_REQUIRED"
    assert items[0]["detail"] == "user" and items[0]["user"]["id"] == 2


def test_activity_is_capped_at_100_newest_first(adm):
    from app.services.linked.models import LinkedEvent
    s = adm.SL()
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i in range(130):
        s.add(LinkedEvent(event_type="connected", created_at=base + timedelta(minutes=i), detail=str(i)))
    s.commit()
    s.close()
    items = adm.get(f"{BASE}/activity", headers=adm.a).json()["items"]
    assert len(items) == 100 and items[0]["detail"] == "129" and items[-1]["detail"] == "30"


# ---- review fixes ---------------------------------------------------------------------------

def test_emails_are_masked_in_every_admin_response(adm):
    cid = _seed_conn(adm, user_id=2)
    _grant(adm, user_id=2, note="n")
    adm.settings.LINKED_BETA_USER_IDS = "3"
    _set_mode(adm, "allowlist")
    for path in ("/connections", f"/connections/{cid}", "/access", "/activity", "/overview"):
        r = adm.get(f"{BASE}{path}", headers=adm.a)
        assert r.status_code == 200
        assert "@example.com" not in r.text, path
    r = _grant(adm, email="u3@example.com")
    assert "@example.com" not in r.text
    assert adm.get(f"{BASE}/connections", headers=adm.a).json()["items"][0]["user"] == {
        "id": 2, "email_masked": "u•••@e•••.com", "username": "u2"}
    # the search still matches the real address server-side
    assert adm.get(f"{BASE}/connections?q=u2@example.com", headers=adm.a).json()["total"] == 1


def test_default_state_names_the_legacy_rule(adm):
    assert adm.get(f"{BASE}/access", headers=adm.a).json()["default_rule"] == "admins_only"
    adm.settings.LINKED_BETA_USER_IDS = "3"
    a = adm.get(f"{BASE}/access", headers=adm.a).json()
    assert a["mode"] is None and a["source"] == "default" and a["default_rule"] == "env_list"
    _set_mode(adm, "allowlist")
    a = adm.get(f"{BASE}/access", headers=adm.a).json()
    assert a["mode"] == "allowlist" and a["default_rule"] is None


def test_snaptrade_rows_have_no_lifetime_budget(adm):
    from app.services.linked.models import LinkedConnection
    s = adm.SL()
    s.add(LinkedConnection(user_id=2, provider="snaptrade", provider_item_id="auth-1", credential_enc="c",
                           institution_id="SCHWAB", institution_name="Schwab", status="active"))
    s.commit()
    s.close()
    row = adm.get(f"{BASE}/connections", headers=adm.a).json()["items"][0]
    assert row["user_budget_used"] is None and row["user_limit"] is None


def test_admin_disconnect_audit_details_are_ids_only(adm):
    from app.models.admin import AdminAuditLog
    cid = _seed_conn(adm, user_id=2, name="Fidelity Secretname")
    adm.post(f"{BASE}/connections/{cid}/disconnect", json=REASON, headers=adm.a)
    s = adm.SL()
    row = s.execute(select(AdminAuditLog).where(AdminAuditLog.action == "linked.disconnect")).scalar_one()
    assert row.details == {"user_id": 2, "provider": "plaid"}
    s.close()


def test_stored_mode_read_failure_fails_closed_in_production(adm, monkeypatch):
    from sqlalchemy.orm import Session
    from app.services.linked.models import LinkedSetting
    adm.settings.LINKED_BETA_USER_IDS = "3"
    real = Session.get

    def flaky(self, entity, ident, *a, **k):
        if entity is LinkedSetting:
            raise RuntimeError("db hiccup")
        return real(self, entity, ident, *a, **k)

    monkeypatch.setattr(Session, "get", flaky)
    assert _can_link(adm, adm.c) is False   # env-listed user is not admitted by the legacy rule
    assert _can_link(adm, adm.a) is True    # admins still are
    assert _can_link(adm, adm.b) is False


# races

def test_set_mode_first_write_race_returns_current_state(adm, monkeypatch):
    from sqlalchemy.orm import Session
    from app.services.linked import access
    s = adm.SL()
    s.add(access.LinkedSetting(key=access.MODE_KEY, value="admins_only"))
    s.commit()
    s.close()
    real = Session.get
    with monkeypatch.context() as m:  # this request saw no row yet
        m.setattr(access, "stored_mode", lambda db: None)
        m.setattr(Session, "get", lambda self, e, i, *a, **k: None if e is access.LinkedSetting
                  else real(self, e, i, *a, **k))
        r = _set_mode(adm, "allowlist")
    assert r.status_code == 200 and r.json()["changed"] is False
    assert adm.get(f"{BASE}/access", headers=adm.a).json()["mode"] == "admins_only"


def test_add_grant_race_returns_stored_row(adm, monkeypatch):
    from sqlalchemy.orm import Session
    from app.services.linked.models import LinkedAccessGrant
    s = adm.SL()
    s.add(LinkedAccessGrant(user_id=2, granted_by=1, limit_override=4))
    s.commit()
    s.close()
    real = Session.get
    seen = {"n": 0}

    def stale(self, entity, ident, *a, **k):
        if entity is LinkedAccessGrant and seen["n"] == 0:
            seen["n"] += 1
            return None
        return real(self, entity, ident, *a, **k)

    monkeypatch.setattr(Session, "get", stale)
    r = _grant(adm, user_id=2)
    assert r.status_code == 200 and r.json()["created"] is False and r.json()["limit_override"] == 4


def test_retry_removal_tolerates_a_row_removed_meanwhile(adm, monkeypatch):
    from sqlalchemy.orm.exc import StaleDataError
    from app.api import admin_linked
    from app.services.linked.models import LinkedPendingRemoval
    s = adm.SL()
    row = LinkedPendingRemoval(provider="plaid", provider_item_id="item-r", credential_enc=crypto.seal("t"))
    s.add(row)
    s.commit()
    rid = row.id
    s.close()

    def vanish(db, row_, provider=None):
        o = adm.SL()
        o.query(LinkedPendingRemoval).delete()
        o.commit()
        o.close()
        raise StaleDataError("row vanished")

    monkeypatch.setattr(admin_linked, "try_remove_row", vanish)
    r = adm.post(f"{BASE}/pending-removals/{rid}/retry", headers=adm.a)
    assert r.status_code == 404


def test_sync_survives_the_connection_vanishing(adm, monkeypatch):
    from app.api import admin_linked
    from app.services.linked.models import LinkedConnection
    from app.services.linked.sync import SyncResult
    cid = _seed_conn(adm, user_id=2)

    def sync_then_gone(db, connection_id, provider=None):
        o = adm.SL()
        o.query(LinkedConnection).delete()
        o.commit()
        o.close()
        return SyncResult(0, 0, "gone")

    monkeypatch.setattr(admin_linked, "sync_connection", sync_then_gone)
    assert adm.post(f"{BASE}/connections/{cid}/sync", headers=adm.a).status_code == 200


# events can never fail what they describe

@pytest.fixture
def broken_events():
    from sqlalchemy import event
    from app.services.linked.models import LinkedEvent

    def boom(mapper, connection, target):
        raise RuntimeError("event table broken")

    event.listen(LinkedEvent, "before_insert", boom)
    yield
    event.remove(LinkedEvent, "before_insert", boom)


def test_event_failure_does_not_fail_exchange_or_burn_a_slot(adm, broken_events):
    from app.services.linked.models import LinkedConnection
    adm.settings.PLAID_ENV = "sandbox"
    _consent(adm, adm.b)
    r = _exchange(adm, headers=adm.b)
    assert r.status_code == 200, r.text
    s = adm.SL()
    conn = s.get(LinkedConnection, r.json()["connection_id"])
    assert conn.status == "active" and conn.credential_enc
    s.close()
    assert _slot_used(adm) == 1 and _budget_used(adm, 2) == 1
    assert adm.fake.removed == []  # the Item at Plaid was kept


def test_event_failure_does_not_block_disconnect_or_status_change(adm, broken_events):
    from app.services.linked.models import LinkedAccount, LinkedConnection
    from app.services.linked.plaid_adapter import PlaidError
    cid = _seed_conn(adm, user_id=2)
    adm.fake.holdings_error = PlaidError("ITEM_LOGIN_REQUIRED", "x", status=400)
    adm.post(f"/api/v1/linked/connections/{cid}/sync", headers=adm.b)
    s = adm.SL()
    assert s.get(LinkedConnection, cid).status == "login_required"
    s.close()
    assert adm.delete(f"/api/v1/linked/connections/{cid}", headers=adm.b).status_code == 204
    s = adm.SL()
    assert s.get(LinkedConnection, cid) is None and s.execute(select(LinkedAccount)).first() is None
    s.close()


def test_event_failure_does_not_block_admin_mode_change(adm, broken_events):
    assert _set_mode(adm, "allowlist").json()["changed"] is True
    assert adm.get(f"{BASE}/access", headers=adm.a).json()["mode"] == "allowlist"
