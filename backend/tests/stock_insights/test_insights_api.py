"""HTTP layer: research ai-insights and the brief read carry the same structured document.
No network: sync, model and calendars are never reached (parser version is current)."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.models.edgar import CompanyEDGAR, FinancialStatement
from app.models.symbol import Symbol
from app.services import ai_guard
from app.services.stock_insights.schema import SECTION_IDS
from si_helpers import sample_rows

FIELDS = {c.name for c in FinancialStatement.__table__.columns}


@pytest.fixture
def db():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng, tables=[Symbol.__table__, CompanyEDGAR.__table__, FinancialStatement.__table__])
    s = sessionmaker(bind=eng)()
    s.add_all([Symbol(id=1, symbol="EXM", name="Example Corp", asset_type="Equity"),
               Symbol(id=2, symbol="SPY", name="SPDR S&P 500 ETF Trust", asset_type="ETF")])
    s.add(CompanyEDGAR(symbol_id=1, cik="320193", company_name="Example Corp", sic_description="Computers"))
    for r in sample_rows():
        s.add(FinancialStatement(symbol_id=1, cik="320193", **{k: v for k, v in r.items() if k in FIELDS}))
    s.commit()
    yield s
    s.close()


@pytest.fixture
def client(db, monkeypatch):
    from app.api import briefs, research
    from app.api.auth import get_current_user
    from app.db.database import get_db
    store = {}
    monkeypatch.setattr(ai_guard, "cache_get", lambda k, persistent=False: store.get(k))
    monkeypatch.setattr(ai_guard, "cache_set", lambda k, v, ttl=None, persistent=False: store.__setitem__(k, v))
    app = FastAPI()
    app.include_router(research.router)
    app.include_router(briefs.router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: None
    return TestClient(app)


def test_signed_out_research_is_preview_with_legacy_fields(client):
    r = client.get("/api/v1/research/EXM/ai-insights")
    d = r.json()
    assert r.status_code == 200 and r.headers["cache-control"] == "private, no-store"
    assert d["status"] == "ok" and d["access"]["level"] == "preview" and d["requires_login"] is True
    assert [s["id"] for s in d["sections"]] == list(SECTION_IDS)
    assert d["ticker"] == "EXM" and "Revenue" in d["insights"]
    assert d["generator"]["kind"] == "data" and d["as_of"] == "2026-08-01" and d["sources"]


@pytest.mark.parametrize("sym,reason", [("SPY", "not_company"), ("NOPE", "unknown_symbol"),
                                        ("BAD<script>", "unknown_symbol")])
def test_unavailable_symbols_are_200_with_reason(client, sym, reason):
    r = client.get(f"/api/v1/research/{sym}/ai-insights")
    assert r.status_code == 200 and r.json()["unavailable_reason"] == reason
    assert [s["id"] for s in r.json()["sections"]] == list(SECTION_IDS)


def test_brief_read_carries_insights_preview(client):
    body = client.get("/api/v1/briefs/EXM").json()
    assert body["status"] == "none"
    assert body["insights"]["access"]["level"] == "preview"
    assert client.get("/api/v1/briefs/SPY").json()["insights"] is None
