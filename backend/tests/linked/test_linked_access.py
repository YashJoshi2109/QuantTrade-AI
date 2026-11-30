"""Who may link, how often, and how many: per-user budget, production beta,
per-user rate limits, Plaid-verified institutions, consent versions."""
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.services.linked import crypto
from app.services.linked.plaid_adapter import PlaidError
from test_linked_api import (  # noqa: F401  (env is a fixture)
    RAW_TOKEN, _conn_rows, _consent, _exchange, _seed_conn, _slot_used, env,
)


def _budget_used(c, user_id=1):
    from app.services.linked.models import LinkedUserBudget
    s = c.SL()
    row = s.get(LinkedUserBudget, (user_id, "plaid"))
    used = row.used if row else 0
    s.close()
    return used


def _pending_removals(c):
    from app.services.linked.models import LinkedPendingRemoval
    s = c.SL()
    rows = s.execute(select(LinkedPendingRemoval)).scalars().all()
    s.expunge_all()
    s.close()
    return rows


@pytest.fixture
def limit(monkeypatch):
    from app.config import settings

    def _set(n):
        monkeypatch.setattr(settings, "PLAID_USER_ITEM_LIMIT", n)
    return _set


# ---- per-user lifetime budget ---------------------------------------------

def test_exchange_spends_user_budget_with_slot(env):
    _consent(env)
    assert _exchange(env).status_code == 200
    assert _slot_used(env) == 1 and _budget_used(env) == 1


def test_user_limit_at_exchange_409(env, limit):
    limit(1)
    _consent(env)
    assert _exchange(env).status_code == 200
    r = _exchange(env, institution_id="ins_11", broker_slug="schwab")
    assert r.status_code == 409
    assert r.json()["detail"] == {
        "code": "user_limit", "message": "You have reached the limit of brokerage connections for your account.",
    }
    assert env.fake.exchanged == ["public-sandbox-x"]
    assert _slot_used(env) == 1 and _budget_used(env) == 1
    assert [x.institution_id for x in _conn_rows(env)] == ["ins_12"]


def test_user_limit_is_per_user(env, limit):
    limit(1)
    _consent(env)
    _consent(env, headers=env.b)
    assert _exchange(env).status_code == 200
    assert _exchange(env, headers=env.b).status_code == 200
    assert _budget_used(env, 1) == 1 and _budget_used(env, 2) == 1 and _slot_used(env) == 2


def test_user_limit_at_link_409_before_plaid_opens(env, limit):
    limit(0)
    _consent(env)
    r = env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "user_limit"
    assert env.fake.link_calls == []


def test_update_mode_link_ignores_user_limit(env, limit):
    limit(0)
    _consent(env)
    cid = _seed_conn(env)
    r = env.post("/api/v1/linked/link", json={"connection_id": cid}, headers=env.a)
    assert r.status_code == 200, r.text


def test_definitive_rejection_refunds_both_counters(env):
    _consent(env)
    env.fake.exchange_error = PlaidError("INVALID_PUBLIC_TOKEN", "bad", status=400)
    assert _exchange(env).status_code == 502
    assert _slot_used(env) == 0 and _budget_used(env) == 0


@pytest.mark.parametrize("error", [
    PlaidError("PLAID_ERROR", "Plaid request failed", status=502), TimeoutError("read timed out"),
])
def test_non_definitive_failure_keeps_both_counters(env, error):
    _consent(env)
    env.fake.exchange_error = error
    assert _exchange(env).status_code == 502
    assert _slot_used(env) == 1 and _budget_used(env) == 1


def test_persist_failure_keeps_both_counters(env, monkeypatch):
    from sqlalchemy.orm import Session
    _consent(env)
    real = Session.commit

    def boom(self):
        if any(type(o).__name__ == "LinkedConnection" for o in self.dirty):
            raise RuntimeError("db down")
        return real(self)

    monkeypatch.setattr(Session, "commit", boom)
    r = _exchange(env)
    monkeypatch.setattr(Session, "commit", real)
    assert r.status_code == 500
    assert _slot_used(env) == 1 and _budget_used(env) == 1


def test_global_slots_full_leaves_user_budget_untouched(env, monkeypatch):
    from app.config import settings
    _consent(env)
    monkeypatch.setattr(settings, "PLAID_ITEM_LIMIT", 0)
    r = _exchange(env)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "slots_full"
    assert _budget_used(env) == 0


def test_delete_then_relink_hits_user_cap(env, limit):
    limit(2)
    _consent(env)
    for _ in range(2):
        r = _exchange(env)
        assert r.status_code == 200, r.text
        assert env.delete(f"/api/v1/linked/connections/{r.json()['connection_id']}", headers=env.a).status_code == 204
    r = _exchange(env)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "user_limit"
    assert _slot_used(env) == 2 and _budget_used(env) == 2
    assert len(env.fake.exchanged) == 2


# ---- production beta allowlist --------------------------------------------

@pytest.fixture
def production(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "PLAID_ENV", "production")
    monkeypatch.setattr(settings, "LINKED_BETA_USER_IDS", "")
    monkeypatch.setattr(settings, "ADMIN_EMAILS", "")
    return settings


def _beta_only(r):
    return r.status_code == 403 and r.json()["detail"] == {
        "code": "beta_only",
        "message": "Brokerage connections are in a limited beta. Your account does not have access yet.",
    }


def test_production_empty_list_blocks_non_admin_new_links(env, production):
    _consent(env)
    assert _beta_only(env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a))
    assert _beta_only(_exchange(env))
    assert env.fake.link_calls == [] and env.fake.exchanged == []
    assert _slot_used(env) == 0
    rows = env.get("/api/v1/linked/brokers", headers=env.a).json()
    assert rows and {b["status"] for b in rows} == {"waitlist"}
    assert {b["provider"] for b in rows} == {None}


def test_production_empty_list_allows_admin(env, production):
    production.ADMIN_EMAILS = "u1@example.com"
    _consent(env)
    assert env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a).status_code == 200
    assert _exchange(env).status_code == 200
    by = {b["slug"]: b["status"] for b in env.get("/api/v1/linked/brokers", headers=env.a).json()}
    assert by["schwab"] == "available"


def test_production_list_admits_only_listed_users(env, production):
    production.ADMIN_EMAILS = "u1@example.com"  # admin but not listed: blocked once a list exists
    production.LINKED_BETA_USER_IDS = " 2, x ,"
    _consent(env)
    _consent(env, headers=env.b)
    assert _beta_only(env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a))
    assert _beta_only(_exchange(env))
    assert env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.b).status_code == 200
    assert _exchange(env, headers=env.b).status_code == 200


def test_production_non_listed_user_keeps_existing_connection(env, production):
    _consent(env)
    cid = _seed_conn(env)
    assert len(env.get("/api/v1/linked/connections", headers=env.a).json()) == 1
    assert len(env.get("/api/v1/linked/holdings", headers=env.a).json()["holdings"]) == 2
    assert env.post(f"/api/v1/linked/connections/{cid}/sync", headers=env.a).status_code == 200
    assert env.post("/api/v1/linked/link", json={"connection_id": cid}, headers=env.a).status_code == 200
    assert env.delete(f"/api/v1/linked/connections/{cid}", headers=env.a).status_code == 204


def test_sandbox_open_to_everyone(env, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "PLAID_ENV", "sandbox")
    monkeypatch.setattr(settings, "LINKED_BETA_USER_IDS", "2")
    _consent(env)
    assert env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a).status_code == 200
    assert _exchange(env).status_code == 200


# ---- per-user rate limits -------------------------------------------------

def test_exchange_rate_limited_3_per_day(env, limit):
    limit(10)
    _consent(env)
    insts = ["ins_12", "ins_11", "ins_54", "ins_115"]
    codes = [_exchange(env, institution_id=i).status_code for i in insts]
    assert codes == [200, 200, 200, 429]
    r = _exchange(env, institution_id="ins_999")
    assert r.json()["detail"]["code"] == "rate_limited"
    assert len(env.fake.exchanged) == 3
    _consent(env, headers=env.b)
    assert _exchange(env, headers=env.b).status_code == 200  # per user


def test_new_link_rate_limited_10_per_hour(env):
    _consent(env)
    codes = [env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a).status_code
             for _ in range(11)]
    assert codes == [200] * 10 + [429]
    assert len(env.fake.link_calls) == 10


def test_consent_rate_limited_10_per_hour(env):
    for _ in range(10):
        _consent(env)
    r = env.post("/api/v1/linked/consent", json={"provider": "plaid", "copy_version": "2026-11-30"},
                 headers=env.a)
    assert r.status_code == 429 and r.json()["detail"]["code"] == "rate_limited"
    _consent(env, headers=env.b)


# ---- Plaid decides the institution ----------------------------------------

def test_item_get_institution_overrides_client(env):
    from app.services.linked.models import LinkedConnection
    _consent(env)
    env.fake.institution = ("ins_12", "Fidelity Investments")
    r = _exchange(env, institution_id="ins_tartan", institution_name="Tartan Bank", broker_slug="schwab")
    assert r.status_code == 200, r.text
    s = env.SL()
    row = s.execute(select(LinkedConnection)).scalar_one()
    assert (row.institution_id, row.institution_name, row.broker_slug) == ("ins_12", "Fidelity Investments",
                                                                           "fidelity")
    s.close()


def test_item_get_mismatch_without_name_uses_catalog_name(env):
    from app.services.linked.models import LinkedConnection
    _consent(env)
    env.fake.institution = ("ins_12", None)
    assert _exchange(env, institution_id="ins_tartan", institution_name="Tartan Bank").status_code == 200
    s = env.SL()
    row = s.execute(select(LinkedConnection)).scalar_one()
    assert row.institution_id == "ins_12" and row.institution_name == "Fidelity"
    s.close()


def test_item_get_failure_falls_back_to_client_values(env):
    from app.services.linked.models import LinkedConnection
    _consent(env)
    env.fake.institution_error = PlaidError("PLAID_ERROR", "down", status=500)
    assert _exchange(env, institution_id="ins_tartan", institution_name="Tartan Bank").status_code == 200
    s = env.SL()
    row = s.execute(select(LinkedConnection)).scalar_one()
    assert (row.institution_id, row.institution_name, row.broker_slug) == ("ins_tartan", "Tartan Bank", "other")
    s.close()


def test_item_get_reveals_duplicate_keeps_slot_and_budget(env):
    _consent(env)
    _seed_conn(env, inst="ins_12", name="Fidelity")
    env.fake.institution = ("ins_12", "Fidelity")
    r = _exchange(env, institution_id="ins_tartan", institution_name="Tartan Bank", broker_slug="schwab")
    assert r.status_code == 409
    assert r.json()["detail"] == {"code": "already_linked", "message": "Fidelity is already linked."}
    assert env.fake.removed == [RAW_TOKEN]  # the new Item is removed at Plaid
    assert _slot_used(env) == 1 and _budget_used(env) == 1  # Plaid counted it
    assert [x.institution_id for x in _conn_rows(env)] == ["ins_12"]  # placeholder gone
    assert _pending_removals(env) == []


def test_item_get_duplicate_with_failed_removal_records_pending_removal(env, caplog):
    _consent(env)
    _seed_conn(env, inst="ins_12", name="Fidelity")
    env.fake.institution = ("ins_12", "Fidelity")
    env.fake.remove_error = TimeoutError("x")
    with caplog.at_level("DEBUG"):
        r = _exchange(env, institution_id="ins_tartan")
    assert r.status_code == 409
    rows = _pending_removals(env)
    assert len(rows) == 1 and rows[0].provider_item_id == "item-1" and rows[0].provider == "plaid"
    assert crypto.open_(rows[0].credential_enc) == RAW_TOKEN
    assert RAW_TOKEN not in caplog.text and rows[0].credential_enc not in caplog.text
    assert "item-1" in caplog.text


def test_item_get_pending_row_of_real_institution_hits_unique_key(env):
    from app.services.linked.models import LinkedConnection
    _consent(env)
    s = env.SL()
    s.add(LinkedConnection(id="pend-x", user_id=1, provider="plaid", provider_item_id="pending:y",
                           credential_enc="", institution_id="ins_12", broker_slug="fidelity", status="pending"))
    s.commit()
    s.close()
    env.fake.institution = ("ins_12", "Fidelity")
    r = _exchange(env, institution_id="ins_tartan")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "already_linked"
    assert env.fake.removed == [RAW_TOKEN]
    assert _slot_used(env) == 1 and _budget_used(env) == 1


def test_precheck_duplicate_names_the_institution(env):
    _consent(env)
    _seed_conn(env, inst="ins_vg", slug="vanguard", name="Vanguard")
    r = _exchange(env, institution_id="ins_vg", broker_slug="vanguard")
    assert r.status_code == 409
    assert r.json()["detail"] == {"code": "already_linked", "message": "Vanguard is already linked."}


# ---- consent version ------------------------------------------------------

def test_consent_other_version_422(env):
    r = env.post("/api/v1/linked/consent", json={"provider": "plaid", "copy_version": "2025-01-01"},
                 headers=env.a)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "consent_outdated"


def test_old_consent_version_does_not_count(env):
    from app.services.linked.models import LinkConsent
    s = env.SL()
    s.add(LinkConsent(user_id=1, provider="plaid", copy_version="v1"))
    s.commit()
    s.close()
    r = env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a)
    assert r.status_code == 428
    assert _exchange(env).status_code == 428


def test_consent_upserts_one_row(env):
    from app.services.linked.models import LinkConsent
    _consent(env)
    s = env.SL()
    first = s.execute(select(LinkConsent)).scalar_one()
    first_id, first_at = first.id, first.accepted_at
    s.close()
    _consent(env)
    s = env.SL()
    rows = s.execute(select(LinkConsent)).scalars().all()
    assert len(rows) == 1 and rows[0].id == first_id
    assert rows[0].accepted_at >= first_at
    s.close()
    _consent(env, headers=env.b)
    s = env.SL()
    assert len(s.execute(select(LinkConsent)).scalars().all()) == 2
    s.close()


def test_consent_unique_constraint():
    from app.services.linked.models import LinkConsent
    names = {c.name for c in LinkConsent.__table__.constraints}
    assert "uq_link_consent_user_provider_version" in names


# ---- response headers and as_of -------------------------------------------

@pytest.mark.parametrize("path", ["/api/v1/linked/holdings", "/api/v1/linked/transactions",
                                  "/api/v1/linked/connections"])
def test_private_responses_not_cached(env, path):
    _seed_conn(env)
    r = env.get(path, headers=env.a)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"


def test_holdings_as_of_is_newest_successful_sync(env):
    from app.services.linked.models import LinkedConnection
    assert env.get("/api/v1/linked/holdings", headers=env.a).json()["as_of"] is None
    a = _seed_conn(env)
    b = _seed_conn(env, inst="ins_11", item="item-2", slug="schwab")
    other = _seed_conn(env, user_id=2, inst="ins_54", item="item-3", slug="robinhood")
    assert env.get("/api/v1/linked/holdings", headers=env.a).json()["as_of"] is None
    s = env.SL()
    s.get(LinkedConnection, a).last_synced_at = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    s.get(LinkedConnection, b).last_synced_at = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
    s.get(LinkedConnection, other).last_synced_at = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
    s.commit()
    s.close()
    as_of = env.get("/api/v1/linked/holdings", headers=env.a).json()["as_of"]
    assert datetime.fromisoformat(as_of) == datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)


# ---- fix wave 3 -----------------------------------------------------------

def _fail_second_broker_lookup(env, monkeypatch):
    real = env.api.broker_for_institution
    calls = {"n": 0}

    def flaky(provider, institution_id):
        calls["n"] += 1
        if calls["n"] >= 2:  # the first call builds the placeholder; later ones run after the exchange
            raise RuntimeError("db hiccup")
        return real(provider, institution_id)

    monkeypatch.setattr(env.api, "broker_for_institution", flaky)


def test_failure_after_exchange_removes_item_and_keeps_counts(env, monkeypatch):
    _consent(env)
    env.fake.institution = ("ins_12", "Fidelity")
    _fail_second_broker_lookup(env, monkeypatch)
    r = _exchange(env, institution_id="ins_tartan")
    assert r.status_code == 500 and r.json()["detail"]["code"] == "persist_failed"
    assert env.fake.removed == [RAW_TOKEN]
    assert _conn_rows(env) == []  # placeholder dropped
    assert _slot_used(env) == 1 and _budget_used(env) == 1  # Plaid counted it
    assert _pending_removals(env) == []


def test_failure_after_exchange_with_failed_removal_records_it(env, monkeypatch, caplog):
    _consent(env)
    env.fake.institution = ("ins_12", "Fidelity")
    env.fake.remove_error = TimeoutError("x")
    _fail_second_broker_lookup(env, monkeypatch)
    with caplog.at_level("DEBUG"):
        r = _exchange(env, institution_id="ins_tartan")
    assert r.status_code == 500
    rows = _pending_removals(env)
    assert len(rows) == 1 and rows[0].provider_item_id == "item-1"
    assert crypto.open_(rows[0].credential_enc) == RAW_TOKEN
    assert _conn_rows(env) == []
    assert RAW_TOKEN not in caplog.text


def test_refused_exchanges_do_not_spend_the_rate_limit(env, limit, monkeypatch):
    from app.config import settings
    limit(1)
    assert _exchange(env).status_code == 428  # no consent
    _consent(env)
    _seed_conn(env, inst="ins_12", name="Fidelity")
    assert _exchange(env).status_code == 409  # duplicate
    monkeypatch.setattr(settings, "PLAID_ITEM_LIMIT", 0)
    assert _exchange(env, institution_id="ins_11").json()["detail"]["code"] == "slots_full"
    monkeypatch.setattr(settings, "PLAID_ITEM_LIMIT", 10)
    assert _exchange(env, institution_id="ins_11").status_code == 200  # first real attempt
    assert _exchange(env, institution_id="ins_54").json()["detail"]["code"] == "user_limit"
    limit(10)
    assert _exchange(env, institution_id="ins_54").status_code == 200
    assert env.fake.exchanged == ["public-sandbox-x"] * 2


def test_failed_real_exchanges_still_count(env, limit):
    limit(10)
    _consent(env)
    env.fake.exchange_error = TimeoutError("read timed out")
    codes = [_exchange(env, institution_id=i).status_code for i in ("ins_12", "ins_11", "ins_54")]
    assert codes == [502, 502, 502]
    env.fake.exchange_error = None
    r = _exchange(env, institution_id="ins_115")
    assert r.status_code == 429 and len(env.fake.exchanged) == 3


def test_refused_new_links_do_not_spend_the_rate_limit(env, limit):
    for _ in range(11):  # no consent yet
        assert env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a).status_code == 428
    _consent(env)
    _seed_conn(env)
    for _ in range(11):  # duplicate
        assert env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a).status_code == 409
    limit(0)
    for _ in range(11):
        r = env.post("/api/v1/linked/link", json={"broker_slug": "schwab"}, headers=env.a)
        assert r.json()["detail"]["code"] == "user_limit"
    limit(2)
    assert env.post("/api/v1/linked/link", json={"broker_slug": "schwab"}, headers=env.a).status_code == 200
    assert len(env.fake.link_calls) == 1


def test_beta_ids_ignore_non_ascii_digits(env, production):
    production.LINKED_BETA_USER_IDS = "², 1 ,٣"
    _consent(env)
    assert env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.a).status_code == 200
    assert _beta_only(env.post("/api/v1/linked/link", json={"broker_slug": "fidelity"}, headers=env.b))
    production.LINKED_BETA_USER_IDS = "²"  # nothing valid listed: admins only, never a 500
    assert env.get("/api/v1/linked/brokers", headers=env.b).status_code == 200
    assert _beta_only(_exchange(env, headers=env.b))
