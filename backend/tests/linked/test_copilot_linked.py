import asyncio
import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.services.copilot import linked_tools, planner, tools
from app.services.copilot.registry import FactRegistry

AS_OF = datetime(2026, 11, 29, 21, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setattr(settings, "LINKED_ENABLED", True)
    monkeypatch.setattr(settings, "PLAID_CLIENT_ID", "client-id")
    monkeypatch.setattr(settings, "PLAID_SECRET", "secret")
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", Fernet.generate_key().decode())


@pytest.fixture
def factory():
    from app.db.database import Base
    from app.models.user import User
    from app.services.linked import models as m

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=eng, tables=[
        User.__table__, m.LinkedConnection.__table__, m.LinkedAccount.__table__,
        m.LinkedHolding.__table__, m.LinkedTransaction.__table__,
    ])
    maker = sessionmaker(bind=eng)
    s = maker()
    for uid in (1, 2, 3):
        s.add(User(id=uid, email=f"u{uid}@example.com", username=f"u{uid}", is_verified=True,
                   created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1)))
    s.commit()
    s.close()
    return maker


def _conn(db, user_id, status="active", inst="ins_1", synced=None):
    from app.services.linked.models import LinkedConnection
    c = LinkedConnection(user_id=user_id, provider="plaid", provider_item_id=f"item-{user_id}-{inst}",
                         credential_enc="sealed", institution_id=inst,
                         institution_name="Secret Brokerage Inc", status=status, last_synced_at=synced)
    db.add(c)
    db.flush()
    return c


def _acct(db, conn, name="Joint Brokerage 1234", cash=100.0):
    from app.services.linked.models import LinkedAccount
    a = LinkedAccount(connection_id=conn.id, provider_account_id=f"pa-{name}", name=name, cash_value=cash,
                      total_value=999.0)
    db.add(a)
    db.flush()
    return a


def _hold(db, acct, symbol, mv, qty=1.0, cost=None, name=None, typ="equity", as_of=AS_OF):
    from app.services.linked.models import LinkedHolding
    db.add(LinkedHolding(account_id=acct.id, symbol=symbol, display_name=name or f"{symbol} Inc",
                         security_type=typ, quantity=qty, market_value=mv, cost_basis=cost, as_of=as_of))


def _call(factory, user_id):
    plugins = linked_tools.linked_plugins(user_id, factory)
    return asyncio.run(plugins["get_my_linked_holdings"]["handler"](None, {}))


def test_tool_returns_only_current_users_holdings(factory):
    db = factory()
    a1 = _acct(db, _conn(db, 1))
    a2 = _acct(db, _conn(db, 2), name="Other")
    _hold(db, a1, "AAPL", 300.0)
    _hold(db, a2, "TSLA", 900.0)
    db.commit()
    db.close()
    facts, payload = _call(factory, 1)
    assert [h["symbol"] for h in payload["holdings"]] == ["AAPL"]
    assert "TSLA" not in json.dumps(payload)
    assert [f.id for f in facts if f.kind == "linked_holding"] == ["linked:AAPL"]


def test_tool_payload_excludes_account_names_and_ids(factory):
    db = factory()
    conn = _conn(db, 1)
    a = _acct(db, conn)
    _hold(db, a, "AAPL", 300.0, cost=250.0)
    db.commit()
    ids = [conn.id, a.id, conn.provider_item_id]
    db.close()
    facts, payload = _call(factory, 1)
    blob = json.dumps(payload) + json.dumps([f.model_dump() for f in facts])
    for secret in ("Joint Brokerage", "1234", "Secret Brokerage", "plaid", "sealed", *ids):
        assert secret not in blob
    assert set(payload) == {"connected", "needs_reconnect", "as_of", "totals", "holdings"}
    assert set(payload["holdings"][0]) == {"symbol", "name", "type", "quantity", "market_value", "weight_pct",
                                           "cost_basis"}
    assert set(payload["totals"]) == {"market_value", "cash_value", "positions"}


def test_not_connected_returns_connected_false(factory):
    _, payload = _call(factory, 3)
    assert payload["connected"] is False
    assert payload["holdings"] == [] and payload["as_of"] is None
    assert payload["needs_reconnect"] is False


def test_anonymous_or_disabled_gets_no_plugin(factory, monkeypatch):
    assert linked_tools.linked_plugins(None, factory) == {}
    monkeypatch.setattr(settings, "LINKED_ENABLED", False)
    assert linked_tools.linked_plugins(1, factory) == {}


def test_not_ready_gets_no_plugin(factory, monkeypatch):
    assert linked_tools.linked_plugins(1, factory) != {}
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", "")
    assert linked_tools.linked_plugins(1, factory) == {}


def test_weights_sum_to_100(factory):
    db = factory()
    a = _acct(db, _conn(db, 1))
    for sym, mv in (("AAPL", 333.33), ("MSFT", 333.33), ("NVDA", 333.34), ("GOOG", 1.0)):
        _hold(db, a, sym, mv)
    db.commit()
    db.close()
    _, payload = _call(factory, 1)
    assert abs(sum(h["weight_pct"] for h in payload["holdings"]) - 100) <= 0.05
    mvs = [h["market_value"] for h in payload["holdings"]]
    assert mvs == sorted(mvs, reverse=True)


def test_same_symbol_across_accounts_is_aggregated(factory):
    db = factory()
    c = _conn(db, 1)
    a1, a2 = _acct(db, c, "A"), _acct(db, c, "B")
    _hold(db, a1, "AAPL", 100.0, qty=1, cost=80.0)
    _hold(db, a2, "AAPL", 200.0, qty=2, cost=None)
    _hold(db, a1, "MSFT", 50.0, qty=1, cost=40.0)
    db.commit()
    db.close()
    _, payload = _call(factory, 1)
    rows = {h["symbol"]: h for h in payload["holdings"]}
    assert rows["AAPL"]["quantity"] == 3 and rows["AAPL"]["market_value"] == 300.0
    assert rows["AAPL"]["cost_basis"] is None
    assert rows["MSFT"]["cost_basis"] == 40.0


def test_excluded_rows_still_count_in_totals_and_cap_is_50(factory):
    db = factory()
    a = _acct(db, _conn(db, 1), cash=25.0)
    _hold(db, a, None, 500.0, typ="option")            # no ticker: excluded from list
    _hold(db, a, "NOMV", None)                         # null market value: excluded
    for i in range(60):
        _hold(db, a, f"S{i:02d}", 10.0 + i)
    db.commit()
    db.close()
    _, payload = _call(factory, 1)
    assert len(payload["holdings"]) == 50
    assert payload["totals"]["market_value"] == pytest.approx(500.0 + sum(10.0 + i for i in range(60)))
    assert payload["totals"]["cash_value"] == 25.0
    assert payload["totals"]["positions"] == 62
    assert abs(sum(h["weight_pct"] for h in payload["holdings"]) - 100) <= 0.05


def test_needs_reconnect_only_status_exposed(factory):
    db = factory()
    a = _acct(db, _conn(db, 1, status="login_required"))
    _hold(db, a, "AAPL", 10.0)
    db.commit()
    db.close()
    _, payload = _call(factory, 1)
    assert payload["connected"] is True and payload["needs_reconnect"] is True
    assert "login_required" not in json.dumps(payload)


def test_spec_text_and_registry_grounding(factory):
    db = factory()
    a = _acct(db, _conn(db, 1))
    _hold(db, a, "AAPL", 300.0, qty=1.5)
    db.commit()
    db.close()
    plugins = linked_tools.linked_plugins(1, factory)
    desc = plugins["get_my_linked_holdings"]["spec"]["description"].lower()
    assert "read-only" in desc and "top 10" in desc and "analyze_portfolio_risk" in desc
    assert "recommend" not in desc.replace("never recommend", "")
    ex = tools.ToolExecutor(None, FactRegistry(), None, {}, None, extra=plugins)
    block, facts, is_err = asyncio.run(ex.run("get_my_linked_holdings", {}))
    assert not is_err and "linked:AAPL" in ex.registry
    assert ex.registry.get("linked:AAPL").market_value == 300.0
    assert "get_my_linked_holdings" in tools.PORTFOLIO_TOOLS


def test_planner_routes_my_holdings_to_portfolio_profile():
    for msg in ("what are my holdings", "How is my portfolio doing", "what do I own", "check my account"):
        assert tools.select_tool_profile(msg, False) == "portfolio", msg


def test_existing_portfolio_phrase_still_routes():
    assert tools.select_tool_profile("portfolio correlation of AAPL and MSFT", False) == "portfolio"
    keys = {c.key for c in planner.CAPABILITIES
            if __import__("re").search(c.pattern, "diversification of a portfolio", __import__("re").I)}
    assert "portfolio" in keys
    assert tools.select_tool_profile("what is AAPL beta", False) == "core"


def test_pending_placeholder_is_not_connected(factory):
    db = factory()
    _conn(db, 1, status="pending")
    db.commit()
    db.close()
    facts, payload = _call(factory, 1)
    assert payload["connected"] is False and payload["holdings"] == []
    assert facts == []


def test_quoted_totals_are_grounded(factory):
    from app.services.copilot.postcheck import run_postcheck
    db = factory()
    a = _acct(db, _conn(db, 1), cash=150.25)
    _hold(db, a, "AAPL", 300.0)
    _hold(db, a, "MSFT", 512.34)
    db.commit()
    db.close()
    ex = tools.ToolExecutor(None, FactRegistry(), None, {}, None, extra=linked_tools.linked_plugins(1, factory))
    asyncio.run(ex.run("get_my_linked_holdings", {}))
    totals = ex.registry.get("linked:totals")
    assert (totals.market_value, totals.cash_value, totals.positions) == (812.34, 150.25, 2)
    text = "Your linked holdings are worth $812.34 in total, with $150.25 in cash."
    assert "(unverified)" not in run_postcheck(text, ex.registry).text
    assert "(unverified)" in run_postcheck("They are worth $999.99.", ex.registry).text


def test_as_of_falls_back_to_last_sync_not_now(factory):
    synced = datetime(2026, 11, 20, 14, 0, tzinfo=timezone.utc)
    db = factory()
    a = _acct(db, _conn(db, 1, synced=synced))
    _hold(db, a, "AAPL", 300.0, as_of=None)
    db.commit()
    db.close()
    facts, payload = _call(factory, 1)
    assert payload["as_of"] is not None and payload["as_of"].startswith("2026-11-20T14:00")
    assert all(f.as_of == payload["as_of"] for f in facts)
