"""MLOps is for signed-in accounts only.

Every endpoint whose data feeds the /mlops page (desktop and phone) must answer
401 to an anonymous caller and serve a signed-in user. The machine-to-machine
callbacks on ``ml_runs.internal_router`` (Batch, CI, shadow scorer) are not
page data: they authenticate with ``X-ML-Callback-Secret`` and stay as they are.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# GET endpoints the /mlops page and MobileMLOps fetch (frontend/src/app/mlops,
# frontend/src/components/layout/MobileMLOps.tsx, frontend/src/components/mlops,
# frontend/src/lib/mlopsStatus.ts, frontend/src/lib/mlGovernance.ts).
PAGE_GETS = [
    "/api/v1/mlops/status",
    "/api/v1/mlops/overview",
    "/api/v1/mlops/models",
    "/api/v1/mlops/features/symbols",
    "/api/v1/mlops/monitoring/alerts",
    "/api/v1/mlops/monitoring/performance?model_name=lstm_h1&window_days=30",
    "/api/v1/mlops/monitoring/drift/AAPL",
    "/api/v1/mlops/governance/summary",
    "/api/v1/mlops/governance/lineage?model=lstm_h7",
    "/api/v1/mlops/governance/proposals",
    "/api/v1/internal/ml/dashboard",
    "/api/v1/internal/ml/health",
    "/api/v1/internal/ml/metrics/summary?days=7",
    "/api/v1/internal/ml/runs?limit=20",
    "/api/v1/internal/ml/runs/00000000-0000-0000-0000-000000000000",
    "/api/v1/internal/ml/runs/00000000-0000-0000-0000-000000000000/shards",
    "/api/v1/internal/ml/models/versions",
    "/api/v1/internal/ml/symbols/AAPL/history",
    "/api/v1/internal/ml/config/effective",
    "/api/v1/internal/ml/stream",
]

# Actions the page offers (admin-only on top of sign-in).
PAGE_POSTS = [
    "/api/v1/internal/ml/runs/nightly/trigger",
    "/api/v1/internal/ml/runs/backfill",
    "/api/v1/internal/ml/shards/plan",
    "/api/v1/internal/ml/runs/00000000-0000-0000-0000-000000000000/register-staging",
    "/api/v1/internal/ml/models/versions/v1/promote",
    "/api/v1/internal/ml/models/versions/v1/archive",
    "/api/v1/mlops/governance/proposals/p1/approve",
    "/api/v1/mlops/governance/proposals/p1/reject",
]


def _app() -> FastAPI:
    from app.api import ml_runs, mlops

    app = FastAPI()
    app.include_router(mlops.router, prefix="/api/v1")
    app.include_router(mlops.governance_router, prefix="/api/v1")
    app.include_router(ml_runs.router, prefix="/api/v1")
    app.include_router(ml_runs.internal_router, prefix="/api/v1")
    return app


def _depends_on(route: APIRoute, fn) -> bool:
    stack = [route.dependant]
    while stack:
        d = stack.pop()
        if d.call is fn:
            return True
        stack.extend(d.dependencies)
    return False


@pytest.fixture
def anon():
    # Anonymous requests are rejected by the JWT guard before any DB session
    # is opened, so no database is wired here on purpose: a route that skipped
    # the guard would fail loudly instead of passing.
    return TestClient(_app())


@pytest.mark.parametrize("path", PAGE_GETS)
def test_page_reads_reject_anonymous(anon, path):
    assert anon.get(path).status_code == 401


@pytest.mark.parametrize("path", PAGE_GETS)
def test_page_reads_reject_a_bad_token(anon, path):
    r = anon.get(path, headers={"Authorization": "Bearer not-a-jwt"})
    assert r.status_code == 401


@pytest.mark.parametrize("path", PAGE_POSTS)
def test_page_actions_reject_anonymous(anon, path):
    assert anon.post(path, json={}).status_code == 401


def test_every_user_facing_mlops_route_requires_sign_in():
    """Guards new routes: anything on the page routers must depend on require_auth."""
    from app.api import ml_runs, mlops
    from app.api.auth import require_auth

    routers = {"mlops.router": mlops.router, "mlops.governance_router": mlops.governance_router,
               "ml_runs.router": ml_runs.router}
    missing = [f"{name} {sorted(r.methods)} {r.path}"
               for name, router in routers.items()
               for r in router.routes if isinstance(r, APIRoute) and not _depends_on(r, require_auth)]
    assert not missing, f"MLOps routes reachable without sign-in: {missing}"


def test_machine_callbacks_are_secret_gated_not_page_data():
    """internal_router is Batch/CI only; none of its paths are fetched by the page."""
    from app.api import ml_runs

    paths = {r.path for r in ml_runs.internal_router.routes if isinstance(r, APIRoute)}
    page_paths = {p.split("?")[0].removeprefix("/api/v1") for p in PAGE_GETS + PAGE_POSTS}
    assert paths, "expected the machine callback routes to exist"
    assert not (paths & page_paths)


# ── Signed in ────────────────────────────────────────────────────────────────

@pytest.fixture
def signed_in(monkeypatch):
    from app.api.auth import create_access_token
    from app.db.database import Base, get_db
    from app.models.ml_training import ModelVersion, TrainingArtifact, TrainingRun, TrainingShard
    from app.models.user import User

    class FakeCache:
        async def get(self, key):
            return None

        async def set(self, key, value, ttl=60):
            return None

    import app.services.redis_cache_service as rcs
    monkeypatch.setattr(rcs, "cache_service", FakeCache())

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=eng, tables=[
        User.__table__, TrainingRun.__table__, TrainingShard.__table__,
        TrainingArtifact.__table__, ModelVersion.__table__,
    ])
    SL = sessionmaker(bind=eng)
    s = SL()
    s.add(User(id=1, email="member@example.com", username="member", is_verified=True))
    s.commit()
    s.close()

    def _db():
        d = SL()
        try:
            yield d
        finally:
            d.close()

    app = _app()
    app.dependency_overrides[get_db] = _db
    c = TestClient(app)
    c.hdrs = {"Authorization": f"Bearer {create_access_token(1)}"}
    return c


@pytest.mark.parametrize("path", [
    "/api/v1/mlops/status",
    "/api/v1/internal/ml/runs?limit=20",
    "/api/v1/internal/ml/models/versions",
])
def test_page_reads_serve_a_signed_in_user(signed_in, path):
    r = signed_in.get(path, headers=signed_in.hdrs)
    assert r.status_code == 200, r.text
    assert "no-store" in r.headers.get("cache-control", "")  # never replayed to anonymous callers


def test_session_cookie_is_accepted_like_the_bearer_header(signed_in):
    """The browser sends the httpOnly cookie (credentials: 'include'), not a header."""
    from app.api.auth import create_access_token
    from app.auth.jwt import COOKIE_NAME

    signed_in.cookies.set(COOKIE_NAME, create_access_token(1))
    assert signed_in.get("/api/v1/internal/ml/runs?limit=20").status_code == 200


def test_governance_is_signed_in_and_admin(signed_in):
    """Governance panels additionally need an admin; a plain member gets 403, not data."""
    assert signed_in.get("/api/v1/mlops/governance/summary", headers=signed_in.hdrs).status_code == 403
