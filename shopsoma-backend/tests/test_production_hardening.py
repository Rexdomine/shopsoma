from pathlib import Path
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
import pytest
from fastapi import FastAPI

from app.core.config import Settings
from app.core.config import settings
from app.core.database import get_db
from app.api.dependencies import get_current_active_user
from app.main import app as main_app
from app.middleware.rate_limit import RateLimitMiddleware
from app.models.user import UserRole

SEED_MUTATIONS = (
    ("POST", "/api/v1/seed/test-vendor"),
    ("POST", "/api/v1/seed/test-product"),
    ("POST", "/api/v1/seed/initialize"),
    ("DELETE", "/api/v1/seed/reset"),
    ("POST", "/api/v1/seed/update-categories"),
    ("POST", "/api/v1/admin/seed-database"),
)


@pytest.fixture
def seed_db_spy(monkeypatch):
    calls = []

    async def override_db():
        calls.append("db_dependency")
        yield SimpleNamespace()

    monkeypatch.setitem(main_app.dependency_overrides, get_db, override_db)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "environment,enabled",
    [
        ("production", False),
        ("production", True),
        (" PRODUCTION ", True),
        ("staging", False),
        ("development", False),
        ("unknown", True),
    ],
)
async def test_http_seed_mutations_fail_closed(
    environment, enabled, monkeypatch, seed_db_spy
):
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    monkeypatch.setattr(settings, "ENABLE_HTTP_SEED_ENDPOINTS", enabled)

    async with AsyncClient(
        transport=ASGITransport(app=main_app), base_url="http://test"
    ) as client:
        for method, path in SEED_MUTATIONS:
            assert (await client.request(method, path)).status_code == 404

    assert seed_db_spy == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [None, UserRole.CUSTOMER, UserRole.VENDOR])
async def test_enabled_staging_seed_mutations_require_admin(
    role, monkeypatch, seed_db_spy
):
    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    monkeypatch.setattr(settings, "ENABLE_HTTP_SEED_ENDPOINTS", True)
    if role is not None:

        async def active_user():
            return SimpleNamespace(role=role, is_active=True)

        monkeypatch.setitem(
            main_app.dependency_overrides, get_current_active_user, active_user
        )

    async with AsyncClient(
        transport=ASGITransport(app=main_app), base_url="http://test"
    ) as client:
        for method, path in SEED_MUTATIONS:
            assert (await client.request(method, path)).status_code == 403


@pytest.mark.asyncio
async def test_seed_get_requests_never_create_records(monkeypatch, seed_db_spy):
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "ENABLE_HTTP_SEED_ENDPOINTS", True)

    async with AsyncClient(
        transport=ASGITransport(app=main_app), base_url="http://test"
    ) as client:
        for path in ("/api/v1/seed/test-vendor", "/api/v1/seed/test-product"):
            assert (await client.get(path)).status_code == 405

    assert seed_db_spy == []


@pytest.mark.asyncio
async def test_explicitly_enabled_staging_admin_can_reach_seed_handler(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    monkeypatch.setattr(settings, "ENABLE_HTTP_SEED_ENDPOINTS", True)
    queries = []

    class SeedDB:
        async def execute(self, query):
            queries.append(query)
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    async def override_db():
        yield SeedDB()

    async def active_admin():
        return SimpleNamespace(role=UserRole.ADMIN, is_active=True)

    monkeypatch.setitem(main_app.dependency_overrides, get_db, override_db)
    monkeypatch.setitem(
        main_app.dependency_overrides, get_current_active_user, active_admin
    )

    async with AsyncClient(
        transport=ASGITransport(app=main_app), base_url="http://test"
    ) as client:
        response = await client.post("/api/v1/seed/test-product")

    assert response.status_code == 200
    assert response.json()["status"] == "error"
    assert len(queries) == 1


@pytest.mark.asyncio
async def test_database_status_requires_admin(seed_db_spy):
    async with AsyncClient(
        transport=ASGITransport(app=main_app), base_url="http://test"
    ) as client:
        response = await client.get("/api/v1/admin/database-status")

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_api_health_does_not_expose_key_preview():
    async with AsyncClient(
        transport=ASGITransport(app=main_app),
        base_url="http://test",
    ) as client:
        response = await client.get("/api/v1/health")

    assert response.status_code == 200
    payload = response.json()
    assert "paystack_key_preview" not in payload
    assert "paystack_configured" not in payload
    assert "stripe_configured" not in payload
    assert "storage_backend" not in payload


@pytest.mark.asyncio
async def test_rate_limit_middleware_returns_429_after_threshold():
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, rate_limit=2, window_seconds=60)

    @app.post("/api/v1/auth/login")
    async def login():
        return {"ok": True}

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as test_client:
        first = await test_client.post("/api/v1/auth/login")
        second = await test_client.post("/api/v1/auth/login")
        third = await test_client.post("/api/v1/auth/login")

    assert first.status_code == 200
    assert second.status_code == 200
    assert third.status_code == 429
    assert third.headers["retry-after"] == "60"
    assert third.json()["detail"].startswith("Rate limit exceeded")


@pytest.mark.asyncio
async def test_options_preflight_does_not_consume_rate_limit_quota():
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, rate_limit=1, window_seconds=60)

    @app.options("/api/v1/auth/login")
    async def preflight():
        return {"ok": True}

    @app.post("/api/v1/auth/login")
    async def login():
        return {"ok": True}

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as test_client:
        first_preflight = await test_client.options("/api/v1/auth/login")
        second_preflight = await test_client.options("/api/v1/auth/login")
        post_request = await test_client.post("/api/v1/auth/login")

    assert first_preflight.status_code == 200
    assert second_preflight.status_code == 200
    assert post_request.status_code == 200


def test_settings_reject_local_storage_outside_development_without_override():
    with pytest.raises(ValueError, match="USE_LOCAL_STORAGE"):
        Settings(
            SECRET_KEY="test-secret",
            DATABASE_URL="postgresql://user:***@localhost:5432/shopsoma_db",
            ENVIRONMENT="staging",
            USE_LOCAL_STORAGE=True,
            ALLOW_LOCAL_STORAGE_IN_NON_DEV=False,
        )


def test_backend_ci_uses_supported_python_runtime():
    workflow = (
        Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
    ).read_text()

    assert "python-version: '3.11'" in workflow
