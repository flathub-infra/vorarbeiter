import os
import uuid
from contextlib import asynccontextmanager, contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# Force SQLite for tests
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"

import app.utils.flat_manager as flat_manager_module
import app.utils.github as github_module
from app.config import settings
from app.database import engine as app_engine
from app.main import app
from app.models import Base
from app.services import recovery


@pytest.fixture(scope="session", autouse=True)
def override_settings():
    with (
        patch.object(settings, "database_url", "sqlite+aiosqlite:///:memory:"),
        patch.object(settings, "flat_manager_url", "https://hub.flathub.org"),
        patch.object(settings, "flat_manager_token", "test_flat_manager_token"),
    ):
        yield


@pytest.fixture(autouse=True)
def reset_github_clients():
    github_module._github_client = None
    github_module._github_actions_client = None
    flat_manager_module._client = None
    yield
    github_module._github_client = None
    github_module._github_actions_client = None
    flat_manager_module._client = None


@pytest.fixture(autouse=True)
def deferred(request):
    if "connector" in request.fixturenames:
        yield None
        return
    stub = AsyncMock(return_value=True)
    with (
        patch("app.pipelines.build.defer", stub),
        patch("app.services.recovery.defer", stub),
        patch("app.routes.webhooks.defer", stub),
        patch("app.services.permission_assessment.defer", stub),
        patch("app.services.flat_manager_events.defer", stub),
        patch("app.services.publishing.defer", stub),
        patch("app.services.merge.defer", stub),
    ):
        yield stub


async def finish_deferred_build(build, deferred):
    kwargs = deferred.await_args.kwargs
    await build.finish_build(
        uuid.UUID(kwargs["pipeline_id"]),
        kwargs["status_value"],
        kwargs["infrastructure_cancellation"],
    )


@pytest.fixture
def mock_db():
    """Create a mock database session."""
    return AsyncMock(spec=AsyncSession)


@pytest_asyncio.fixture(scope="function")
async def _real_db_session_generator():
    """(Internal) Provide a session maker after setting up/tearing down the DB."""
    async with app_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = async_sessionmaker(bind=app_engine, expire_on_commit=False)

    try:
        yield session_maker
    finally:
        async with app_engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(scope="function")
def db_session_maker(_real_db_session_generator):
    return _real_db_session_generator


@pytest.fixture
def client():
    test_client = TestClient(app)
    yield test_client


@pytest.fixture
def auth_headers():
    return {"Authorization": "Bearer raeVenga1eez3Geeca"}


@pytest.fixture
def run_recovery(deferred):
    async def run(session_maker):
        @asynccontextmanager
        async def get_test_db(*, use_replica: bool = False):
            async with session_maker() as session:
                yield session
                await session.commit()

        with patch("app.services.recovery.get_db", get_test_db):
            await recovery.recover_stale()
            recover_calls = [
                call
                for call in deferred.await_args_list
                if call.args[1] == recovery.RECOVER_PIPELINE_TASK
            ]
            updated = 0
            for call in recover_calls:
                if await recovery.recover_pipeline(
                    uuid.UUID(call.kwargs["pipeline_id"])
                ):
                    updated += 1
        return {"checked_pipelines": len(recover_calls), "updated_pipelines": updated}

    return run


def create_mock_get_db(mock_session):
    """Create a mock get_db function that accepts use_replica parameter."""

    @asynccontextmanager
    async def mock_get_db(*, use_replica: bool = False):
        yield mock_session

    return mock_get_db


class MockHttpxClient:
    """Mock for httpx2.AsyncClient that handles async context manager boilerplate."""

    def __init__(self):
        self._client = AsyncMock()

    def __getattr__(self, name):
        return getattr(self._client, name)

    def set_response(
        self,
        method: str = "get",
        *,
        status_code: int = 200,
        json_data: dict | list | None = None,
        text: str = "",
        raise_for_status: Exception | None = None,
        side_effect: Exception | None = None,
    ):
        """Configure a mock response for the specified HTTP method."""
        method_mock = getattr(self._client, method)

        if side_effect:
            method_mock.side_effect = side_effect
            return None

        response = MagicMock()
        response.status_code = status_code
        response.text = text
        if json_data is not None:
            response.json.return_value = json_data
        if raise_for_status:
            response.raise_for_status.side_effect = raise_for_status

        method_mock.return_value = response
        return response

    @contextmanager
    def patch(self, target: str = "httpx2.AsyncClient"):
        """Patch httpx2.AsyncClient with this mock."""
        with patch(target) as mock_class:
            mock_class.return_value = self._client
            mock_class.return_value.__aenter__.return_value = self._client
            yield self


@pytest.fixture
def mock_httpx():
    """Provides a mock httpx2.AsyncClient for tests."""
    return MockHttpxClient()
