import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.main import app
from app.models import Pipeline, PipelineStatus, PipelineTrigger
from app.pipelines.build import BuildPipeline
from app.services import GitHubActionsService
from tests.conftest import create_mock_get_db, finish_deferred_build


@pytest.fixture(autouse=True)
def no_diagnosis():
    with patch("app.pipelines.build.enqueue_diagnosis", AsyncMock()):
        yield


@pytest.fixture
def mock_provider():
    provider = AsyncMock(spec=GitHubActionsService)
    return provider


@pytest.fixture
def build_pipeline(mock_provider):
    with patch("app.services.github_actions_service", mock_provider):
        pipeline = BuildPipeline()
        pipeline.start_pending_builds = AsyncMock(return_value=[])
        pipeline._find_auto_retry = AsyncMock(return_value=None)
        return pipeline


@pytest.fixture
def sample_pipeline():
    return Pipeline(
        id=uuid.uuid4(),
        app_id="org.flathub.Test",
        status=PipelineStatus.PENDING,
        params={"branch": "main"},
        created_at=datetime.now(UTC),
        triggered_by=PipelineTrigger.MANUAL,
        provider_data={},
        callback_token="test_token_12345",
    )


@pytest.mark.asyncio
async def test_create_pipeline(build_pipeline, mock_db, monkeypatch):
    app_id = "org.flathub.Test"
    params = {"branch": "main"}

    mock_db.flush = AsyncMock()

    test_pipeline = MagicMock(spec=Pipeline)
    test_pipeline.id = uuid.uuid4()
    test_pipeline.app_id = app_id
    test_pipeline.params = params
    test_pipeline.status = PipelineStatus.PENDING

    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.pipelines.build.get_db", mock_get_db),
        patch("app.pipelines.build.Pipeline", return_value=test_pipeline),
    ):
        result = await build_pipeline.create_pipeline(app_id, params)
    assert mock_db.add.called
    assert mock_db.flush.called
    assert result.app_id == app_id
    assert result.params == params
    assert result.status == PipelineStatus.PENDING


@pytest.mark.asyncio
@pytest.mark.parametrize("submission", [False, True])
async def test_start_pipeline(build_pipeline, mock_db, submission):
    pipeline_id = uuid.uuid4()

    mock_pipeline = MagicMock(spec=Pipeline)
    mock_pipeline.id = pipeline_id

    mock_pipeline.status = PipelineStatus.PENDING
    mock_pipeline.app_id = "flathub" if submission else "org.flathub.Test"
    mock_pipeline.params = {
        "repo": "flathub/flathub" if submission else "flathub/org.flathub.Test",
        "ref": "refs/pull/123/head" if submission else "refs/heads/master",
        "sha": "a" * 40,
        "base_sha": "b" * 40,
    }
    if submission:
        mock_pipeline.params["pr_number"] = "123"
    mock_pipeline.flat_manager_repo = None
    build_pipeline._supersede_conflicting_pipelines = AsyncMock()

    async def mock_get(model_class, model_id, *, with_for_update=False):
        if model_class is Pipeline and model_id == pipeline_id:
            return mock_pipeline
        return None

    mock_db.get = AsyncMock(side_effect=mock_get)

    mock_get_db = create_mock_get_db(mock_db)

    dispatch_result = {"status": "dispatched"}
    build_pipeline.provider.dispatch = AsyncMock(return_value=dispatch_result)

    mock_httpx_response = MagicMock()
    mock_httpx_response.raise_for_status = MagicMock()
    mock_httpx_response.json.return_value = {"id": 12345, "token": "test-token"}

    mock_httpx_client = AsyncMock()
    mock_httpx_client.request = AsyncMock(return_value=mock_httpx_response)

    with (
        patch("app.pipelines.build.get_db", mock_get_db),
        patch("httpx2.AsyncClient", return_value=mock_httpx_client),
        patch("app.pipelines.build.get_app_p90_build_time", return_value=None),
    ):
        build_pipeline.flat_manager.client = mock_httpx_client
        result = await build_pipeline.start_pipeline(pipeline_id)

    assert result.status == PipelineStatus.RUNNING
    assert build_pipeline.provider.dispatch.called
    dispatch_call_args = build_pipeline.provider.dispatch.call_args[0]
    job_data = dispatch_call_args[2]
    assert "base_sha" not in job_data["params"]["inputs"]
    if submission:
        assert mock_httpx_client.request.call_count == 1
        assert "flat_manager_token" not in job_data["params"]["inputs"]
        assert job_data["params"]["inputs"]["expected_submission_sha"] == "a" * 40
    else:
        assert mock_httpx_client.request.call_count == 2
        assert job_data["params"]["inputs"]["flat_manager_token"] == "test-token"
        assert "expected_submission_sha" not in job_data["params"]["inputs"]


@pytest.mark.asyncio
async def test_start_pipeline_keeps_debounced_request_pending_without_side_effects(
    build_pipeline, mock_provider, mock_db
):
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="org.example.app",
        params={
            "repo": "flathub/org.example.app",
            "ref": "refs/pull/1/head",
            "sha": "a" * 40,
            "start_after": datetime.now(UTC).timestamp() + 300,
        },
        status=PipelineStatus.PENDING,
        provider_data={},
    )
    mock_db.get.return_value = pipeline
    build_pipeline.provider = mock_provider
    with (
        patch("app.pipelines.build.get_db", create_mock_get_db(mock_db)),
        patch.object(
            build_pipeline.flat_manager, "create_build", AsyncMock()
        ) as create_build,
        pytest.raises(ValueError, match="waiting for the PR build debounce"),
    ):
        await build_pipeline.start_pipeline(pipeline.id)
    create_build.assert_not_awaited()

    assert pipeline.status == PipelineStatus.PENDING
    assert pipeline.started_at is None
    build_pipeline.provider.dispatch.assert_not_awaited()


@pytest.mark.asyncio
@patch("app.pipelines.build.get_app_p90_build_time", return_value=None)
@patch("app.pipelines.build.get_db")
@patch("app.services.github_actions_service")
@patch("httpx2.AsyncClient")
@pytest.mark.parametrize(
    "source_branch, expected_branch, expected_flat_manager_repo",
    [
        ("master", "stable", "test"),
        ("beta", "beta", "test"),
        ("feature/new-thing", "test", "test"),
        (None, "test", "test"),
        ("branch/my-feature", "my-feature", "test"),
    ],
)
async def test_start_pipeline_branch_mapping(
    mock_httpx_client,
    mock_github_provider,
    mock_get_db,
    mock_p90,
    source_branch,
    expected_branch,
    expected_flat_manager_repo,
):
    """
    Verify that start_pipeline correctly maps the source branch (from params)
    to the target branch used in the GitHub dispatch inputs.
    """
    pipeline_id = uuid.uuid4()
    app_id = "test.app"
    params = {"branch": source_branch} if source_branch else {}

    mock_db_session = AsyncMock()
    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id=app_id,
        params=params,
        status=PipelineStatus.PENDING,
        provider_data={},
        callback_token=str(uuid.uuid4()),
    )
    mock_db_session.get.return_value = mock_pipeline
    mock_get_db.return_value.__aenter__.return_value = mock_db_session

    # Make the provider a proper AsyncMock
    mock_github_provider.dispatch = AsyncMock(return_value={"dispatch_result": "ok"})

    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json.return_value = {"id": 12345, "token": "test-token"}

    mock_httpx_instance = AsyncMock()
    mock_httpx_instance.request = AsyncMock(return_value=mock_response)
    mock_httpx_client.return_value = mock_httpx_instance

    build_pipeline = BuildPipeline()
    build_pipeline.provider = mock_github_provider

    await build_pipeline.start_pipeline(pipeline_id)

    assert mock_pipeline.status == PipelineStatus.RUNNING
    assert mock_pipeline.started_at is not None

    assert mock_httpx_instance.request.call_count == 2
    first_call_args = mock_httpx_instance.request.call_args_list[0]
    assert first_call_args[0][0] == "POST"
    post_url = first_call_args[0][1]
    post_data = first_call_args[1]["json"]
    assert "build" in post_url
    assert post_data["repo"] == expected_flat_manager_repo

    second_call_args = mock_httpx_instance.request.call_args_list[1]
    assert second_call_args[0][0] == "POST"
    token_url = second_call_args[0][1]
    token_data = second_call_args[1]["json"]
    assert "token_subset" in token_url
    assert token_data["name"] == "upload"
    assert token_data["scope"] == ["upload"]
    assert token_data["prefixes"] == [app_id]

    mock_github_provider.dispatch.assert_awaited_once()
    call_args, _call_kwargs = mock_github_provider.dispatch.call_args
    dispatched_job_data = call_args[2]
    assert (
        dispatched_job_data["params"]["inputs"]["flat_manager_repo"]
        == expected_flat_manager_repo
    )
    assert mock_pipeline.provider_data == {"dispatch_result": "ok"}
    assert "base_sha" not in dispatched_job_data["params"]["inputs"]

    mock_db_session.commit.assert_called_once()


@pytest.mark.asyncio
async def test_status_callback_drains_due_persisted_pipelines_in_queue_order(
    db_session_maker,
    deferred,
):
    completed = Pipeline(
        app_id="org.flathub.Completed",
        status=PipelineStatus.RUNNING,
        params={"workflow_id": "build.yml"},
        provider_data={},
        callback_token="callback-token",
    )
    now = datetime.now(UTC).timestamp()
    pending = [
        Pipeline(
            app_id=f"org.flathub.Pending{index}",
            status=PipelineStatus.PENDING,
            flat_manager_repo="test",
            params={"ref": f"refs/pull/{index}/head", "start_after": now - 1},
            provider_data={},
        )
        for index in (1, 2)
    ]
    async with db_session_maker() as db:
        db.add_all([completed, *pending])
        await db.commit()

    @asynccontextmanager
    async def get_db(*, use_replica: bool = False):
        async with db_session_maker() as db:
            yield db

    started_ids = []

    async def start_pipeline(pipeline_id):
        started_ids.append(pipeline_id)
        async with db_session_maker() as db:
            row = await db.get(Pipeline, pipeline_id)
            row.status = PipelineStatus.RUNNING
            await db.commit()
            return row

    notifier = MagicMock()
    notifier.handle_build_completion = AsyncMock()
    build = BuildPipeline()
    build.start_pipeline = AsyncMock(side_effect=start_pipeline)

    with (
        patch("app.pipelines.build.get_db", get_db),
        patch("app.pipelines.build.settings.max_concurrent_builds", 0),
        patch("app.pipelines.build.GitHubNotifier", return_value=notifier),
    ):
        await build.handle_status_callback(completed.id, {"status": "success"})
        await finish_deferred_build(build, deferred)
        assert deferred.await_args.args[1] == "app.tasks.start_pending_builds"
        await build.start_pending_builds()

    assert started_ids == sorted(row.id for row in pending)
    async with db_session_maker() as db:
        assert (await db.get(Pipeline, completed.id)).status == PipelineStatus.SUCCEEDED
        assert [(await db.get(Pipeline, row.id)).status for row in pending] == [
            PipelineStatus.RUNNING,
            PipelineStatus.RUNNING,
        ]


@pytest.mark.asyncio
async def test_handle_status_callback_success(
    build_pipeline, mock_db, sample_pipeline, deferred
):
    mock_db.get.return_value = sample_pipeline

    mock_get_db = create_mock_get_db(mock_db)

    with patch("app.pipelines.build.get_db", mock_get_db):
        pipeline, _updates = await build_pipeline.handle_status_callback(
            sample_pipeline.id, {"status": "success"}
        )
        await finish_deferred_build(build_pipeline, deferred)

    assert pipeline.status == PipelineStatus.SUCCEEDED
    assert pipeline.finished_at is not None
    assert deferred.await_args.args[1] == "app.tasks.start_pending_builds"
    assert deferred.await_args.kwargs == {"lock": "start-pending"}


@pytest.mark.asyncio
async def test_handle_status_callback_failure(
    build_pipeline, mock_db, sample_pipeline, deferred
):
    mock_db.get.return_value = sample_pipeline

    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.pipelines.build.get_db", mock_get_db),
        patch(
            "app.services.github_actions.GitHubActionsService.check_run_was_cancelled"
        ) as mock_check_cancelled,
    ):
        mock_check_cancelled.return_value = False
        pipeline, _updates = await build_pipeline.handle_status_callback(
            sample_pipeline.id, {"status": "failure"}
        )
        await finish_deferred_build(build_pipeline, deferred)

    assert pipeline.status == PipelineStatus.FAILED
    assert pipeline.finished_at is not None


@pytest.mark.asyncio
async def test_handle_status_callback_failure_reclassified_as_cancelled(
    build_pipeline, mock_db, sample_pipeline, deferred
):
    """Test that a 'failure' callback gets reclassified as 'cancelled' when spot instance termination is detected."""
    mock_db.get.return_value = sample_pipeline

    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.pipelines.build.get_db", mock_get_db),
        patch(
            "app.services.github_actions.GitHubActionsService.check_run_was_cancelled"
        ) as mock_check_cancelled,
    ):
        mock_check_cancelled.return_value = True  # Simulate cancellation detected
        pipeline, updates = await build_pipeline.handle_status_callback(
            sample_pipeline.id, {"status": "failure"}
        )
        await finish_deferred_build(build_pipeline, deferred)

    assert pipeline.status == PipelineStatus.CANCELLED
    assert pipeline.finished_at is not None
    assert updates["pipeline_status"] == "cancelled"


@pytest.mark.asyncio
async def test_handle_status_callback_failure_cancellation_check_error(
    build_pipeline, mock_db, sample_pipeline, deferred
):
    """Test that if cancellation check fails, the build is still marked as failed."""
    mock_db.get.return_value = sample_pipeline

    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.pipelines.build.get_db", mock_get_db),
        patch(
            "app.services.github_actions.GitHubActionsService.check_run_was_cancelled"
        ) as mock_check_cancelled,
    ):
        mock_check_cancelled.side_effect = Exception("API error")
        pipeline, updates = await build_pipeline.handle_status_callback(
            sample_pipeline.id, {"status": "failure"}
        )
        await finish_deferred_build(build_pipeline, deferred)

    assert pipeline.status == PipelineStatus.FAILED
    assert pipeline.finished_at is not None
    assert updates["pipeline_status"] == "failure"


@pytest.fixture
def mock_get_db(mock_db):
    @asynccontextmanager
    async def _mock_get_db(*, use_replica: bool = False):
        yield mock_db

    with patch("app.routes.pipelines.get_db", _mock_get_db):
        yield mock_db


@pytest.fixture
def mock_pipeline_service():
    with patch("app.routes.pipelines.pipeline_service") as service_mock:
        service_mock.trigger_manual_pipeline = AsyncMock(
            return_value={
                "status": "created",
                "pipeline_id": str(uuid.uuid4()),
                "app_id": "org.flathub.Test",
                "pipeline_status": "running",
            }
        )
        yield service_mock


def test_trigger_pipeline_endpoint(mock_pipeline_service):
    from app.config import settings

    test_client = TestClient(app)

    request_data = {
        "app_id": "org.flathub.Test",
        "params": {"branch": "main"},
    }

    headers = {"Authorization": f"Bearer {settings.admin_token}"}

    response = test_client.post("/api/pipelines", json=request_data, headers=headers)

    assert response.status_code == 201
    assert "pipeline_id" in response.json()
    assert response.json()["app_id"] == "org.flathub.Test"
    assert response.json()["status"] == "created"
    assert response.json()["pipeline_status"] == "running"

    mock_pipeline_service.trigger_manual_pipeline.assert_called_once_with(
        app_id="org.flathub.Test",
        params={"branch": "main"},
    )


def test_trigger_pipeline_unauthorized(mock_pipeline_service):
    test_client = TestClient(app)

    request_data = {
        "app_id": "org.flathub.Test",
        "params": {"branch": "main"},
    }

    # Test with no token
    response = test_client.post("/api/pipelines", json=request_data)
    assert response.status_code == 401  # Missing Authorization header

    # Test with invalid token
    headers = {"Authorization": "Bearer invalid-token"}
    response = test_client.post("/api/pipelines", json=request_data, headers=headers)
    assert response.status_code == 401
    assert "Invalid API token" in response.json()["detail"]


def test_list_pipelines_endpoint(mock_get_db):
    test_client = TestClient(app)

    pipelines = [
        MagicMock(
            id=uuid.uuid4(),
            app_id="org.flathub.Test1",
            status=PipelineStatus.RUNNING,
            flat_manager_repo="stable",
            triggered_by=PipelineTrigger.MANUAL,
            build_id=123,
            params={},
            log_url=None,
            failure_issue_url=None,
            created_at=datetime.now(UTC),
            started_at=datetime.now(UTC),
            finished_at=None,
            published_at=None,
            repro_pipeline_id=None,
        ),
        MagicMock(
            id=uuid.uuid4(),
            app_id="org.flathub.Test2",
            status=PipelineStatus.SUCCEEDED,
            flat_manager_repo="beta",
            triggered_by=PipelineTrigger.WEBHOOK,
            build_id=456,
            params={},
            log_url=None,
            failure_issue_url=None,
            created_at=datetime.now(UTC),
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            published_at=None,
            repro_pipeline_id=uuid.uuid4(),
        ),
    ]

    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = pipelines
    mock_get_db.execute.return_value = mock_result

    response = test_client.get("/api/pipelines")

    assert response.status_code == 200
    assert len(response.json()) == 2
    assert response.json()[0]["app_id"] == "org.flathub.Test1"
    assert response.json()[0]["status"] == "running"
    assert response.json()[0]["triggered_by"] == "manual"
    assert "build_id" in response.json()[0]
    assert response.json()[1]["app_id"] == "org.flathub.Test2"
    assert response.json()[1]["status"] == "succeeded"
    assert response.json()[1]["triggered_by"] == "webhook"
    assert "build_id" in response.json()[1]


def test_list_pipelines_rejects_invalid_pagination_and_dates():
    test_client = TestClient(app)
    for query in (
        "offset=-1",
        "date_from=not-a-date",
        "date_from=2025-01-02T00:00:00&date_to=2025-01-01T00:00:00",
    ):
        assert test_client.get(f"/api/pipelines?{query}").status_code == 422


def test_get_pipeline_endpoint(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id

    mock_get_db.get.return_value = sample_pipeline

    response = test_client.get(f"/api/pipelines/{pipeline_id}")

    assert response.status_code == 200
    assert response.json()["id"] == str(pipeline_id)
    assert response.json()["app_id"] == sample_pipeline.app_id
    assert response.json()["status"] == sample_pipeline.status.value


def test_get_pipeline_not_found(mock_get_db):
    test_client = TestClient(app)

    pipeline_id = uuid.uuid4()

    mock_get_db.get.return_value = None

    response = test_client.get(f"/api/pipelines/{pipeline_id}")

    assert response.status_code == 404
    assert f"Pipeline {pipeline_id} not found" in response.json()["detail"]


def test_redirect_to_log_url(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id

    sample_pipeline.log_url = "https://example.com/logs/12345"

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with patch("app.routes.pipelines.get_db", mock_get_db_session):
        mock_get_db.get.return_value = sample_pipeline

        response = test_client.get(
            f"/api/pipelines/{pipeline_id}/log_url", follow_redirects=False
        )

    assert response.status_code == 307
    assert response.headers["Location"] == "https://example.com/logs/12345"


def test_redirect_to_log_url_not_available(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id

    sample_pipeline.log_url = None

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with patch("app.routes.pipelines.get_db", mock_get_db_session):
        mock_get_db.get.return_value = sample_pipeline

        response = test_client.get(f"/api/pipelines/{pipeline_id}/log_url")

    assert response.status_code == 202
    assert "Retry-After" in response.headers
    assert "Log URL not available yet" in response.json()["detail"]


def test_redirect_to_log_url_not_found(mock_get_db):
    test_client = TestClient(app)

    pipeline_id = uuid.uuid4()

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with patch("app.routes.pipelines.get_db", mock_get_db_session):
        mock_get_db.get.return_value = None

        response = test_client.get(f"/api/pipelines/{pipeline_id}/log_url")

    assert response.status_code == 404
    assert f"Pipeline {pipeline_id} not found" in response.json()["detail"]


@pytest.mark.asyncio
async def test_start_pipeline_stores_default_build_type():
    pipeline_id = uuid.uuid4()

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="org.example.app",
        params={"repo": "test", "branch": "main"},
        status=PipelineStatus.PENDING,
        provider_data={},
        callback_token=str(uuid.uuid4()),
    )

    mock_db_session = AsyncMock(spec=AsyncSession)
    mock_db_session.get.return_value = mock_pipeline

    mock_httpx_instance = AsyncMock()
    mock_httpx_instance.request = AsyncMock()
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json.return_value = {"id": 12345, "token": "test-token"}
    mock_httpx_instance.request.return_value = mock_response

    mock_github_provider = AsyncMock(spec=GitHubActionsService)
    mock_github_provider.dispatch = AsyncMock(return_value={"dispatch_result": "ok"})

    with (
        patch("app.pipelines.build.get_db") as mock_get_db,
        patch("httpx2.AsyncClient") as mock_httpx_client,
        patch("app.pipelines.build.get_app_p90_build_time") as mock_p90,
    ):
        mock_p90.return_value = None
        mock_get_db.return_value.__aenter__.return_value = mock_db_session
        mock_httpx_client.return_value = mock_httpx_instance

        build_pipeline = BuildPipeline()
        build_pipeline.provider = mock_github_provider

        await build_pipeline.start_pipeline(pipeline_id)

        assert mock_pipeline.params["build_type"] == "default"
        mock_p90.assert_called_once_with(mock_db_session, "org.example.app")


@pytest.mark.asyncio
async def test_start_pipeline_stores_hardcoded_build_type():
    pipeline_id = uuid.uuid4()

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="org.chromium.Chromium",
        params={"repo": "test", "branch": "main"},
        status=PipelineStatus.PENDING,
        provider_data={},
        callback_token=str(uuid.uuid4()),
    )

    mock_db_session = AsyncMock(spec=AsyncSession)
    mock_db_session.get.return_value = mock_pipeline

    mock_httpx_instance = AsyncMock()
    mock_httpx_instance.request = AsyncMock()
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json.return_value = {"id": 12345, "token": "test-token"}
    mock_httpx_instance.request.return_value = mock_response

    mock_github_provider = AsyncMock(spec=GitHubActionsService)
    mock_github_provider.dispatch = AsyncMock(return_value={"dispatch_result": "ok"})

    with (
        patch("app.pipelines.build.get_db") as mock_get_db,
        patch("httpx2.AsyncClient") as mock_httpx_client,
        patch("app.pipelines.build.settings.max_concurrent_builds", 0),
    ):
        mock_get_db.return_value.__aenter__.return_value = mock_db_session
        mock_httpx_client.return_value = mock_httpx_instance

        build_pipeline = BuildPipeline()
        build_pipeline.provider = mock_github_provider

        await build_pipeline.start_pipeline(pipeline_id)

        assert mock_pipeline.params["build_type"] == "large"


@pytest.mark.asyncio
async def test_start_pipeline_stores_parameter_build_type():
    pipeline_id = uuid.uuid4()

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="org.example.app",
        params={"repo": "test", "branch": "main", "build_type": "medium"},
        status=PipelineStatus.PENDING,
        provider_data={},
        callback_token=str(uuid.uuid4()),
    )

    mock_db_session = AsyncMock(spec=AsyncSession)
    mock_db_session.get.return_value = mock_pipeline

    mock_httpx_instance = AsyncMock()
    mock_httpx_instance.request = AsyncMock()
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json.return_value = {"id": 12345, "token": "test-token"}
    mock_httpx_instance.request.return_value = mock_response

    mock_github_provider = AsyncMock(spec=GitHubActionsService)
    mock_github_provider.dispatch = AsyncMock(return_value={"dispatch_result": "ok"})

    with (
        patch("app.pipelines.build.get_db") as mock_get_db,
        patch("httpx2.AsyncClient") as mock_httpx_client,
        patch("app.pipelines.build.settings.max_concurrent_builds", 0),
        patch("app.pipelines.build.get_app_p90_build_time") as mock_p90,
    ):
        mock_p90.return_value = None
        mock_get_db.return_value.__aenter__.return_value = mock_db_session
        mock_httpx_client.return_value = mock_httpx_instance

        build_pipeline = BuildPipeline()
        build_pipeline.provider = mock_github_provider

        await build_pipeline.start_pipeline(pipeline_id)

        assert mock_pipeline.params["build_type"] == "medium"


@pytest.mark.asyncio
async def test_start_pipeline_reuses_stored_metadata():
    pipeline_id = uuid.uuid4()

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="org.chromium.Chromium",
        params={"repo": "test", "branch": "main", "build_type": "medium"},
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
        provider_data={},
        callback_token=str(uuid.uuid4()),
    )

    mock_db_session = AsyncMock(spec=AsyncSession)
    mock_db_session.get.return_value = mock_pipeline

    mock_httpx_instance = AsyncMock()
    mock_httpx_instance.request = AsyncMock()
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json.return_value = {"id": 12345, "token": "test-token"}
    mock_httpx_instance.request.return_value = mock_response

    mock_github_provider = AsyncMock(spec=GitHubActionsService)
    mock_github_provider.dispatch = AsyncMock(return_value={"dispatch_result": "ok"})

    with (
        patch("app.pipelines.build.get_db") as mock_get_db,
        patch("httpx2.AsyncClient") as mock_httpx_client,
        patch("app.pipelines.build.settings.max_concurrent_builds", 0),
        patch("app.pipelines.build.determine_build_type") as mock_determine,
        patch("app.pipelines.build.get_flat_manager_repo") as mock_repo_lookup,
    ):
        mock_get_db.return_value.__aenter__.return_value = mock_db_session
        mock_httpx_client.return_value = mock_httpx_instance

        build_pipeline = BuildPipeline()
        build_pipeline.provider = mock_github_provider

        await build_pipeline.start_pipeline(pipeline_id)

        assert mock_pipeline.params["build_type"] == "medium"
        mock_determine.assert_not_called()
        mock_repo_lookup.assert_not_called()


@pytest.mark.asyncio
@patch("app.pipelines.build.settings.max_concurrent_builds", 0)
@patch("app.pipelines.build.get_app_p90_build_time")
@patch("app.pipelines.build.get_db")
@patch("httpx2.AsyncClient")
@pytest.mark.parametrize(
    "p90_value, expected_build_type",
    [
        (8.0, "default"),
        (10.0, "default"),
        (20.0, "default"),
        (20.1, "medium"),
        (None, "default"),
    ],
)
async def test_start_pipeline_p90_routing(
    mock_httpx_client,
    mock_get_db,
    mock_p90,
    p90_value,
    expected_build_type,
):
    pipeline_id = uuid.uuid4()

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="org.example.app",
        params={"repo": "test", "branch": "main"},
        status=PipelineStatus.PENDING,
        provider_data={},
        callback_token=str(uuid.uuid4()),
    )

    mock_db_session = AsyncMock(spec=AsyncSession)
    mock_db_session.get.return_value = mock_pipeline
    mock_get_db.return_value.__aenter__.return_value = mock_db_session

    mock_httpx_instance = AsyncMock()
    mock_httpx_instance.request = AsyncMock()
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json.return_value = {"id": 12345, "token": "test-token"}
    mock_httpx_instance.request.return_value = mock_response
    mock_httpx_client.return_value = mock_httpx_instance

    mock_github_provider = AsyncMock(spec=GitHubActionsService)
    mock_github_provider.dispatch = AsyncMock(return_value={"dispatch_result": "ok"})

    mock_p90.return_value = p90_value

    build_pipeline = BuildPipeline()
    build_pipeline.provider = mock_github_provider

    await build_pipeline.start_pipeline(pipeline_id)

    assert mock_pipeline.params["build_type"] == expected_build_type
    mock_p90.assert_called_once_with(mock_db_session, "org.example.app")


@pytest.mark.asyncio
async def test_handle_status_callback_auto_retry_stable_cancelled(
    build_pipeline, mock_db, sample_pipeline, deferred
):
    """Test that a cancelled stable build is automatically retried once."""
    sample_pipeline.flat_manager_repo = "stable"
    sample_pipeline.actor = "contributor"
    sample_pipeline.params = {
        "repo": "flathub/test-app",
        "ref": "refs/heads/master",
        "sha": "a" * 40,
        "base_sha": "b" * 40,
        "metadata": "preserve",
    }
    original_params = sample_pipeline.params.copy()
    mock_db.get.return_value = sample_pipeline
    mock_db.flush = AsyncMock()

    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.pipelines.build.get_db", mock_get_db),
        patch(
            "app.services.github_actions.GitHubActionsService.check_run_was_cancelled"
        ) as mock_check_cancelled,
    ):
        mock_check_cancelled.return_value = True
        with (
            patch.object(
                build_pipeline, "create_pipeline", new_callable=AsyncMock
            ) as mock_create,
            patch.object(
                build_pipeline, "start_pipeline", new_callable=AsyncMock
            ) as mock_start,
            patch.object(
                build_pipeline, "prepare_pipeline_for_start", new_callable=AsyncMock
            ) as mock_prepare,
            patch.object(
                build_pipeline,
                "supersede_conflicting_test_pipelines",
                new_callable=AsyncMock,
            ),
            patch.object(
                build_pipeline, "should_queue_test_build", new_callable=AsyncMock
            ) as mock_queue,
        ):
            retry_pipeline = Pipeline(
                id=uuid.uuid4(),
                app_id="org.flathub.Test",
                status=PipelineStatus.PENDING,
                params={"branch": "main", "auto_retried": True},
                created_at=datetime.now(UTC),
                triggered_by=PipelineTrigger.MANUAL,
                provider_data={},
                callback_token="test_token",
            )
            mock_create.return_value = retry_pipeline
            mock_prepare.return_value = retry_pipeline
            mock_queue.return_value = False
            mock_start.return_value = retry_pipeline

            pipeline, _updates = await build_pipeline.handle_status_callback(
                sample_pipeline.id, {"status": "failure"}
            )
            await finish_deferred_build(build_pipeline, deferred)

    assert pipeline.status == PipelineStatus.CANCELLED
    mock_create.assert_called_once()
    mock_start.assert_called_once()
    call_args = mock_create.call_args
    assert call_args.kwargs["params"] == {
        **original_params,
        "auto_retried": True,
        "use_spot": False,
        "auto_retry_of": str(sample_pipeline.id),
    }
    assert call_args.kwargs["actor"] == "contributor"
    assert sample_pipeline.params == original_params


@pytest.mark.asyncio
async def test_handle_status_callback_auto_retry_beta_cancelled(
    build_pipeline, mock_db, sample_pipeline, deferred
):
    """Test that a cancelled beta build is automatically retried once."""
    sample_pipeline.flat_manager_repo = "beta"
    sample_pipeline.params = {
        "repo": "flathub/test-app",
        "ref": "refs/heads/beta",
        "sha": "c" * 40,
        "base_sha": "d" * 40,
        "metadata": "preserve",
    }
    original_params = sample_pipeline.params.copy()
    mock_db.get.return_value = sample_pipeline
    mock_db.flush = AsyncMock()

    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.pipelines.build.get_db", mock_get_db),
        patch(
            "app.services.github_actions.GitHubActionsService.check_run_was_cancelled"
        ) as mock_check_cancelled,
    ):
        mock_check_cancelled.return_value = True
        with (
            patch.object(
                build_pipeline, "create_pipeline", new_callable=AsyncMock
            ) as mock_create,
            patch.object(
                build_pipeline, "start_pipeline", new_callable=AsyncMock
            ) as mock_start,
            patch.object(
                build_pipeline, "prepare_pipeline_for_start", new_callable=AsyncMock
            ) as mock_prepare,
            patch.object(
                build_pipeline,
                "supersede_conflicting_test_pipelines",
                new_callable=AsyncMock,
            ),
            patch.object(
                build_pipeline, "should_queue_test_build", new_callable=AsyncMock
            ) as mock_queue,
        ):
            retry_pipeline = Pipeline(
                id=uuid.uuid4(),
                app_id="org.flathub.Test",
                status=PipelineStatus.PENDING,
                params={"branch": "main", "auto_retried": True},
                created_at=datetime.now(UTC),
                triggered_by=PipelineTrigger.MANUAL,
                provider_data={},
                callback_token="test_token",
            )
            mock_create.return_value = retry_pipeline
            mock_prepare.return_value = retry_pipeline
            mock_queue.return_value = False
            mock_start.return_value = retry_pipeline

            pipeline, _updates = await build_pipeline.handle_status_callback(
                sample_pipeline.id, {"status": "failure"}
            )
            await finish_deferred_build(build_pipeline, deferred)

    assert pipeline.status == PipelineStatus.CANCELLED
    mock_create.assert_called_once()
    mock_start.assert_called_once()
    call_args = mock_create.call_args
    assert call_args.kwargs["params"] == {
        **original_params,
        "auto_retried": True,
        "use_spot": False,
        "auto_retry_of": str(sample_pipeline.id),
    }
    assert call_args.kwargs["actor"] == sample_pipeline.actor
    assert sample_pipeline.params == original_params


def _retry_pipeline(status=PipelineStatus.PENDING, params=None):
    return Pipeline(
        id=uuid.uuid4(),
        app_id="org.flathub.Test",
        status=status,
        params=params or {"auto_retried": True},
        created_at=datetime.now(UTC),
        triggered_by=PipelineTrigger.WEBHOOK,
        provider_data={},
        callback_token="retry_token",
    )


@pytest.mark.asyncio
async def test_handle_status_callback_auto_retry_test_cancelled(
    build_pipeline, mock_db, sample_pipeline, deferred
):
    sample_pipeline.flat_manager_repo = "test"
    sample_pipeline.actor = "contributor"
    sample_pipeline.params = {
        "repo": "flathub/test-app",
        "ref": "refs/pull/7/head",
        "sha": "a" * 40,
        "base_sha": "b" * 40,
        "pr_number": "7",
        "start_after": 1.0,
    }
    mock_db.get.return_value = sample_pipeline
    mock_db.flush = AsyncMock()
    mock_get_db = create_mock_get_db(mock_db)
    notifier = MagicMock()
    notifier.handle_build_completion = AsyncMock()
    retry_pipeline = _retry_pipeline()

    with (
        patch("app.pipelines.build.get_db", mock_get_db),
        patch("app.pipelines.build.GitHubNotifier", return_value=notifier),
        patch(
            "app.services.github_actions.GitHubActionsService.check_run_was_cancelled"
        ) as mock_check_cancelled,
        patch.object(
            build_pipeline, "_pr_accepts_retry", new_callable=AsyncMock
        ) as mock_pr,
        patch.object(
            build_pipeline, "_has_active_or_newer_pipeline", new_callable=AsyncMock
        ) as mock_active,
        patch.object(
            build_pipeline, "create_pipeline", new_callable=AsyncMock
        ) as mock_create,
        patch.object(
            build_pipeline, "prepare_pipeline_for_start", new_callable=AsyncMock
        ) as mock_prepare,
        patch.object(
            build_pipeline,
            "supersede_conflicting_test_pipelines",
            new_callable=AsyncMock,
        ),
        patch.object(
            build_pipeline, "should_queue_test_build", new_callable=AsyncMock
        ) as mock_queue,
        patch.object(
            build_pipeline, "start_pipeline", new_callable=AsyncMock
        ) as mock_start,
    ):
        mock_check_cancelled.return_value = True
        mock_pr.return_value = True
        mock_active.return_value = False
        mock_create.return_value = retry_pipeline
        mock_prepare.return_value = retry_pipeline
        mock_queue.return_value = False
        mock_start.return_value = retry_pipeline

        pipeline, _updates = await build_pipeline.handle_status_callback(
            sample_pipeline.id, {"status": "failure"}
        )
        await finish_deferred_build(build_pipeline, deferred)

    assert pipeline.status == PipelineStatus.CANCELLED
    retry_params = mock_create.call_args.kwargs["params"]
    assert retry_params["auto_retried"] is True
    assert retry_params["use_spot"] is False
    assert "infra_cancelled" not in retry_params
    assert retry_params["sha"] == "a" * 40
    assert retry_params["pr_number"] == "7"
    assert retry_params["start_after"] == 1.0
    assert mock_create.call_args.kwargs["actor"] == "contributor"
    mock_start.assert_awaited_once_with(pipeline_id=retry_pipeline.id)
    notifier.handle_build_completion.assert_awaited_once_with(
        sample_pipeline, "cancelled", flat_manager_client=None, auto_retry="started"
    )


@pytest.mark.asyncio
async def test_handle_status_callback_auto_retry_chain_is_capped(
    build_pipeline, mock_db, sample_pipeline, deferred
):
    sample_pipeline.flat_manager_repo = "test"
    sample_pipeline.params = {
        "repo": "flathub/test-app",
        "ref": "refs/pull/7/head",
        "sha": "a" * 40,
        "pr_number": "7",
        "auto_retried": True,
    }
    mock_db.get.return_value = sample_pipeline
    mock_get_db = create_mock_get_db(mock_db)
    notifier = MagicMock()
    notifier.handle_build_completion = AsyncMock()

    with (
        patch("app.pipelines.build.get_db", mock_get_db),
        patch("app.pipelines.build.GitHubNotifier", return_value=notifier),
        patch(
            "app.services.github_actions.GitHubActionsService.check_run_was_cancelled"
        ) as mock_check_cancelled,
        patch.object(
            build_pipeline, "_should_auto_retry", new_callable=AsyncMock
        ) as mock_should,
        patch.object(
            build_pipeline, "create_pipeline", new_callable=AsyncMock
        ) as mock_create,
    ):
        mock_check_cancelled.return_value = True

        pipeline, _updates = await build_pipeline.handle_status_callback(
            sample_pipeline.id, {"status": "failure"}
        )
        await finish_deferred_build(build_pipeline, deferred)

    assert pipeline.status == PipelineStatus.CANCELLED
    mock_should.assert_not_awaited()
    mock_create.assert_not_awaited()
    notifier.handle_build_completion.assert_awaited_once_with(
        sample_pipeline, "cancelled", flat_manager_client=None, auto_retry=None
    )


@pytest.mark.asyncio
async def test_should_auto_retry_guards(build_pipeline):
    base = {
        "repo": "flathub/test-app",
        "ref": "refs/pull/7/head",
        "sha": "a" * 40,
        "pr_number": "7",
    }

    def pipeline(params):
        return Pipeline(
            id=uuid.uuid4(),
            app_id="org.flathub.Test",
            status=PipelineStatus.CANCELLED,
            params=params,
            created_at=datetime.now(UTC),
            triggered_by=PipelineTrigger.WEBHOOK,
            provider_data={},
            callback_token="t",
        )

    with (
        patch.object(
            build_pipeline, "_pr_accepts_retry", new_callable=AsyncMock
        ) as mock_pr,
        patch.object(
            build_pipeline, "_has_active_or_newer_pipeline", new_callable=AsyncMock
        ) as mock_active,
    ):
        assert (
            await build_pipeline._should_auto_retry(
                pipeline({**base, "repo": "flathub/flathub"})
            )
            is False
        )
        assert (
            await build_pipeline._should_auto_retry(pipeline({"repo": "flathub/x"}))
            is False
        )
        assert (
            await build_pipeline._should_auto_retry(
                pipeline({**base, "workflow_id": "reprocheck.yml"})
            )
            is False
        )
        mock_pr.assert_not_awaited()

        with patch.object(settings, "ff_disable_test_builds", True):
            assert await build_pipeline._should_auto_retry(pipeline(base)) is False
        mock_pr.assert_not_awaited()

        mock_pr.return_value = False
        assert await build_pipeline._should_auto_retry(pipeline(base)) is False

        mock_pr.return_value = True
        mock_active.return_value = True
        assert await build_pipeline._should_auto_retry(pipeline(base)) is False

        mock_active.return_value = False
        assert await build_pipeline._should_auto_retry(pipeline(base)) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"state": "open", "draft": False, "head": {"sha": "a" * 40}}, True),
        ({"state": "closed", "draft": False, "head": {"sha": "a" * 40}}, False),
        ({"state": "open", "draft": True, "head": {"sha": "a" * 40}}, False),
        ({"state": "open", "draft": False, "head": {"sha": "b" * 40}}, False),
        ({"state": "open", "draft": False, "head": {}}, False),
    ],
)
async def test_pr_accepts_retry_checks_state_draft_and_sha(
    build_pipeline, payload, expected
):
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="org.flathub.Test",
        status=PipelineStatus.CANCELLED,
        params={
            "repo": "flathub/test-app",
            "ref": "refs/pull/7/head",
            "sha": "a" * 40,
            "pr_number": "7",
        },
        created_at=datetime.now(UTC),
        triggered_by=PipelineTrigger.WEBHOOK,
        provider_data={},
        callback_token="t",
    )
    response = MagicMock()
    response.json.return_value = payload
    client = MagicMock()
    client.request = AsyncMock(return_value=response)

    with patch("app.pipelines.build.get_github_client", return_value=client):
        assert await build_pipeline._pr_accepts_retry(pipeline) is expected


@pytest.mark.asyncio
async def test_pr_accepts_retry_rejects_fetch_failure(build_pipeline):
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="org.flathub.Test",
        status=PipelineStatus.CANCELLED,
        params={
            "repo": "flathub/test-app",
            "ref": "refs/pull/7/head",
            "sha": "a" * 40,
            "pr_number": "7",
        },
        created_at=datetime.now(UTC),
        triggered_by=PipelineTrigger.WEBHOOK,
        provider_data={},
        callback_token="t",
    )
    client = MagicMock()
    client.request = AsyncMock(side_effect=RuntimeError("boom"))

    with patch("app.pipelines.build.get_github_client", return_value=client):
        assert await build_pipeline._pr_accepts_retry(pipeline) is False


@pytest.mark.asyncio
async def test_retry_on_demand_queues_at_capacity(build_pipeline):
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="org.flathub.Test",
        status=PipelineStatus.CANCELLED,
        params={
            "repo": "flathub/test-app",
            "ref": "refs/pull/7/head",
            "sha": "a" * 40,
            "pr_number": "7",
            "infra_cancelled": True,
        },
        created_at=datetime.now(UTC),
        triggered_by=PipelineTrigger.WEBHOOK,
        provider_data={},
        callback_token="t",
        actor="contributor",
    )
    retry_pipeline = _retry_pipeline(
        params={"sha": "a" * 40, "repo": "flathub/test-app", "auto_retried": True}
    )
    enqueued = AsyncMock()

    with (
        patch.object(
            build_pipeline, "create_pipeline", new_callable=AsyncMock
        ) as mock_create,
        patch.object(
            build_pipeline, "prepare_pipeline_for_start", new_callable=AsyncMock
        ) as mock_prepare,
        patch.object(
            build_pipeline,
            "supersede_conflicting_test_pipelines",
            new_callable=AsyncMock,
        ),
        patch.object(
            build_pipeline, "should_queue_test_build", new_callable=AsyncMock
        ) as mock_queue,
        patch.object(
            build_pipeline, "start_pipeline", new_callable=AsyncMock
        ) as mock_start,
        patch.object(build_pipeline, "_set_retry_enqueued_status", new=enqueued),
    ):
        mock_create.return_value = retry_pipeline
        mock_prepare.return_value = retry_pipeline
        mock_queue.return_value = True

        outcome = await build_pipeline._retry_on_demand(pipeline)

    assert outcome == "queued"
    assert "infra_cancelled" not in mock_create.call_args.kwargs["params"]
    mock_start.assert_not_awaited()
    enqueued.assert_awaited_once_with(retry_pipeline)


@pytest.mark.asyncio
async def test_retry_on_demand_cancels_retry_when_start_fails(build_pipeline):
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="org.flathub.Test",
        status=PipelineStatus.CANCELLED,
        params={"repo": "flathub/test-app", "ref": "refs/pull/7/head", "sha": "a" * 40},
        created_at=datetime.now(UTC),
        triggered_by=PipelineTrigger.WEBHOOK,
        provider_data={},
        callback_token="t",
    )
    retry_pipeline = _retry_pipeline()
    cancel = AsyncMock(return_value=PipelineStatus.PENDING)

    with (
        patch.object(
            build_pipeline, "create_pipeline", new_callable=AsyncMock
        ) as mock_create,
        patch.object(
            build_pipeline, "prepare_pipeline_for_start", new_callable=AsyncMock
        ) as mock_prepare,
        patch.object(
            build_pipeline,
            "supersede_conflicting_test_pipelines",
            new_callable=AsyncMock,
        ),
        patch.object(
            build_pipeline, "should_queue_test_build", new_callable=AsyncMock
        ) as mock_queue,
        patch.object(
            build_pipeline, "start_pipeline", new_callable=AsyncMock
        ) as mock_start,
        patch.object(build_pipeline, "_cancel_retry", new=cancel),
    ):
        mock_create.return_value = retry_pipeline
        mock_prepare.return_value = retry_pipeline
        mock_queue.return_value = False
        mock_start.side_effect = RuntimeError("dispatch failed")

        outcome = await build_pipeline._retry_on_demand(pipeline)

    assert outcome == "failed"
    cancel.assert_awaited_once_with(retry_pipeline.id)


@pytest.mark.asyncio
async def test_retry_on_demand_keeps_retry_started_elsewhere(
    db_session_maker, build_pipeline
):
    @asynccontextmanager
    async def get_test_db(*, use_replica: bool = False):
        async with db_session_maker() as db:
            yield db
            await db.commit()

    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="org.flathub.Test",
        status=PipelineStatus.CANCELLED,
        params={"repo": "flathub/test-app", "ref": "refs/pull/7/head", "sha": "a" * 40},
        created_at=datetime.now(UTC),
        triggered_by=PipelineTrigger.WEBHOOK,
        provider_data={},
        callback_token="t",
    )
    retry_pipeline = _retry_pipeline(status=PipelineStatus.RUNNING)
    async with db_session_maker() as db:
        db.add(retry_pipeline)
        await db.commit()

    with (
        patch("app.pipelines.build.get_db", get_test_db),
        patch.object(
            build_pipeline, "create_pipeline", new_callable=AsyncMock
        ) as mock_create,
        patch.object(
            build_pipeline, "prepare_pipeline_for_start", new_callable=AsyncMock
        ) as mock_prepare,
        patch.object(
            build_pipeline,
            "supersede_conflicting_test_pipelines",
            new_callable=AsyncMock,
        ),
        patch.object(
            build_pipeline, "should_queue_test_build", new_callable=AsyncMock
        ) as mock_queue,
        patch.object(
            build_pipeline, "start_pipeline", new_callable=AsyncMock
        ) as mock_start,
    ):
        mock_create.return_value = retry_pipeline
        mock_prepare.return_value = _retry_pipeline()
        mock_prepare.return_value.id = retry_pipeline.id
        mock_queue.return_value = False
        mock_start.side_effect = ValueError("not in PENDING state")

        outcome = await build_pipeline._retry_on_demand(pipeline)

    assert outcome == "started"
    async with db_session_maker() as db:
        stored = await db.get(Pipeline, retry_pipeline.id)
    assert stored.status == PipelineStatus.RUNNING


@pytest.mark.asyncio
async def test_retry_on_demand_reports_superseded(build_pipeline):
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="org.flathub.Test",
        status=PipelineStatus.CANCELLED,
        params={"repo": "flathub/test-app", "ref": "refs/pull/7/head", "sha": "a" * 40},
        created_at=datetime.now(UTC),
        triggered_by=PipelineTrigger.WEBHOOK,
        provider_data={},
        callback_token="t",
    )
    pending = _retry_pipeline()
    superseded = _retry_pipeline(status=PipelineStatus.SUPERSEDED)

    with (
        patch.object(
            build_pipeline, "create_pipeline", new_callable=AsyncMock
        ) as mock_create,
        patch.object(
            build_pipeline, "prepare_pipeline_for_start", new_callable=AsyncMock
        ) as mock_prepare,
        patch.object(
            build_pipeline,
            "supersede_conflicting_test_pipelines",
            new_callable=AsyncMock,
        ),
        patch.object(
            build_pipeline, "should_queue_test_build", new_callable=AsyncMock
        ) as mock_queue,
        patch.object(
            build_pipeline, "start_pipeline", new_callable=AsyncMock
        ) as mock_start,
    ):
        mock_create.return_value = pending
        mock_prepare.side_effect = [pending, superseded]
        mock_queue.return_value = False

        outcome = await build_pipeline._retry_on_demand(pipeline)

    assert outcome == "superseded"
    mock_start.assert_not_awaited()


@pytest.mark.asyncio
async def test_has_active_or_newer_pipeline(db_session_maker, build_pipeline):
    @asynccontextmanager
    async def get_test_db(*, use_replica: bool = False):
        async with db_session_maker() as db:
            yield db
            await db.commit()

    created = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
    subject = Pipeline(
        id=uuid.uuid4(),
        app_id="org.flathub.Test",
        status=PipelineStatus.CANCELLED,
        params={"repo": "flathub/test-app", "ref": "refs/pull/7/head"},
        created_at=created,
        triggered_by=PipelineTrigger.WEBHOOK,
        provider_data={},
        callback_token="t",
    )

    def row(created_at, status, ref="refs/pull/7/head"):
        return Pipeline(
            id=uuid.uuid4(),
            app_id="org.flathub.Test",
            status=status,
            params={"repo": "flathub/test-app", "ref": ref},
            created_at=created_at,
            triggered_by=PipelineTrigger.WEBHOOK,
            provider_data={},
            callback_token="t",
        )

    async def add(*rows):
        async with db_session_maker() as db:
            for item in rows:
                db.add(item)
            await db.commit()

    with patch("app.pipelines.build.get_db", get_test_db):
        await add(row(created - timedelta(minutes=5), PipelineStatus.COMMITTED))
        assert await build_pipeline._has_active_or_newer_pipeline(subject) is False

        await add(
            row(
                created + timedelta(minutes=1),
                PipelineStatus.COMMITTED,
                ref="refs/pull/8/head",
            )
        )
        assert await build_pipeline._has_active_or_newer_pipeline(subject) is False

        newer = row(created + timedelta(minutes=2), PipelineStatus.COMMITTED)
        await add(newer)
        assert await build_pipeline._has_active_or_newer_pipeline(subject) is True


@pytest.mark.asyncio
async def test_has_active_or_newer_pipeline_detects_running(
    db_session_maker, build_pipeline
):
    @asynccontextmanager
    async def get_test_db(*, use_replica: bool = False):
        async with db_session_maker() as db:
            yield db
            await db.commit()

    created = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
    subject = Pipeline(
        id=uuid.uuid4(),
        app_id="org.flathub.Test",
        status=PipelineStatus.CANCELLED,
        params={"repo": "flathub/test-app", "ref": "refs/pull/7/head"},
        created_at=created,
        triggered_by=PipelineTrigger.WEBHOOK,
        provider_data={},
        callback_token="t",
    )
    running = Pipeline(
        id=uuid.uuid4(),
        app_id="org.flathub.Test",
        status=PipelineStatus.RUNNING,
        params={"repo": "flathub/test-app", "ref": "refs/pull/7/head"},
        created_at=created - timedelta(minutes=3),
        triggered_by=PipelineTrigger.WEBHOOK,
        provider_data={},
        callback_token="t",
    )

    async with db_session_maker() as db:
        db.add(running)
        await db.commit()

    with patch("app.pipelines.build.get_db", get_test_db):
        assert await build_pipeline._has_active_or_newer_pipeline(subject) is True


@pytest.mark.asyncio
async def test_handle_status_callback_test_infrastructure_cancellation(
    build_pipeline, mock_db, sample_pipeline, deferred
):
    sample_pipeline.flat_manager_repo = "test"
    mock_db.get.return_value = sample_pipeline
    mock_get_db = create_mock_get_db(mock_db)
    notifier = MagicMock()
    notifier.handle_build_completion = AsyncMock()

    with (
        patch("app.pipelines.build.get_db", mock_get_db),
        patch(
            "app.services.github_actions.GitHubActionsService.check_run_was_cancelled"
        ) as mock_check_cancelled,
        patch("app.pipelines.build.GitHubNotifier", return_value=notifier),
        patch.object(
            build_pipeline, "create_pipeline", new_callable=AsyncMock
        ) as mock_create,
    ):
        mock_check_cancelled.return_value = True

        pipeline, updates = await build_pipeline.handle_status_callback(
            sample_pipeline.id, {"status": "failure"}
        )
        await finish_deferred_build(build_pipeline, deferred)

    assert pipeline.status == PipelineStatus.CANCELLED
    assert updates["pipeline_status"] == "cancelled"
    mock_check_cancelled.assert_awaited_once_with({})
    mock_create.assert_not_awaited()
    notifier.handle_build_completion.assert_awaited_once_with(
        sample_pipeline,
        "cancelled",
        flat_manager_client=None,
        auto_retry=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("classifier_result", [True, False])
async def test_handle_status_callback_test_cancelled_does_not_retry(
    build_pipeline, mock_db, sample_pipeline, classifier_result, deferred
):
    sample_pipeline.flat_manager_repo = "test"
    mock_db.get.return_value = sample_pipeline
    mock_get_db = create_mock_get_db(mock_db)
    notifier = MagicMock()
    notifier.handle_build_completion = AsyncMock()

    with (
        patch("app.pipelines.build.get_db", mock_get_db),
        patch(
            "app.services.github_actions.GitHubActionsService.check_run_was_cancelled"
        ) as mock_check_cancelled,
        patch("app.pipelines.build.GitHubNotifier", return_value=notifier),
        patch.object(
            build_pipeline, "create_pipeline", new_callable=AsyncMock
        ) as mock_create,
    ):
        mock_check_cancelled.return_value = classifier_result

        pipeline, _updates = await build_pipeline.handle_status_callback(
            sample_pipeline.id, {"status": "cancelled"}
        )
        await finish_deferred_build(build_pipeline, deferred)

    assert pipeline.status == PipelineStatus.CANCELLED
    assert pipeline.params.get("infra_cancelled", False) is classifier_result
    mock_check_cancelled.assert_awaited_once_with({})
    mock_create.assert_not_awaited()
    notifier.handle_build_completion.assert_awaited_once_with(
        sample_pipeline, "cancelled", flat_manager_client=None, auto_retry=None
    )


@pytest.mark.asyncio
async def test_handle_status_callback_test_cancellation_check_error_does_not_retry(
    build_pipeline, mock_db, sample_pipeline, deferred
):
    sample_pipeline.flat_manager_repo = "test"
    mock_db.get.return_value = sample_pipeline
    mock_get_db = create_mock_get_db(mock_db)
    notifier = MagicMock()
    notifier.handle_build_completion = AsyncMock()

    with (
        patch("app.pipelines.build.get_db", mock_get_db),
        patch(
            "app.services.github_actions.GitHubActionsService.check_run_was_cancelled"
        ) as mock_check_cancelled,
        patch("app.pipelines.build.GitHubNotifier", return_value=notifier),
        patch.object(
            build_pipeline, "create_pipeline", new_callable=AsyncMock
        ) as mock_create,
    ):
        mock_check_cancelled.side_effect = Exception("API error")

        pipeline, _updates = await build_pipeline.handle_status_callback(
            sample_pipeline.id, {"status": "cancelled"}
        )
        await finish_deferred_build(build_pipeline, deferred)

    assert pipeline.status == PipelineStatus.CANCELLED
    mock_create.assert_not_awaited()
    notifier.handle_build_completion.assert_awaited_once_with(
        sample_pipeline, "cancelled", flat_manager_client=None, auto_retry=None
    )


@pytest.mark.parametrize(
    ("detected_app_id", "status_code"),
    [("org.real.AppId", 200), ("org.other.AppId", 400)],
)
def test_pipeline_metadata_callback_submission_app_id(
    mock_get_db, sample_pipeline, detected_app_id, status_code
):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id
    sample_pipeline.app_id = "flathub"
    sample_pipeline.params = {"repo": "flathub/flathub"}
    sample_pipeline.build_id = 12345

    mock_get_db_session = create_mock_get_db(mock_get_db)
    create_token_subset = AsyncMock(return_value="scoped-token")

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
        patch(
            "app.utils.flat_manager.FlatManagerClient.create_token_subset",
            create_token_subset,
        ),
    ):
        mock_get_db.get.return_value = sample_pipeline
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/metadata",
            json={"app_id": "org.real.AppId"},
            headers=headers,
        )
        assert response.status_code == 200
        assert response.json()["app_id"] == "org.real.AppId"
        assert response.json()["flat_manager_token"] == "scoped-token"

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/metadata",
            json={"app_id": detected_app_id},
            headers=headers,
        )

    assert response.status_code == status_code
    assert sample_pipeline.app_id == "org.real.AppId"
    create_token_subset.assert_awaited_with(build_id=12345, app_id="org.real.AppId")


@pytest.mark.parametrize(
    "detected_app_id",
    ["org.real.App$(id)", "org.real.App\nBASH_ENV=x", "org.App", "1org.real.App"],
)
def test_pipeline_metadata_callback_rejects_invalid_app_id(
    mock_get_db, sample_pipeline, detected_app_id
):
    test_client = TestClient(app)
    sample_pipeline.app_id = "flathub"
    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline
        response = test_client.post(
            f"/api/pipelines/{sample_pipeline.id}/callback/metadata",
            json={"app_id": detected_app_id},
            headers={"Authorization": "Bearer test_token_12345"},
        )

    assert response.status_code == 400
    assert sample_pipeline.app_id == "flathub"


def test_pipeline_metadata_callback_end_of_life(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline

        data = {
            "end_of_life": "This application has been replaced by org.flathub.NewApp.",
            "end_of_life_rebase": "org.flathub.NewApp",
        }
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/metadata",
            json=data,
            headers=headers,
        )

    assert response.status_code == 200
    assert (
        response.json()["end_of_life"]
        == "This application has been replaced by org.flathub.NewApp."
    )
    assert response.json()["end_of_life_rebase"] == "org.flathub.NewApp"
    assert (
        sample_pipeline.end_of_life
        == "This application has been replaced by org.flathub.NewApp."
    )
    assert sample_pipeline.end_of_life_rebase == "org.flathub.NewApp"


def test_pipeline_metadata_callback_records_verified_sha(mock_get_db, sample_pipeline):
    test_client = TestClient(app)
    pipeline_id = sample_pipeline.id
    sample_pipeline.params = {"sha": "a" * 40}
    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline
        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/metadata",
            json={"verified_sha": "a" * 40},
            headers={"Authorization": "Bearer test_token_12345"},
        )

    assert response.status_code == 200
    assert response.json()["verified_sha"] == "a" * 40
    assert sample_pipeline.params["verified_sha"] == "a" * 40


def test_pipeline_metadata_callback_rejects_wrong_verified_sha(
    mock_get_db, sample_pipeline
):
    test_client = TestClient(app)
    pipeline_id = sample_pipeline.id
    sample_pipeline.params = {"sha": "a" * 40}
    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline
        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/metadata",
            json={"verified_sha": "b" * 40},
            headers={"Authorization": "Bearer test_token_12345"},
        )

    assert response.status_code == 400
    assert "does not match" in response.json()["detail"]
    assert "verified_sha" not in sample_pipeline.params


def test_pipeline_metadata_callback_invalid_token(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline

        data = {"app_id": "org.real.AppId"}
        headers = {"Authorization": "Bearer wrong_token"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/metadata",
            json=data,
            headers=headers,
        )

    assert response.status_code == 401
    assert "Invalid callback token" in response.json()["detail"]


def test_pipeline_log_url_callback_success(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
        patch("app.pipelines.build.GitHubNotifier") as mock_notifier_class,
    ):
        mock_get_db.get.return_value = sample_pipeline
        mock_notifier = MagicMock()
        mock_notifier.handle_build_started = AsyncMock()
        mock_notifier_class.return_value = mock_notifier

        data = {"log_url": "https://github.com/flathub-infra/builds/runs/12345"}
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/log_url", json=data, headers=headers
        )

    assert response.status_code == 200
    assert (
        response.json()["log_url"]
        == "https://github.com/flathub-infra/builds/runs/12345"
    )
    assert (
        sample_pipeline.log_url == "https://github.com/flathub-infra/builds/runs/12345"
    )
    mock_notifier.handle_build_started.assert_called_once()


def test_pipeline_log_url_callback_cancelled_pipeline(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id
    sample_pipeline.status = PipelineStatus.CANCELLED
    sample_pipeline.provider_data = {
        "owner": "flathub-infra",
        "repo": "vorarbeiter",
    }

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
        patch("app.pipelines.build.GitHubNotifier") as mock_notifier_class,
        patch("app.pipelines.build.GitHubActionsService") as mock_actions_class,
    ):
        mock_get_db.get.return_value = sample_pipeline
        mock_notifier = MagicMock()
        mock_notifier.handle_build_started = AsyncMock()
        mock_notifier_class.return_value = mock_notifier
        mock_actions_class.return_value.cancel = AsyncMock(return_value=True)

        data = {"log_url": "https://github.com/flathub-infra/builds/runs/12345"}
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/log_url", json=data, headers=headers
        )

    assert response.status_code == 200
    assert (
        response.json()["log_url"]
        == "https://github.com/flathub-infra/builds/runs/12345"
    )
    assert (
        sample_pipeline.log_url == "https://github.com/flathub-infra/builds/runs/12345"
    )
    assert sample_pipeline.provider_data == {
        "owner": "flathub-infra",
        "repo": "vorarbeiter",
        "run_id": "12345",
    }
    mock_actions_class.return_value.cancel.assert_awaited_once_with(
        str(pipeline_id), sample_pipeline.provider_data
    )
    mock_notifier.handle_build_started.assert_not_called()


def test_pipeline_log_url_callback_already_set(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id
    sample_pipeline.log_url = "https://github.com/existing/run/999"

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline

        data = {"log_url": "https://github.com/flathub-infra/builds/runs/12345"}
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/log_url", json=data, headers=headers
        )

    assert response.status_code == 409
    assert "Log URL already set" in response.json()["detail"]


def test_pipeline_log_url_callback_missing_log_url(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline

        data: dict[str, str] = {}
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/log_url", json=data, headers=headers
        )

    assert response.status_code == 400
    assert "log_url is required" in response.json()["detail"]


def test_pipeline_status_callback_success(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id
    sample_pipeline.status = PipelineStatus.RUNNING
    sample_pipeline.build_id = 123
    sample_pipeline.params = {"sha": "abc123", "repo": "flathub/test-app"}

    mock_flat_manager = MagicMock()
    mock_flat_manager.commit = AsyncMock()

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
        patch("app.pipelines.build.FlatManagerClient") as mock_fm_class,
        patch("app.pipelines.build.GitHubNotifier") as mock_notifier_class,
        patch.object(
            BuildPipeline,
            "start_pending_builds",
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        mock_fm_class.return_value = mock_flat_manager
        mock_get_db.get.return_value = sample_pipeline
        mock_notifier = MagicMock()
        mock_notifier.handle_build_completion = AsyncMock()
        mock_notifier_class.return_value = mock_notifier

        data = {"status": "success"}
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/status", json=data, headers=headers
        )

    assert response.status_code == 200
    assert response.json()["pipeline_status"] == "success"
    assert sample_pipeline.status == PipelineStatus.SUCCEEDED
    assert sample_pipeline.finished_at is not None


def test_pipeline_status_callback_already_finalized(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id
    sample_pipeline.status = PipelineStatus.SUCCEEDED

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline

        data = {"status": "success"}
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/status", json=data, headers=headers
        )

    assert response.status_code == 409
    assert "Pipeline status already finalized" in response.json()["detail"]


def test_pipeline_status_callback_rejected_for_cancelled(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id
    sample_pipeline.status = PipelineStatus.CANCELLED

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline

        data = {"status": "success"}
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/status", json=data, headers=headers
        )

    assert response.status_code == 409
    assert "Pipeline status already finalized" in response.json()["detail"]


def test_pipeline_status_callback_rejected_for_superseded(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id
    sample_pipeline.status = PipelineStatus.SUPERSEDED

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/status",
            json={"status": "cancelled"},
            headers={"Authorization": "Bearer test_token_12345"},
        )

    assert response.status_code == 409
    assert "Pipeline status already finalized" in response.json()["detail"]
    assert sample_pipeline.status == PipelineStatus.SUPERSEDED


def test_pipeline_status_callback_missing_status(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline

        data: dict[str, str] = {}
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/status", json=data, headers=headers
        )

    assert response.status_code == 400
    assert "status is required" in response.json()["detail"]


def test_pipeline_reprocheck_callback_success(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    reprocheck_pipeline_id = uuid.uuid4()
    original_pipeline_id = uuid.uuid4()

    reprocheck_pipeline = Pipeline(
        id=reprocheck_pipeline_id,
        app_id="org.test.App",
        status=PipelineStatus.RUNNING,
        params={"workflow_id": "reprocheck.yml"},
        callback_token="reprocheck_token",
        created_at=datetime.now(UTC),
        triggered_by=PipelineTrigger.MANUAL,
        provider_data={},
    )

    Pipeline(
        id=original_pipeline_id,
        app_id="org.test.App",
        status=PipelineStatus.PUBLISHED,
        params={},
        callback_token="original_token",
        created_at=datetime.now(UTC),
        triggered_by=PipelineTrigger.MANUAL,
        provider_data={},
    )

    mock_db = AsyncMock(spec=AsyncSession)
    mock_db.get.side_effect = [
        reprocheck_pipeline,
        reprocheck_pipeline,
    ]
    mock_db.commit = AsyncMock()
    mock_db.flush = AsyncMock()

    mock_check_result = AsyncMock()
    mock_check_result.first = lambda: (
        str(original_pipeline_id),
        None,
    )  # id, repro_pipeline_id (None means not set)
    mock_db.execute.return_value = mock_check_result

    mock_update_db = AsyncMock(spec=AsyncSession)
    mock_update_db.execute = AsyncMock()
    mock_update_db.commit = AsyncMock()

    mock_get_db_session = create_mock_get_db(mock_db)

    call_count = 0

    def get_db_side_effect():
        nonlocal call_count
        call_count += 1
        if call_count <= 2:  # First two calls for routes
            return mock_get_db_session()
        else:  # Third call is for the UPDATE transaction in build.py
            return AsyncMock(__aenter__=AsyncMock(return_value=mock_update_db))

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", side_effect=get_db_side_effect),
        patch.object(
            BuildPipeline, "start_pending_builds", new=AsyncMock(return_value=[])
        ),
    ):
        data = {"status": "success", "build_pipeline_id": str(original_pipeline_id)}
        headers = {"Authorization": "Bearer reprocheck_token"}

        response = test_client.post(
            f"/api/pipelines/{reprocheck_pipeline_id}/callback/reprocheck",
            json=data,
            headers=headers,
        )

    assert response.status_code == 200
    assert response.json()["pipeline_status"] == "success"
    assert reprocheck_pipeline.status == PipelineStatus.SUCCEEDED
    assert mock_db.execute.call_count == 1
    check_call = mock_db.execute.call_args_list[0]
    assert "SELECT id, repro_pipeline_id FROM pipeline" in str(check_call[0][0])
    assert mock_update_db.execute.call_count == 1  # UPDATE
    update_call = mock_update_db.execute.call_args_list[0]
    assert "UPDATE pipeline SET repro_pipeline_id" in str(update_call[0][0])
    mock_update_db.commit.assert_called_once()


def test_pipeline_reprocheck_callback_missing_status(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline

        data = {"build_pipeline_id": str(uuid.uuid4())}
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/reprocheck",
            json=data,
            headers=headers,
        )

    assert response.status_code == 400
    assert "status is required" in response.json()["detail"]


def test_pipeline_cost_callback_success(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline

        data = {"cost": 0.0234}
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/cost", json=data, headers=headers
        )

    assert response.status_code == 200
    assert response.json()["total_cost"] == 0.0234
    assert sample_pipeline.total_cost == 0.0234


def test_pipeline_cost_callback_invalid_token(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline

        data = {"cost": 0.0234}
        headers = {"Authorization": "Bearer wrong_token"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/cost", json=data, headers=headers
        )

    assert response.status_code == 401
    assert "Invalid callback token" in response.json()["detail"]


def test_pipeline_cost_callback_accumulates(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id
    sample_pipeline.total_cost = 0.01

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline

        data = {"cost": 0.02}
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/cost", json=data, headers=headers
        )

    assert response.status_code == 200
    assert response.json()["total_cost"] == 0.03
    assert sample_pipeline.total_cost == 0.03


def test_pipeline_cost_callback_missing_cost(mock_get_db, sample_pipeline):
    test_client = TestClient(app)

    pipeline_id = sample_pipeline.id

    mock_get_db_session = create_mock_get_db(mock_get_db)

    with (
        patch("app.routes.pipelines.get_db", mock_get_db_session),
        patch("app.pipelines.build.get_db", mock_get_db_session),
    ):
        mock_get_db.get.return_value = sample_pipeline

        data: dict[str, str] = {}
        headers = {"Authorization": "Bearer test_token_12345"}

        response = test_client.post(
            f"/api/pipelines/{pipeline_id}/callback/cost", json=data, headers=headers
        )

    assert response.status_code == 400
    assert "cost is required" in response.json()["detail"]


@pytest.mark.asyncio
async def test_supersedes_running_pipeline_on_start():
    """Test that starting a new pipeline supersedes conflicting RUNNING pipelines."""
    new_pipeline_id = uuid.uuid4()
    old_pipeline_id = uuid.uuid4()

    old_pipeline = Pipeline(
        id=old_pipeline_id,
        app_id="org.example.app",
        params={"ref": "refs/heads/master"},
        status=PipelineStatus.RUNNING,
        flat_manager_repo="stable",
        build_id=111,
        provider_data={"run_id": "12345"},
        callback_token=str(uuid.uuid4()),
    )

    new_pipeline = Pipeline(
        id=new_pipeline_id,
        app_id="org.example.app",
        params={"ref": "refs/heads/master"},
        status=PipelineStatus.PENDING,
        provider_data={},
        created_at=datetime.now(UTC),
        callback_token=str(uuid.uuid4()),
    )

    mock_db_session = AsyncMock(spec=AsyncSession)
    mock_db_session.get.return_value = new_pipeline

    mock_execute_result = MagicMock()
    mock_execute_result.scalars.return_value.all.return_value = [old_pipeline]
    mock_db_session.execute.return_value = mock_execute_result

    mock_httpx_instance = MagicMock()
    mock_httpx_instance.post = AsyncMock()
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json.return_value = {"id": 99999, "token": "test-token"}
    mock_httpx_instance.post.return_value = mock_response

    mock_github_provider = AsyncMock(spec=GitHubActionsService)
    mock_github_provider.dispatch = AsyncMock(return_value={"dispatch_result": "ok"})

    mock_flat_manager = MagicMock()
    mock_flat_manager.create_build = AsyncMock(return_value={"id": 99999})
    mock_flat_manager.create_token_subset = AsyncMock(return_value="upload-token")
    mock_flat_manager.get_build_url = MagicMock(
        return_value="https://flat-manager/build/99999"
    )
    mock_flat_manager.purge = AsyncMock()

    mock_github_actions_cancel = AsyncMock()

    with (
        patch("app.pipelines.build.get_db") as mock_get_db,
        patch("httpx2.AsyncClient") as mock_httpx_client,
        patch("app.pipelines.build.GitHubActionsService") as mock_github_actions_class,
    ):
        mock_get_db.return_value.__aenter__.return_value = mock_db_session
        mock_httpx_client.return_value.__aenter__.return_value = mock_httpx_instance
        mock_github_actions_class.return_value.cancel = mock_github_actions_cancel

        build_pipeline = BuildPipeline()
        build_pipeline.provider = mock_github_provider
        build_pipeline.flat_manager = mock_flat_manager

        await build_pipeline.start_pipeline(new_pipeline_id)

    assert old_pipeline.status == PipelineStatus.SUPERSEDED
    mock_flat_manager.purge.assert_called_once_with(111)
    mock_github_actions_cancel.assert_called_once_with(
        str(old_pipeline_id), {"run_id": "12345"}
    )


@pytest.mark.asyncio
async def test_does_not_supersede_test_repo_pipelines():
    """Test that pipelines in 'test' repo are NOT superseded."""
    new_pipeline_id = uuid.uuid4()
    old_pipeline_id = uuid.uuid4()

    old_pipeline = Pipeline(
        id=old_pipeline_id,
        app_id="org.example.app",
        params={"ref": "refs/pull/123/head"},
        status=PipelineStatus.RUNNING,
        flat_manager_repo="test",
        build_id=111,
        provider_data={"run_id": "12345"},
        callback_token=str(uuid.uuid4()),
    )

    new_pipeline = Pipeline(
        id=new_pipeline_id,
        app_id="org.example.app",
        params={"ref": "refs/pull/456/head"},
        status=PipelineStatus.PENDING,
        provider_data={},
        callback_token=str(uuid.uuid4()),
    )

    mock_db_session = AsyncMock(spec=AsyncSession)
    mock_db_session.get.return_value = new_pipeline

    mock_execute_result = MagicMock()
    mock_execute_result.scalars.return_value.all.return_value = []
    mock_db_session.execute.return_value = mock_execute_result

    mock_httpx_instance = MagicMock()
    mock_httpx_instance.post = AsyncMock()
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json.return_value = {"id": 99999, "token": "test-token"}
    mock_httpx_instance.post.return_value = mock_response

    mock_github_provider = AsyncMock(spec=GitHubActionsService)
    mock_github_provider.dispatch = AsyncMock(return_value={"dispatch_result": "ok"})

    mock_flat_manager = MagicMock()
    mock_flat_manager.create_build = AsyncMock(return_value={"id": 99999})
    mock_flat_manager.create_token_subset = AsyncMock(return_value="upload-token")
    mock_flat_manager.get_build_url = MagicMock(
        return_value="https://flat-manager/build/99999"
    )
    mock_flat_manager.purge = AsyncMock()

    with (
        patch("app.pipelines.build.get_db") as mock_get_db,
        patch("httpx2.AsyncClient") as mock_httpx_client,
    ):
        mock_get_db.return_value.__aenter__.return_value = mock_db_session
        mock_httpx_client.return_value.__aenter__.return_value = mock_httpx_instance

        build_pipeline = BuildPipeline()
        build_pipeline.provider = mock_github_provider
        build_pipeline.flat_manager = mock_flat_manager

        await build_pipeline.start_pipeline(new_pipeline_id)

    assert old_pipeline.status == PipelineStatus.RUNNING
    mock_flat_manager.purge.assert_not_called()


@pytest.mark.asyncio
async def test_supersedes_pending_pipeline_without_build_id():
    """Test that PENDING pipelines without build_id are superseded gracefully."""
    new_pipeline_id = uuid.uuid4()
    old_pipeline_id = uuid.uuid4()

    old_pipeline = Pipeline(
        id=old_pipeline_id,
        app_id="org.example.app",
        params={"ref": "refs/heads/beta"},
        status=PipelineStatus.PENDING,
        flat_manager_repo="beta",
        build_id=None,
        provider_data={},
        callback_token=str(uuid.uuid4()),
    )

    new_pipeline = Pipeline(
        id=new_pipeline_id,
        app_id="org.example.app",
        params={"ref": "refs/heads/beta"},
        status=PipelineStatus.PENDING,
        provider_data={},
        created_at=datetime.now(UTC),
        callback_token=str(uuid.uuid4()),
    )

    mock_db_session = AsyncMock(spec=AsyncSession)
    mock_db_session.get.return_value = new_pipeline

    mock_execute_result = MagicMock()
    mock_execute_result.scalars.return_value.all.return_value = [old_pipeline]
    mock_db_session.execute.return_value = mock_execute_result

    mock_httpx_instance = MagicMock()
    mock_httpx_instance.post = AsyncMock()
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json.return_value = {"id": 99999, "token": "test-token"}
    mock_httpx_instance.post.return_value = mock_response

    mock_github_provider = AsyncMock(spec=GitHubActionsService)
    mock_github_provider.dispatch = AsyncMock(return_value={"dispatch_result": "ok"})

    mock_flat_manager = MagicMock()
    mock_flat_manager.create_build = AsyncMock(return_value={"id": 99999})
    mock_flat_manager.create_token_subset = AsyncMock(return_value="upload-token")
    mock_flat_manager.get_build_url = MagicMock(
        return_value="https://flat-manager/build/99999"
    )
    mock_flat_manager.purge = AsyncMock()

    with (
        patch("app.pipelines.build.get_db") as mock_get_db,
        patch("httpx2.AsyncClient") as mock_httpx_client,
    ):
        mock_get_db.return_value.__aenter__.return_value = mock_db_session
        mock_httpx_client.return_value.__aenter__.return_value = mock_httpx_instance

        build_pipeline = BuildPipeline()
        build_pipeline.provider = mock_github_provider
        build_pipeline.flat_manager = mock_flat_manager

        await build_pipeline.start_pipeline(new_pipeline_id)

    assert old_pipeline.status == PipelineStatus.SUPERSEDED
    mock_flat_manager.purge.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "old_ref,expected",
    [
        ("refs/heads/branch/26.08", PipelineStatus.SUPERSEDED),
        ("refs/heads/branch/25.08", PipelineStatus.RUNNING),
    ],
)
async def test_start_supersedes_stable_build_by_ref(
    db_session_maker, old_ref, expected
):
    now = datetime.now(UTC)
    old, new = (
        Pipeline(
            app_id="org.example.app",
            params={"ref": ref, "build_type": "default"},
            status=status,
            flat_manager_repo="stable",
            provider_data={},
            created_at=created_at,
        )
        for ref, status, created_at in (
            (old_ref, PipelineStatus.RUNNING, now - timedelta(minutes=5)),
            ("refs/heads/branch/26.08", PipelineStatus.PENDING, now),
        )
    )
    async with db_session_maker() as db:
        db.add_all([old, new])
        await db.commit()

    build_pipeline = BuildPipeline()
    build_pipeline.provider = AsyncMock(spec=GitHubActionsService)
    build_pipeline.provider.dispatch.return_value = {}
    build_pipeline.flat_manager = MagicMock()
    build_pipeline.flat_manager.create_build = AsyncMock(return_value={"id": 1})
    build_pipeline.flat_manager.create_token_subset = AsyncMock(return_value="t")
    with patch("app.pipelines.build.cancel_pipeline", new_callable=AsyncMock) as cancel:
        await build_pipeline.start_pipeline(new.id)

    assert cancel.await_count == (expected == PipelineStatus.SUPERSEDED)
    async with db_session_maker() as db:
        assert (await db.get(Pipeline, old.id)).status == expected


@pytest.mark.asyncio
async def test_starting_older_pipeline_keeps_newer_running(db_session_maker):
    now = datetime.now(UTC)
    older = Pipeline(
        app_id="org.example.app",
        params={"ref": "refs/heads/master", "build_type": "default"},
        status=PipelineStatus.PENDING,
        flat_manager_repo="stable",
        provider_data={},
        created_at=now - timedelta(minutes=5),
    )
    newer = Pipeline(
        app_id="org.example.app",
        params={"ref": "refs/heads/master", "build_type": "default"},
        status=PipelineStatus.RUNNING,
        flat_manager_repo="stable",
        provider_data={},
        created_at=now,
    )
    async with db_session_maker() as db:
        db.add_all([older, newer])
        await db.commit()

    build_pipeline = BuildPipeline()
    build_pipeline.provider = AsyncMock(spec=GitHubActionsService)
    build_pipeline.provider.dispatch.return_value = {}
    build_pipeline.flat_manager = MagicMock()
    build_pipeline.flat_manager.create_build = AsyncMock(return_value={"id": 1})
    build_pipeline.flat_manager.create_token_subset = AsyncMock(return_value="t")
    with patch("app.pipelines.build.cancel_pipeline", new_callable=AsyncMock) as cancel:
        await build_pipeline.start_pipeline(older.id)

    cancel.assert_not_awaited()
    async with db_session_maker() as db:
        assert (await db.get(Pipeline, older.id)).status == PipelineStatus.RUNNING
        assert (await db.get(Pipeline, newer.id)).status == PipelineStatus.RUNNING


@pytest.mark.asyncio
async def test_numeric_uuid_round_trip(db_session_maker):
    numeric_uuid = uuid.UUID("1e" + "9" * 30)
    async with db_session_maker() as db:
        db.add_all(
            [
                Pipeline(id=numeric_uuid, app_id="org.example.One", params={}),
                Pipeline(app_id="org.example.Two", params={}),
            ]
        )
        await db.commit()

    async with db_session_maker() as db:
        pipeline = await db.get(Pipeline, numeric_uuid)
        assert pipeline is not None
        assert pipeline.id == numeric_uuid


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "old_ref,expected",
    [
        ("refs/pull/123/head", PipelineStatus.SUPERSEDED),
        ("refs/pull/456/head", PipelineStatus.RUNNING),
    ],
)
async def test_supersede_conflicting_test_pipelines_by_ref(
    db_session_maker, old_ref, expected
):
    old_pipeline = Pipeline(
        app_id="org.example.app",
        params={"ref": old_ref},
        status=PipelineStatus.RUNNING,
        flat_manager_repo="test",
        build_id=111,
        provider_data={"run_id": "12345"},
    )
    new_pipeline = Pipeline(
        app_id="org.example.app",
        params={"ref": "refs/pull/123/head", "build_type": "medium"},
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
        provider_data={},
    )
    async with db_session_maker() as db:
        db.add_all([old_pipeline, new_pipeline])
        await db.commit()

    with patch("app.pipelines.build.cancel_pipeline", new_callable=AsyncMock) as cancel:
        await BuildPipeline().supersede_conflicting_test_pipelines(new_pipeline.id)

    async with db_session_maker() as db:
        current = await db.get(Pipeline, old_pipeline.id)
        assert current.status == expected
    if expected == PipelineStatus.SUPERSEDED:
        cancel.assert_awaited_once()
    else:
        cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_supersede_reports_only_running_pr_builds(db_session_maker):
    ref = "refs/pull/7/head"
    running = Pipeline(
        app_id="org.example.app",
        params={"ref": ref, "repo": "flathub/org.example.app", "pr_number": "7"},
        status=PipelineStatus.RUNNING,
        flat_manager_repo="test",
        provider_data={},
    )
    pending = Pipeline(
        app_id="org.example.app",
        params={"ref": ref, "repo": "flathub/org.example.app", "pr_number": "7"},
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
        provider_data={},
    )
    new = Pipeline(
        app_id="org.example.app",
        params={"ref": ref, "repo": "flathub/org.example.app", "pr_number": "7"},
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
        provider_data={},
    )
    async with db_session_maker() as db:
        db.add_all([running, pending, new])
        await db.commit()

    with (
        patch("app.pipelines.build.cancel_pipeline", new_callable=AsyncMock),
        patch(
            "app.pipelines.build.GitHubNotifier.handle_build_superseded",
            new_callable=AsyncMock,
            side_effect=RuntimeError("GitHub down"),
        ) as superseded,
    ):
        await BuildPipeline().supersede_conflicting_test_pipelines(new.id)

    superseded.assert_awaited_once()
    assert superseded.await_args_list[0].args[0].id == running.id
    async with db_session_maker() as db:
        assert (await db.get(Pipeline, running.id)).status == PipelineStatus.SUPERSEDED
        assert (await db.get(Pipeline, pending.id)).status == PipelineStatus.SUPERSEDED


@pytest.mark.asyncio
async def test_start_pending_builds_selects_due_rows_and_respects_spot_capacity(
    db_session_maker,
):
    now = datetime.now(UTC).timestamp()
    pipelines = [
        Pipeline(
            app_id="org.example.default",
            params={"ref": "refs/pull/1/head", "start_after": now - 1},
            status=PipelineStatus.PENDING,
            flat_manager_repo="test",
            provider_data={},
        ),
        Pipeline(
            app_id="org.example.medium",
            params={
                "ref": "refs/pull/2/head",
                "build_type": "medium",
                "start_after": now - 1,
            },
            status=PipelineStatus.PENDING,
            flat_manager_repo="test",
            provider_data={},
        ),
        Pipeline(
            app_id="org.example.future",
            params={
                "ref": "refs/pull/3/head",
                "build_type": "medium",
                "start_after": now + 300,
            },
            status=PipelineStatus.PENDING,
            flat_manager_repo="test",
            provider_data={},
        ),
    ]
    async with db_session_maker() as db:
        db.add_all(pipelines)
        await db.commit()
        ids = [row.id for row in pipelines]

    build_pipeline = BuildPipeline()

    async def start(pipeline_id):
        async with db_session_maker() as db:
            row = await db.get(Pipeline, pipeline_id)
            row.status = PipelineStatus.RUNNING
            await db.commit()
            return row

    build_pipeline.start_pipeline = AsyncMock(side_effect=start)
    build_pipeline._count_running_spot_builds = AsyncMock(return_value=2)

    with patch("app.pipelines.build.settings.max_concurrent_builds", 2):
        started_ids = await build_pipeline.start_pending_builds()

    assert started_ids == [ids[0]]
    build_pipeline.start_pipeline.assert_awaited_once_with(ids[0])
    async with db_session_maker() as db:
        states = [await db.get(Pipeline, pipeline_id) for pipeline_id in ids]
    assert [row.status for row in states] == [
        PipelineStatus.RUNNING,
        PipelineStatus.PENDING,
        PipelineStatus.PENDING,
    ]


@pytest.mark.asyncio
async def test_start_pending_builds_starts_due_spot_rows_with_unlimited_capacity(
    db_session_maker,
):
    now = datetime.now(UTC).timestamp()
    due = Pipeline(
        app_id="org.example.due",
        params={
            "ref": "refs/pull/1/head",
            "build_type": "large",
            "start_after": now - 1,
        },
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
        provider_data={},
    )
    future = Pipeline(
        app_id="org.example.future",
        params={
            "ref": "refs/pull/2/head",
            "build_type": "large",
            "start_after": now + 300,
        },
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
        provider_data={},
    )
    async with db_session_maker() as db:
        db.add_all([due, future])
        await db.commit()

    build_pipeline = BuildPipeline()

    async def start(pipeline_id):
        async with db_session_maker() as db:
            row = await db.get(Pipeline, pipeline_id)
            row.status = PipelineStatus.RUNNING
            await db.commit()
            return row

    build_pipeline.start_pipeline = AsyncMock(side_effect=start)
    with patch("app.pipelines.build.settings.max_concurrent_builds", 0):
        started_ids = await build_pipeline.start_pending_builds()

    assert started_ids == [due.id]
    async with db_session_maker() as db:
        assert (await db.get(Pipeline, due.id)).status == PipelineStatus.RUNNING
        assert (await db.get(Pipeline, future.id)).status == PipelineStatus.PENDING


@pytest.mark.asyncio
async def test_debounced_replacement_order_keeps_newer_request(db_session_maker):
    now = datetime.now(UTC).timestamp()
    older = Pipeline(
        app_id="org.example.app",
        params={"ref": "refs/pull/1/head", "start_after": now + 180},
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
        provider_data={},
    )
    newer = Pipeline(
        app_id="org.example.app",
        params={"ref": "refs/pull/1/head", "start_after": now + 300},
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
        provider_data={},
    )
    async with db_session_maker() as db:
        db.add_all([older, newer])
        await db.commit()

    build = BuildPipeline()
    await build.supersede_conflicting_test_pipelines(older.id)
    async with db_session_maker() as db:
        assert (await db.get(Pipeline, older.id)).status == PipelineStatus.SUPERSEDED
        assert (await db.get(Pipeline, newer.id)).status == PipelineStatus.PENDING

    await build.supersede_conflicting_test_pipelines(newer.id)
    async with db_session_maker() as db:
        assert (await db.get(Pipeline, newer.id)).status == PipelineStatus.PENDING


@pytest.mark.asyncio
async def test_start_pipeline_leaves_spot_build_pending_at_capacity(
    db_session_maker,
):
    running = Pipeline(
        app_id="org.example.running",
        params={"ref": "refs/pull/1/head", "build_type": "large"},
        status=PipelineStatus.RUNNING,
        flat_manager_repo="test",
        provider_data={},
    )
    pending = Pipeline(
        app_id="org.example.pending",
        params={"ref": "refs/pull/2/head", "build_type": "medium"},
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
        provider_data={},
    )
    async with db_session_maker() as db:
        db.add_all([running, pending])
        await db.commit()

    build_pipeline = BuildPipeline()
    build_pipeline.flat_manager = MagicMock(create_build=AsyncMock())
    build_pipeline.provider = AsyncMock(spec=GitHubActionsService)
    with patch("app.pipelines.build.settings.max_concurrent_builds", 1):
        started = await build_pipeline.start_pipeline(pending.id)

    assert started.status == PipelineStatus.PENDING
    build_pipeline.flat_manager.create_build.assert_not_awaited()
    build_pipeline.provider.dispatch.assert_not_awaited()
    async with db_session_maker() as db:
        assert (await db.get(Pipeline, pending.id)).status == PipelineStatus.PENDING


@pytest.mark.asyncio
async def test_start_pending_builds_starts_default_at_zero_spot_capacity(
    db_session_maker,
):
    due_default = Pipeline(
        app_id="org.example.default",
        params={
            "ref": "refs/pull/1/head",
            "start_after": datetime.now(UTC).timestamp() - 1,
        },
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
        provider_data={},
    )
    due_medium = Pipeline(
        app_id="org.example.medium",
        params={
            "ref": "refs/pull/2/head",
            "build_type": "medium",
            "start_after": datetime.now(UTC).timestamp() - 1,
        },
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
        provider_data={},
    )
    async with db_session_maker() as db:
        db.add_all([due_default, due_medium])
        await db.commit()

    build = BuildPipeline()

    async def start(pipeline_id):
        async with db_session_maker() as db:
            row = await db.get(Pipeline, pipeline_id)
            row.status = PipelineStatus.RUNNING
            await db.commit()
            return row

    build.start_pipeline = AsyncMock(side_effect=start)
    build._count_running_spot_builds = AsyncMock(return_value=20)
    with patch("app.pipelines.build.settings.max_concurrent_builds", 20):
        started = await build.start_pending_builds()

    assert started == [due_default.id]
    async with db_session_maker() as db:
        assert (await db.get(Pipeline, due_default.id)).status == PipelineStatus.RUNNING
        assert (await db.get(Pipeline, due_medium.id)).status == PipelineStatus.PENDING


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "new_repo,new_status",
    [
        ("stable", PipelineStatus.PENDING),
        ("test", PipelineStatus.CANCELLED),
    ],
)
async def test_supersede_skips_non_test_or_cancelled_new_pipeline(
    db_session_maker, new_repo, new_status
):
    old = Pipeline(
        app_id="org.example.app",
        params={"ref": "refs/pull/1/head"},
        status=PipelineStatus.RUNNING,
        flat_manager_repo="test",
        provider_data={},
    )
    new = Pipeline(
        app_id="org.example.app",
        params={"ref": "refs/pull/1/head"},
        status=new_status,
        flat_manager_repo=new_repo,
        provider_data={},
    )
    async with db_session_maker() as db:
        db.add_all([old, new])
        await db.commit()

    with patch("app.pipelines.build.cancel_pipeline", new_callable=AsyncMock) as cancel:
        await BuildPipeline().supersede_conflicting_test_pipelines(new.id)
    async with db_session_maker() as db:
        current = await db.get(Pipeline, old.id)
        assert current.status == PipelineStatus.RUNNING
    cancel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flat_manager_repo, build_type, can_start, expected",
    [
        ("stable", "medium", True, False),
        ("test", "default", True, False),
        ("test", "medium", True, False),
        ("test", "medium", False, True),
        ("test", "large", False, True),
        ("test", "large", True, False),
    ],
)
async def test_should_queue_test_build(
    flat_manager_repo, build_type, can_start, expected
):
    pipeline_id = uuid.uuid4()
    pipeline = Pipeline(
        id=pipeline_id,
        app_id="org.example.app",
        params={"ref": "refs/pull/1/head", "build_type": build_type},
        status=PipelineStatus.PENDING,
        flat_manager_repo=flat_manager_repo,
        provider_data={},
        callback_token=str(uuid.uuid4()),
    )

    mock_db_session = AsyncMock(spec=AsyncSession)
    mock_db_session.get.return_value = pipeline

    build_pipeline = BuildPipeline()
    build_pipeline._can_start_test_spot_build = AsyncMock(return_value=can_start)

    with patch("app.pipelines.build.get_db", create_mock_get_db(mock_db_session)):
        result = await build_pipeline.should_queue_test_build(pipeline_id)

    assert result is expected

    if flat_manager_repo == "test" and build_type in ("medium", "large"):
        build_pipeline._can_start_test_spot_build.assert_awaited_once_with(
            mock_db_session
        )
    else:
        build_pipeline._can_start_test_spot_build.assert_not_awaited()


@pytest.mark.asyncio
async def test_should_queue_debounced_default_build_without_capacity_check():
    pipeline_id = uuid.uuid4()
    pipeline = Pipeline(
        id=pipeline_id,
        app_id="org.example.app",
        params={
            "ref": "refs/pull/1/head",
            "build_type": "default",
            "start_after": datetime.now(UTC).timestamp() + 300,
        },
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
        provider_data={},
    )
    db = AsyncMock(spec=AsyncSession)
    db.get.return_value = pipeline
    build = BuildPipeline()
    build._can_start_test_spot_build = AsyncMock()

    with patch("app.pipelines.build.get_db", create_mock_get_db(db)):
        assert await build.should_queue_test_build(pipeline_id) is True

    build._can_start_test_spot_build.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_pending_builds_handles_non_value_error():
    pending_id_1 = uuid.uuid4()
    pending_id_2 = uuid.uuid4()

    pending_result = MagicMock()
    pending_result.all.return_value = [
        (pending_id_1, "default"),
        (pending_id_2, "default"),
    ]

    mock_db_session = AsyncMock(spec=AsyncSession)
    mock_db_session.execute = AsyncMock(return_value=pending_result)

    started_pipeline_2 = MagicMock(spec=Pipeline)
    started_pipeline_2.id = pending_id_2
    started_pipeline_2.status = PipelineStatus.RUNNING

    build_pipeline = BuildPipeline()
    build_pipeline.start_pipeline = AsyncMock(
        side_effect=[RuntimeError("flat-manager down"), started_pipeline_2]
    )

    with (
        patch("app.pipelines.build.get_db", create_mock_get_db(mock_db_session)),
        patch("app.pipelines.build.settings.max_concurrent_builds", 0),
    ):
        started_ids = await build_pipeline.start_pending_builds()

    assert started_ids == [pending_id_2]
    assert build_pipeline.start_pipeline.await_count == 2


@pytest.mark.asyncio
async def test_supersede_skips_when_test_pipeline_has_no_ref():
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="org.example.app",
        params={},
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
        provider_data={},
        callback_token=str(uuid.uuid4()),
    )

    mock_db_session = AsyncMock(spec=AsyncSession)
    mock_db_session.get.return_value = pipeline

    build_pipeline = BuildPipeline()
    with patch("app.pipelines.build.get_db", create_mock_get_db(mock_db_session)):
        await build_pipeline.supersede_conflicting_test_pipelines(pipeline.id)

    mock_db_session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_pending_pr_builds_selects_only_automatic_pending(
    db_session_maker,
):
    rows = [
        Pipeline(
            app_id="test-repo",
            params={"repo": repo, "ref": ref, "action": action},
            status=status,
            triggered_by=PipelineTrigger.WEBHOOK,
            provider_data={"run_id": "123"} if status == PipelineStatus.RUNNING else {},
            build_id=42 if status == PipelineStatus.RUNNING else None,
        )
        for repo, ref, action, status in (
            (
                "test-owner/test-repo",
                "refs/pull/123/head",
                "opened",
                PipelineStatus.PENDING,
            ),
            (
                "test-owner/test-repo",
                "refs/pull/123/head",
                None,
                PipelineStatus.PENDING,
            ),
            (
                "test-owner/test-repo",
                "refs/pull/123/head",
                "synchronize",
                PipelineStatus.RUNNING,
            ),
            ("other/test-repo", "refs/pull/123/head", "opened", PipelineStatus.PENDING),
            (
                "test-owner/test-repo",
                "refs/pull/124/head",
                "opened",
                PipelineStatus.PENDING,
            ),
        )
    ]
    async with db_session_maker() as db:
        db.add_all(rows)
        await db.commit()

    with patch("app.pipelines.build.get_app_p90_build_time", new_callable=AsyncMock):
        build = BuildPipeline()
        await build.cancel_pending_pr_builds("test-owner/test-repo", 123)
        async with db_session_maker() as db:
            current = [await db.get(Pipeline, row.id) for row in rows]
        assert [row.status for row in current] == [
            PipelineStatus.CANCELLED,
            PipelineStatus.PENDING,
            PipelineStatus.RUNNING,
            PipelineStatus.PENDING,
            PipelineStatus.PENDING,
        ]
        assert current[0].finished_at is not None
        assert current[2].build_id == 42
        assert current[2].provider_data == {"run_id": "123"}
        build.flat_manager.create_build = AsyncMock()
        build.provider.dispatch = AsyncMock()
        with pytest.raises(ValueError, match="not in PENDING state"):
            await build.start_pipeline(rows[0].id)
        build.flat_manager.create_build.assert_not_awaited()
        build.provider.dispatch.assert_not_awaited()
