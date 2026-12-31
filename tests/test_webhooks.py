import hashlib
import hmac
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient
from procrastinate.jobs import Job
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app import tasks
from app.config import settings
from app.main import app
from app.models import InactiveRepoSnapshot, Pipeline, PipelineStatus, PipelineTrigger
from app.routes.webhooks import (
    GITHUB_WEBHOOK_TASK,
    PushProcessingFailed,
    WebhookEvent,
    is_submodule_only_pr,
    process_github_webhook,
)
from tests.conftest import MockHttpxClient, create_mock_get_db

# Sample GitHub payloads (simplified)
SAMPLE_GITHUB_PAYLOAD: dict[str, Any] = {
    "repository": {"full_name": "test-owner/test-repo"},
    "sender": {"login": "test-actor"},
    "action": "opened",
    "pull_request": {
        "number": 123,
        "head": {
            "ref": "feature-branch",
            "sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        },
        "base": {
            "ref": "master",
        },
    },
}

SAMPLE_PUSH_PAYLOAD = {
    "repository": {"full_name": "test-owner/test-repo"},
    "sender": {"login": "test-actor"},
    "ref": "refs/heads/master",
    "before": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "after": "cccccccccccccccccccccccccccccccccccccccc",
    "commits": [{"id": "abc123"}],
}

# Sample payload for a comment with "bot, build"
SAMPLE_COMMENT_PAYLOAD = {
    "repository": {"full_name": "test-owner/test-repo"},
    "sender": {"login": "test-actor"},
    "action": "created",
    "comment": {"body": "bot, build"},
}

# Sample payload that should be ignored
SAMPLE_IGNORED_PAYLOAD_1 = {
    "repository": {"full_name": "test-owner/test-repo"},
    "sender": {"login": "test-actor"},
    "action": "closed",
}

# Ignore bot, build inside a quoted comment (reply)
SAMPLE_IGNORED_PAYLOAD_2 = {
    "repository": {"full_name": "test-owner/test-repo"},
    "sender": {"login": "test-actor"},
    "action": "created",
    "comment": {"body": "> foobar a long line.\r\n> \r\n> bot, build\r\n\r\nok!"},
}

# Ignore bot, build inside a code ticks
SAMPLE_IGNORED_PAYLOAD_3 = {
    "repository": {"full_name": "test-owner/test-repo"},
    "sender": {"login": "test-actor"},
    "action": "created",
    "comment": {"body": "`bot, build`"},
}

# Ignore bot, build inside a code ticks
SAMPLE_IGNORED_PAYLOAD_4 = {
    "repository": {"full_name": "test-owner/test-repo"},
    "sender": {"login": "test-actor"},
    "action": "created",
    "comment": {"body": "`I want to bot, build`"},
}

SAMPLE_IGNORED_PAYLOAD_5 = {
    "repository": {"full_name": "test-owner/test-repo"},
    "sender": {"login": "test-actor"},
    "action": "opened",
    "pull_request": {
        "number": 123,
        "head": {
            "ref": "feature-branch",
            "sha": "abcdef123456",
        },
        "base": {
            "ref": "abracadabra",
        },
    },
}

SAMPLE_IGNORED_BOT_PR_PAYLOAD = {
    "repository": {"full_name": "test-owner/test-repo"},
    "sender": {"login": "dependabot[bot]"},
    "action": "opened",
    "pull_request": {
        "number": 123,
        "head": {
            "ref": "feature-branch",
            "sha": "abcdef123456",
        },
        "base": {
            "ref": "main",
        },
    },
}

SAMPLE_GITHUB_ACTIONS_BOT_PAYLOAD = {
    "repository": {"full_name": "some-user/some-repo"},
    "sender": {"login": "github-actions[bot]"},
    "action": "created",
    "comment": {"body": "bot, build", "user": {"login": "github-actions[bot]"}},
}

SAMPLE_GITHUB_ACTIONS_BOT_FLATHUB_PAYLOAD = {
    "repository": {"full_name": "flathub/flathub"},
    "sender": {"login": "github-actions[bot]"},
    "action": "created",
    "comment": {"body": "bot, build", "user": {"login": "github-actions[bot]"}},
}

SAMPLE_ADMIN_PING_COMMENT_PAYLOAD = {
    "repository": {"full_name": "test-owner/test-repo"},
    "sender": {"login": "test-actor"},
    "action": "created",
    "comment": {"body": "bot, ping admins"},
}

SAMPLE_BOT_CANCEL_PAYLOAD = {
    "repository": {"full_name": "test-owner/test-repo"},
    "sender": {"login": "test-actor"},
    "action": "created",
    "comment": {"body": "bot, cancel", "user": {"login": "test-actor"}},
    "issue": {
        "number": 42,
        "user": {"login": "pr-author"},
        "body": "",
        "pull_request": {
            "url": "https://api.github.com/repos/test-owner/test-repo/pulls/42"
        },
    },
}

SAMPLE_FLATHUB_MERGE_PAYLOAD = {
    "repository": {"full_name": "flathub/flathub"},
    "sender": {"login": "test-reviewer"},
    "action": "created",
    "comment": {"body": "/merge head=" + ("a" * 40)},
    "issue": {
        "number": 42,
        "pull_request": {
            "url": "https://api.github.com/repos/flathub/flathub/pulls/42"
        },
    },
}


@pytest.fixture
def client():
    """Create a test client."""
    return TestClient(app)


def test_receive_github_webhook_success(client: TestClient, mock_db, deferred):
    """Test successful ingestion of a GitHub webhook."""
    delivery_id = str(uuid.uuid4())
    headers = {
        "X-GitHub-Delivery": delivery_id,
    }

    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.routes.webhooks.settings.github_webhook_secret", ""),
        patch(
            "app.routes.webhooks.is_eol_only_pr",
            AsyncMock(return_value=(False, None)),
        ),
        patch("app.routes.webhooks.create_pipeline", return_value=None),
    ):
        response = client.post(
            "/api/webhooks/github",
            json=SAMPLE_GITHUB_PAYLOAD,
            headers={**headers, "X-GitHub-Event": "pull_request"},
        )

        assert response.status_code == 202
        assert response.json() == {
            "message": "Webhook received",
            "event_id": delivery_id,
        }
        deferred.assert_awaited_once()
        assert deferred.await_args.args[1] == GITHUB_WEBHOOK_TASK
        assert deferred.await_args.kwargs == {
            "lock": f"github-webhook:{delivery_id}",
            "delivery_id": delivery_id,
            "event_name": "pull_request",
            "payload": SAMPLE_GITHUB_PAYLOAD,
        }


@pytest.mark.asyncio
async def test_receive_github_webhook_redelivery_is_idempotent(db_session_maker):
    delivery_id = str(uuid.uuid4())
    params = {
        "repo": "test-owner/test-repo",
        "ref": SAMPLE_PUSH_PAYLOAD["ref"],
        "sha": SAMPLE_PUSH_PAYLOAD["after"],
    }
    async with db_session_maker() as db:
        db.add(Pipeline(app_id="test-repo", params=params))
        await db.commit()

    @asynccontextmanager
    async def get_db(*, use_replica: bool = False):
        async with db_session_maker() as db:
            yield db

    create_pipeline = AsyncMock(return_value=None)
    with (
        patch("app.routes.webhooks.get_db", get_db),
        patch("app.routes.webhooks.create_pipeline", create_pipeline),
    ):
        response = await process_github_webhook(
            uuid.UUID(delivery_id), None, SAMPLE_PUSH_PAYLOAD
        )

    assert response == {
        "message": "Webhook already received",
        "event_id": delivery_id,
    }
    create_pipeline.assert_not_awaited()


@pytest.mark.asyncio
async def test_receive_github_webhook_rebuilds_when_ref_moves_back(db_session_maker):
    delivery_id = str(uuid.uuid4())
    params = {
        "repo": "test-owner/test-repo",
        "ref": SAMPLE_PUSH_PAYLOAD["ref"],
        "sha": SAMPLE_PUSH_PAYLOAD["after"],
    }
    now = datetime.now(UTC)
    async with db_session_maker() as db:
        db.add(
            Pipeline(
                app_id="test-repo",
                params=params,
                created_at=now - timedelta(seconds=1),
            )
        )
        db.add(
            Pipeline(
                app_id="test-repo",
                params={**params, "sha": "d" * 40},
                created_at=now,
            )
        )
        await db.commit()

    @asynccontextmanager
    async def get_db(*, use_replica: bool = False):
        async with db_session_maker() as db:
            yield db

    create_pipeline = AsyncMock(return_value=None)
    with (
        patch("app.routes.webhooks.get_db", get_db),
        patch("app.routes.webhooks.create_pipeline", create_pipeline),
    ):
        response = await process_github_webhook(
            uuid.UUID(delivery_id), None, SAMPLE_PUSH_PAYLOAD
        )

    assert response == {
        "message": "Webhook received",
        "event_id": delivery_id,
    }
    create_pipeline.assert_awaited_once()


@pytest.mark.asyncio
async def test_push_processing_failure_is_retried(mock_db):
    mock_db.scalar.side_effect = OperationalError("SELECT", {}, Exception("down"))
    create_pipeline = AsyncMock()

    with (
        patch("app.routes.webhooks.get_db", create_mock_get_db(mock_db)),
        patch("app.routes.webhooks.create_pipeline", create_pipeline),
        pytest.raises(PushProcessingFailed) as failure,
    ):
        await process_github_webhook(uuid.uuid4(), None, SAMPLE_PUSH_PAYLOAD)

    create_pipeline.assert_not_awaited()
    job = Job(
        id=1,
        queue="webhooks",
        lock=None,
        queueing_lock=None,
        task_name=GITHUB_WEBHOOK_TASK,
        task_kwargs={},
        attempts=1,
    )
    strategy = tasks.process_github_webhook.retry_strategy
    assert strategy is not None
    assert strategy.get_retry_decision(exception=failure.value, job=job) is not None
    cause = failure.value.__cause__
    assert isinstance(cause, OperationalError)
    assert strategy.get_retry_decision(exception=cause, job=job) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_name", "payload", "attempts", "head", "processed"),
    [
        (None, SAMPLE_FLATHUB_MERGE_PAYLOAD, 0, None, True),
        (None, SAMPLE_FLATHUB_MERGE_PAYLOAD, 1, None, False),
        ("workflow_run", SAMPLE_FLATHUB_MERGE_PAYLOAD, 1, None, True),
        (None, SAMPLE_PUSH_PAYLOAD, 0, SAMPLE_PUSH_PAYLOAD["after"], True),
        (None, SAMPLE_PUSH_PAYLOAD, 0, "d" * 40, False),
        (None, SAMPLE_PUSH_PAYLOAD, 1, SAMPLE_PUSH_PAYLOAD["after"], True),
        (None, SAMPLE_PUSH_PAYLOAD, 1, "d" * 40, False),
        (None, SAMPLE_PUSH_PAYLOAD, 1, None, False),
    ],
    ids=[
        "first-run",
        "replayed-command",
        "replayed-workflow-run",
        "redelivered-current-push",
        "redelivered-superseded-push",
        "replayed-current-push",
        "replayed-superseded-push",
        "replayed-deleted-ref",
    ],
)
async def test_replayed_webhook_job_runs_only_current_work(
    event_name, payload, attempts, head, processed
):
    context = Mock(job=Mock(attempts=attempts))
    with (
        patch("app.routes.webhooks.get_ref_sha", AsyncMock(return_value=head)),
        patch("app.routes.webhooks.process_github_webhook", AsyncMock()) as process,
    ):
        await tasks.process_github_webhook.func(
            context, str(uuid.uuid4()), event_name, payload
        )

    assert process.await_count == int(processed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attempts", "alerted"),
    [
        (tasks.WEBHOOK_PUSH_MAX_ATTEMPTS - 1, False),
        (tasks.WEBHOOK_PUSH_MAX_ATTEMPTS, True),
    ],
)
async def test_exhausted_push_retries_alert(attempts, alerted):
    context = Mock(job=Mock(attempts=attempts))
    failure = AsyncMock(side_effect=PushProcessingFailed())
    with (
        patch(
            "app.routes.webhooks.get_ref_sha",
            AsyncMock(return_value=SAMPLE_PUSH_PAYLOAD["after"]),
        ),
        patch("app.routes.webhooks.process_github_webhook", failure),
        patch("app.tasks.sentry_sdk") as sentry,
        pytest.raises(PushProcessingFailed),
    ):
        await tasks.process_github_webhook.func(
            context, str(uuid.uuid4()), None, SAMPLE_PUSH_PAYLOAD
        )

    assert sentry.capture_message.called is alerted


@pytest.mark.asyncio
async def test_receive_github_webhook_reacts_to_bot_command(mock_db):
    """A bot command webhook triggers a 👍 reaction on the comment."""
    delivery_id = str(uuid.uuid4())

    payload = {
        "repository": {"full_name": "flathub/test-app"},
        "sender": {"login": "test-user"},
        "action": "created",
        "comment": {
            "id": 123456789,
            "body": "bot, build",
            "user": {"login": "test-user"},
        },
        "issue": {
            "number": 42,
            "user": {"login": "pr-author"},
            "body": "",
            "pull_request": {
                "url": "https://api.github.com/repos/flathub/test-app/pulls/42"
            },
        },
    }

    mock_get_db = create_mock_get_db(mock_db)
    mock_reaction = AsyncMock(return_value=True)

    with (
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch(
            "app.routes.webhooks.is_eol_only_pr",
            AsyncMock(return_value=(False, None)),
        ),
        patch("app.routes.webhooks.create_pipeline", AsyncMock(return_value=None)),
        patch("app.routes.webhooks.defer", mock_reaction),
    ):
        await process_github_webhook(uuid.UUID(delivery_id), None, payload)

    mock_reaction.assert_awaited_once()
    args, kwargs = mock_reaction.call_args
    assert args[1] == "app.tasks.add_comment_reaction"
    assert kwargs["git_repo"] == "flathub/test-app"
    assert kwargs["comment_id"] == 123456789


def test_receive_github_webhook_missing_header(client: TestClient):
    """Test handling of missing GitHub delivery header."""
    response = client.post("/api/webhooks/github", json=SAMPLE_GITHUB_PAYLOAD)

    assert response.status_code == 400
    assert "Missing X-GitHub-Delivery header" in response.json()["detail"]


def test_receive_github_webhook_invalid_header(client: TestClient):
    """Test handling of invalid GitHub delivery header."""
    headers = {"X-GitHub-Delivery": "not-a-uuid"}

    response = client.post(
        "/api/webhooks/github", json=SAMPLE_GITHUB_PAYLOAD, headers=headers
    )

    assert response.status_code == 400
    assert "Invalid X-GitHub-Delivery header format" in response.json()["detail"]


def test_receive_github_webhook_invalid_json(client: TestClient):
    """Test handling of invalid JSON."""
    delivery_id = str(uuid.uuid4())
    headers = {
        "X-GitHub-Delivery": delivery_id,
    }

    with patch("app.routes.webhooks.settings.github_webhook_secret", ""):
        response = client.post(
            "/api/webhooks/github", content="not-json", headers=headers
        )

        assert response.status_code == 400
        assert "Invalid JSON payload" in response.json()["detail"]


def test_receive_github_webhook_missing_keys(client: TestClient):
    """Test handling of missing keys in the payload."""
    delivery_id = str(uuid.uuid4())
    payload: dict[str, object] = {"sender": {"login": "user"}}
    headers = {
        "X-GitHub-Delivery": delivery_id,
    }

    with patch("app.routes.webhooks.settings.github_webhook_secret", ""):
        response = client.post("/api/webhooks/github", json=payload, headers=headers)

        assert response.status_code == 422
        assert "Missing expected key in GitHub payload" in response.json()["detail"]


def test_receive_github_webhook_nested_key_error(client: TestClient):
    """Test handling of nested key error."""
    delivery_id = str(uuid.uuid4())
    payload: dict[str, dict[str, object]] = {"repository": {}, "sender": {}}
    headers = {
        "X-GitHub-Delivery": delivery_id,
    }

    with patch("app.routes.webhooks.settings.github_webhook_secret", ""):
        response = client.post(
            "/api/webhooks/github",
            json=payload,
            headers=headers,
        )

        assert response.status_code == 422
        assert "Missing expected key in GitHub payload" in response.json()["detail"]


def test_webhook_with_signature_verification_success(client: TestClient, mock_db):
    """Test webhook signature verification."""
    # Save the original setting
    original_secret = settings.github_webhook_secret
    settings.github_webhook_secret = "test-secret"

    try:
        delivery_id = str(uuid.uuid4())
        payload = json.dumps(SAMPLE_GITHUB_PAYLOAD).encode()
        secret = settings.github_webhook_secret.encode()
        signature = hmac.new(secret, payload, hashlib.sha256).hexdigest()

        headers = {
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": f"sha256={signature}",
            "Content-Type": "application/json",
        }

        mock_db_context = AsyncMock()
        mock_db_context.__aenter__.return_value = mock_db
        with (
            patch("app.routes.webhooks.get_db", return_value=mock_db_context),
            patch("app.routes.webhooks.create_pipeline", return_value=None),
            patch(
                "app.routes.webhooks.is_eol_only_pr",
                AsyncMock(return_value=(False, None)),
            ),
        ):
            response = client.post(
                "/api/webhooks/github", content=payload, headers=headers
            )

            assert response.status_code == 202
            assert "Webhook received" in response.json()["message"]
    finally:
        # Restore the original setting
        settings.github_webhook_secret = original_secret


def test_webhook_with_missing_signature(client: TestClient):
    """Test webhook with missing signature when secret is configured."""
    # Save the original setting
    original_secret = settings.github_webhook_secret
    settings.github_webhook_secret = "test-secret"

    try:
        delivery_id = str(uuid.uuid4())
        headers = {"X-GitHub-Delivery": delivery_id}

        response = client.post(
            "/api/webhooks/github", json=SAMPLE_GITHUB_PAYLOAD, headers=headers
        )

        assert response.status_code == 401
        assert "Missing X-Hub-Signature-256 header" in response.json()["detail"]
    finally:
        # Restore the original setting
        settings.github_webhook_secret = original_secret


def test_webhook_with_invalid_signature(client: TestClient):
    """Test webhook with invalid signature."""
    # Save the original setting
    original_secret = settings.github_webhook_secret
    settings.github_webhook_secret = "test-secret"

    try:
        delivery_id = str(uuid.uuid4())
        headers = {
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": "sha256=invalid-signature",
        }

        response = client.post(
            "/api/webhooks/github", json=SAMPLE_GITHUB_PAYLOAD, headers=headers
        )

        assert response.status_code == 401
        assert "Invalid signature" in response.json()["detail"]
    finally:
        # Restore the original setting
        settings.github_webhook_secret = original_secret


@pytest.mark.asyncio
async def test_receive_github_webhook_dispatches_submission_checker_for_new_pr():
    delivery_id = str(uuid.uuid4())
    payload = {
        "repository": {"full_name": "flathub/flathub"},
        "sender": {"login": "test-submitter"},
        "action": "opened",
        "pull_request": {
            "number": 42,
            "base": {"ref": "new-pr"},
        },
    }
    mock_client = MagicMock()
    mock_client.request = AsyncMock(return_value=MagicMock())

    with (
        patch(
            "app.routes.webhooks.get_github_client",
            return_value=mock_client,
        ),
    ):
        response = await process_github_webhook(uuid.UUID(delivery_id), None, payload)

    assert response["message"] == "Triggered submission checker on new submission open."
    mock_client.request.assert_awaited_once_with(
        "post",
        "https://api.github.com/repos/flathub/flathub/actions/workflows/pr-check.yml/dispatches",
        content=json.dumps({"ref": "master", "inputs": {"pr_number": "42"}}),
        context={"git_repo": "flathub/flathub", "pr_number": 42},
    )


@pytest.mark.asyncio
async def test_receive_github_webhook_dispatches_merge_for_created_pr_comment():
    with patch(
        "app.services.merge_service.handle_merge_command",
        new_callable=AsyncMock,
    ) as mock_handle_merge:
        response = await process_github_webhook(
            uuid.uuid4(), None, SAMPLE_FLATHUB_MERGE_PAYLOAD
        )

    assert response["message"] == "Merge command received and processing."
    mock_handle_merge.assert_awaited_once_with(SAMPLE_FLATHUB_MERGE_PAYLOAD)


@pytest.mark.asyncio
async def test_receive_github_webhook_ignores_edited_merge_comment():
    payload = dict(SAMPLE_FLATHUB_MERGE_PAYLOAD)
    payload["action"] = "edited"

    with (
        patch(
            "app.services.merge_service.handle_merge_command",
            new_callable=AsyncMock,
        ) as mock_handle_merge,
        patch(
            "app.routes.webhooks.get_db",
            create_mock_get_db(AsyncMock(spec=AsyncSession)),
        ),
    ):
        response = await process_github_webhook(uuid.uuid4(), None, payload)

    assert response["message"] == "Webhook received"
    mock_handle_merge.assert_not_awaited()


@pytest.mark.asyncio
async def test_receive_github_webhook_ignores_merge_comment_on_issue():
    payload = dict(SAMPLE_FLATHUB_MERGE_PAYLOAD)
    payload["issue"] = {"number": 42}

    with (
        patch(
            "app.services.merge_service.handle_merge_command",
            new_callable=AsyncMock,
        ) as mock_handle_merge,
        patch(
            "app.routes.webhooks.get_db",
            create_mock_get_db(AsyncMock(spec=AsyncSession)),
        ),
    ):
        response = await process_github_webhook(uuid.uuid4(), None, payload)

    assert response["message"] == "Webhook received"
    mock_handle_merge.assert_not_awaited()


@pytest.mark.parametrize(
    ("repo", "routed"),
    [
        ("flathub/org.example.App", True),
        ("flathub/shared-modules", True),
        ("flathub/org.freedesktop.Platform.GL.nvidia", False),
    ],
)
@pytest.mark.asyncio
async def test_receive_github_webhook_routes_app_repo_merge_comment(
    repo: str, routed: bool
):
    payload = {**SAMPLE_FLATHUB_MERGE_PAYLOAD, "repository": {"full_name": repo}}

    with (
        patch(
            "app.services.merge_service.handle_app_merge_command",
            new_callable=AsyncMock,
        ) as mock_handle_merge,
        patch(
            "app.services.merge_service.handle_merge_command",
            new_callable=AsyncMock,
        ) as mock_handle_submission_merge,
        patch(
            "app.routes.webhooks.get_db",
            create_mock_get_db(AsyncMock(spec=AsyncSession)),
        ),
    ):
        await process_github_webhook(uuid.uuid4(), None, payload)

    mock_handle_submission_merge.assert_not_awaited()
    if routed:
        mock_handle_merge.assert_awaited_once_with(payload)
    else:
        mock_handle_merge.assert_not_awaited()


@pytest.mark.parametrize(
    ("repo", "routed"),
    [("flathub/org.example.App", True), ("flathub/flathub", False)],
)
@pytest.mark.asyncio
async def test_receive_github_webhook_routes_app_repo_close_comment_on_issue(
    repo: str, routed: bool
):
    payload = {
        **SAMPLE_FLATHUB_MERGE_PAYLOAD,
        "repository": {"full_name": repo},
        "comment": {"body": "/close\n"},
        "issue": {"number": 42},
    }

    with (
        patch(
            "app.services.merge_service.handle_close_command",
            new_callable=AsyncMock,
        ) as mock_handle_close,
        patch(
            "app.routes.webhooks.get_db",
            create_mock_get_db(AsyncMock(spec=AsyncSession)),
        ),
    ):
        await process_github_webhook(uuid.uuid4(), None, payload)

    if routed:
        mock_handle_close.assert_awaited_once_with(payload)
    else:
        mock_handle_close.assert_not_awaited()


@pytest.mark.parametrize("is_pr", [False, True])
@pytest.mark.asyncio
async def test_receive_github_webhook_dispatches_invite_comment(is_pr: bool):
    payload = dict(SAMPLE_FLATHUB_MERGE_PAYLOAD)
    payload["comment"] = {"body": "/invite repo=org.example.App @someone"}
    if not is_pr:
        payload["issue"] = {"number": 42}

    with patch(
        "app.services.invite_service.handle_invite_command",
        new_callable=AsyncMock,
    ) as mock_handle_invite:
        response = await process_github_webhook(uuid.uuid4(), None, payload)

    assert response["message"] == "Invite command received and processing."
    mock_handle_invite.assert_awaited_once_with(payload)


@pytest.mark.parametrize("is_pr", [False, True])
@pytest.mark.asyncio
async def test_receive_github_webhook_dispatches_unarchive_comment(is_pr: bool):
    payload = dict(SAMPLE_FLATHUB_MERGE_PAYLOAD)
    payload["comment"] = {"body": "/unarchive repo=org.example.App"}
    if not is_pr:
        payload["issue"] = {"number": 42}

    with patch(
        "app.services.unarchive_service.handle_unarchive_command",
        new_callable=AsyncMock,
    ) as mock_handle_unarchive:
        response = await process_github_webhook(uuid.uuid4(), None, payload)

    assert response["message"] == "Unarchive command received and processing."
    mock_handle_unarchive.assert_awaited_once_with(payload)


@pytest.mark.parametrize("is_pr", [False, True])
@pytest.mark.asyncio
async def test_receive_github_webhook_dispatches_set_default_branch_comment(
    is_pr: bool,
):
    payload = dict(SAMPLE_FLATHUB_MERGE_PAYLOAD)
    payload["comment"] = {
        "body": "/set-default-branch repo=org.example.App branch=beta"
    }
    if not is_pr:
        payload["issue"] = {"number": 42}

    with patch(
        "app.services.default_branch_service.handle_set_default_branch_command",
        new_callable=AsyncMock,
    ) as mock_handle:
        response = await process_github_webhook(uuid.uuid4(), None, payload)

    assert response["message"] == "Set default branch command received and processing."
    mock_handle.assert_awaited_once_with(payload)


@pytest.mark.parametrize(
    ("repo", "body", "is_pr", "posted"),
    [
        ("flathub/flathub", "/review\n", True, True),
        ("flathub/org.example.App", "/review", True, True),
        ("other/org.example.App", "/review", True, False),
        ("flathub/flathub", "/review", False, False),
        ("flathub/flathub", "/reviewed", True, False),
    ],
)
@pytest.mark.asyncio
async def test_receive_github_webhook_replies_to_review_comment(
    repo: str, body: str, is_pr: bool, posted: bool
):
    issue = {"number": 42, **({"pull_request": {"url": "u"}} if is_pr else {})}
    payload = {
        **SAMPLE_FLATHUB_MERGE_PAYLOAD,
        "repository": {"full_name": repo},
        "comment": {"body": body},
        "issue": issue,
    }
    with (
        patch(
            "app.routes.webhooks.add_issue_comment", new_callable=AsyncMock
        ) as mock_add_comment,
        patch(
            "app.routes.webhooks.get_db",
            create_mock_get_db(AsyncMock(spec=AsyncSession)),
        ),
    ):
        await process_github_webhook(uuid.uuid4(), None, payload)

    if posted:
        mock_add_comment.assert_awaited_once()
        assert mock_add_comment.call_args_list[0].args[:2] == (repo, 42)
    else:
        mock_add_comment.assert_not_awaited()


def test_should_store_event_admin_ping():
    from app.routes.webhooks import should_store_event

    assert should_store_event(SAMPLE_ADMIN_PING_COMMENT_PAYLOAD) is True


def test_should_store_event_pr_opened():
    """Test should_store_event returns True for PR opened."""
    from app.routes.webhooks import should_store_event

    payload = {
        "action": "opened",
        "pull_request": {"number": 123},
    }

    assert should_store_event(payload) is True


def test_should_store_event_pr_synchronize():
    """Test should_store_event returns True for PR synchronize."""
    from app.routes.webhooks import should_store_event

    payload = {
        "action": "synchronize",
        "pull_request": {"number": 123},
    }

    assert should_store_event(payload) is True


def test_should_store_event_push_to_master():
    """Test should_store_event returns True for push to master."""
    from app.routes.webhooks import should_store_event

    assert should_store_event(SAMPLE_PUSH_PAYLOAD) is True


@pytest.mark.parametrize(
    "ref",
    [
        "refs/heads/master",
        "refs/heads/beta",
        "refs/heads/branch/feature-x",
    ],
)
def test_should_store_event_initial_push(ref):
    from app.routes.webhooks import should_store_event

    payload = {
        "ref": ref,
        "before": "0" * 40,
        "after": "1" * 40,
        "commits": [{"id": "1" * 40}],
    }

    assert should_store_event(payload) is True


@pytest.mark.parametrize(
    ("ref", "after"),
    [
        ("refs/heads/master", "0" * 40),
        ("refs/heads/beta", "0" * 40),
        ("refs/heads/branch/feature-x", "0" * 40),
        ("refs/heads/feature-x", "1" * 40),
    ],
)
def test_should_not_store_event_invalid_initial_push(ref, after):
    from app.routes.webhooks import should_store_event

    payload = {
        "ref": ref,
        "before": "0" * 40,
        "after": after,
        "commits": [{"id": after}],
    }

    assert should_store_event(payload) is False


def test_should_store_event_push_to_beta():
    """Test should_store_event returns True for push to beta."""
    from app.routes.webhooks import should_store_event

    payload = dict(SAMPLE_PUSH_PAYLOAD)
    payload["ref"] = "refs/heads/beta"

    assert should_store_event(payload) is True


def test_should_store_event_push_to_branch():
    """Test should_store_event returns True for push to branch/*."""
    from app.routes.webhooks import should_store_event

    payload = dict(SAMPLE_PUSH_PAYLOAD)
    payload["ref"] = "refs/heads/branch/feature-x"

    assert should_store_event(payload) is True


def test_should_store_event_comment_with_bot_build():
    """Test should_store_event returns True for comment with 'bot, build'."""
    from app.routes.webhooks import should_store_event

    assert should_store_event(SAMPLE_COMMENT_PAYLOAD) is True


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("bot, build", True),
        ("  bot, build  ", True),
        ("Thanks for the review!\r\nbot, build", True),
        ("please bot, build this", False),
        ("bot, build please", False),
        ("`bot, build`", False),
        ("> bot, build", False),
        ("Bot, build", True),
        ("bot,build", False),
        ("bot, retry", True),
        ("Bot, Retry", True),
        ("please bot, retry this", False),
        ("`bot, retry`", False),
        ("> bot, retry", False),
    ],
)
def test_is_build_command(body, expected):
    from app.routes.webhooks import is_build_command

    assert is_build_command(body) is expected


def test_should_store_event_github_bot_flathub_repo():
    from app.routes.webhooks import should_store_event

    assert should_store_event(SAMPLE_GITHUB_ACTIONS_BOT_FLATHUB_PAYLOAD) is True


@pytest.mark.parametrize("repo", ["test-owner/test-repo", "flathub/flathub"])
def test_should_not_store_flathubbot_comment(repo):
    from app.routes.webhooks import should_store_event

    payload = {
        "repository": {"full_name": repo},
        "sender": {"login": "flathubbot"},
        "action": "created",
        "comment": {"body": "bot, build", "user": {"login": "flathubbot"}},
    }

    assert should_store_event(payload) is False


@pytest.mark.parametrize(
    "message",
    [
        "TEST_BUILD_ENQUEUED_MSG",
        "DISABLED_TEST_BUILDS_MSG",
        "DRAFT_PR_TEST_BUILD_MSG",
        "INACTIVE_REPO_TEST_BUILD_MSG",
        "LARGE_APP_TEST_BUILD_MSG",
    ],
)
def test_bot_messages_are_not_commands(message):
    from app.routes import webhooks

    payload = {
        "repository": {"full_name": "test-owner/test-repo"},
        "sender": {"login": "test-actor"},
        "action": "created",
        "comment": {
            "body": getattr(webhooks, message),
            "user": {"login": "test-actor"},
        },
    }

    assert webhooks.should_store_event(payload) is False


def test_should_not_store_event():
    """Test should_store_event returns False for other events."""
    from app.routes.webhooks import should_store_event

    payloads = [
        SAMPLE_IGNORED_PAYLOAD_1,
        SAMPLE_IGNORED_PAYLOAD_2,
        SAMPLE_IGNORED_PAYLOAD_3,
        SAMPLE_IGNORED_PAYLOAD_4,
        SAMPLE_IGNORED_PAYLOAD_5,
        SAMPLE_GITHUB_ACTIONS_BOT_PAYLOAD,
    ]

    for payload in payloads:
        assert should_store_event(payload) is False


def test_receive_github_webhook_ignore_event(client: TestClient, mock_db):
    """Test that events not matching criteria are received but not stored."""
    delivery_id = str(uuid.uuid4())
    headers = {
        "X-GitHub-Delivery": delivery_id,
    }

    with patch("app.routes.webhooks.settings.github_webhook_secret", ""):
        response = client.post(
            "/api/webhooks/github", json=SAMPLE_IGNORED_PAYLOAD_1, headers=headers
        )

        assert response.status_code == 202
        response_data = response.json()
        assert response_data["message"] == "Webhook received"
        assert response_data["event_id"] == delivery_id

        mock_db.add.assert_not_called()


@pytest.mark.asyncio
async def test_receive_github_webhook_ignores_bot_pr(mock_db):
    with patch("app.routes.webhooks.get_db", return_value=AsyncMock()):
        response = await process_github_webhook(
            uuid.uuid4(), None, SAMPLE_IGNORED_BOT_PR_PAYLOAD
        )

        assert "ignored due to actor filter" in response["message"]


@pytest.mark.asyncio
async def test_receive_github_webhook_comments_for_large_app_pr():
    payload = {
        **SAMPLE_GITHUB_PAYLOAD,
        "repository": {"full_name": "flathub/org.chromium.Chromium"},
    }

    with patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as mock_comment:
        response = await process_github_webhook(uuid.uuid4(), None, payload)

    assert "ignored due to large app" in response["message"]
    mock_comment.assert_awaited_once_with(
        git_repo="flathub/org.chromium.Chromium",
        pr_number=123,
        comment=(
            "🚧 Test builds for large applications are not started automatically. "
            "To request a test build, comment `bot, build` on this PR."
        ),
    )


@pytest.mark.asyncio
async def test_receive_github_webhook_comments_for_inactive_repo_pr(mock_db):
    timestamp = datetime(2026, 9, 15, tzinfo=UTC)
    mock_db.get = AsyncMock(
        return_value=InactiveRepoSnapshot(
            organization="flathub",
            scan_started_at=timestamp,
            scan_completed_at=timestamp,
            automatic_candidates=["org.test.App"],
        )
    )
    payload = {
        **SAMPLE_GITHUB_PAYLOAD,
        "repository": {"full_name": "flathub/org.test.App"},
    }

    with (
        patch(
            "app.routes.webhooks.get_db",
            create_mock_get_db(mock_db),
        ),
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as mock_comment,
    ):
        response = await process_github_webhook(uuid.uuid4(), None, payload)

    assert "ignored due to inactivity" in response["message"]
    mock_comment.assert_awaited_once_with(
        git_repo="flathub/org.test.App",
        pr_number=123,
        comment=(
            "🚧 Pull requests in this repository are no longer built automatically "
            "due to inactivity. To request a test build, comment `bot, build` on "
            "this PR."
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mock_files_response,expected",
    [
        (  # Submodule-only PR
            [
                {
                    "filename": "submodule-dir",
                    "patch": "@@ -1 +1 @@\n-Subproject commit f21291a3b3440182699ef5ef5d228046f08dd66c\n+Subproject commit 65374641cdedb0664879196b62127f76a106185a",
                },
            ],
            True,
        ),
        (  # Normal PR
            [
                {"filename": "file1.txt", "patch": "Some content"},
                {"filename": "file2.txt", "patch": "Other content"},
            ],
            False,
        ),
        (  # Empty files list
            [],
            False,
        ),
        (  # Submodule and normal file
            [
                {
                    "filename": "submodule-dir",
                    "patch": "@@ -1 +1 @@\n-Subproject commit abc\n+Subproject commit def",
                },
                {"filename": "file.txt", "patch": "Some content"},
            ],
            False,
        ),
    ],
)
async def test_is_submodule_only_pr(mock_files_response, expected):
    payload = {
        "repository": {"full_name": "test-owner/test-repo"},
        "pull_request": {"number": 123},
    }

    mock_response = AsyncMock()
    mock_response.status_code = 200
    mock_response.json = Mock(return_value=mock_files_response)
    mock_response.raise_for_status = Mock()

    mock_client_instance = AsyncMock()
    mock_client_instance.get = AsyncMock(return_value=mock_response)
    mock_client_instance.__aenter__ = AsyncMock(return_value=mock_client_instance)
    mock_client_instance.__aexit__ = AsyncMock(return_value=None)

    with patch("httpx2.AsyncClient", return_value=mock_client_instance):
        result = await is_submodule_only_pr(payload)
        assert result == expected


@pytest.mark.asyncio
async def test_receive_github_webhook_ignores_submodule_only_pr(mock_db):
    sample_payload = {
        "repository": {"full_name": "test-owner/test-repo"},
        "sender": {"login": "github-actions[bot]"},
        "action": "synchronize",
        "pull_request": {"number": 123},
    }
    mock_db.execute.return_value = MagicMock()
    mock_db.execute.return_value.scalars.return_value = []

    with (
        patch("app.routes.webhooks.get_db", create_mock_get_db(mock_db)),
        patch("app.pipelines.build.get_db", create_mock_get_db(mock_db)),
        patch("app.routes.webhooks.is_submodule_only_pr", AsyncMock(return_value=True)),
    ):
        data = await process_github_webhook(uuid.uuid4(), None, sample_payload)

        assert "ignored due to PR changes filter" in data["message"]


@pytest.mark.asyncio
async def test_fetch_flathub_json_success(mock_httpx):
    from app.utils.github import fetch_flathub_json

    mock_response = mock_httpx.set_response(
        "request",
        json_data={"end-of-life": "This application is no longer maintained."},
    )
    mock_response.status_code = 200

    with (
        mock_httpx.patch(),
        patch("app.utils.github.settings.flathubbot_token", "test-token"),
    ):
        result = await fetch_flathub_json("test-owner/test-repo", "abc123")

    assert result == {"end-of-life": "This application is no longer maintained."}
    mock_httpx.request.assert_awaited_once_with(
        "GET",
        "https://api.github.com/repos/test-owner/test-repo/contents/flathub.json?ref=abc123",
        headers={
            "Accept": "application/vnd.github.raw+json",
            "Authorization": "token test-token",
        },
        timeout=10.0,
    )


@pytest.mark.asyncio
async def test_fetch_flathub_json_missing_file(mock_httpx):
    from app.utils.github import fetch_flathub_json

    mock_response = mock_httpx.set_response("request", status_code=404)

    with mock_httpx.patch():
        result = await fetch_flathub_json("test-owner/test-repo", "abc123")

    assert result == {}
    mock_response.raise_for_status.assert_not_called()


@pytest.mark.parametrize(
    "base_json,head_json,expected_data",
    [
        (
            {
                "end-of-life": "This application has been replaced by org.old.App.",
                "end-of-life-rebase": "org.old.App",
            },
            {
                "end-of-life": "This application has been replaced by org.new.App.",
                "end-of-life-rebase": "org.new.App",
            },
            {
                "end_of_life": "This application has been replaced by org.new.App.",
                "end_of_life_rebase": "org.new.App",
            },
        ),
        (
            {"end-of-life": "This application is no longer maintained."},
            {"end-of-life": ""},
            {"end_of_life": ""},
        ),
        (
            {"name": "Old", "end-of-life": "This application is no longer maintained."},
            {"name": "New", "end-of-life": "This application is no longer maintained."},
            None,
        ),
        (
            {"end-of-life-rebase": "org.old.App"},
            {},
            {"end_of_life_rebase": ""},
        ),
        (
            {
                "name": "Same",
                "end-of-life": "This application is no longer maintained.",
            },
            {
                "name": "Same",
                "end-of-life": "This application is no longer maintained.",
            },
            None,
        ),
    ],
)
def test_get_eol_only_changes(base_json, head_json, expected_data):
    from app.routes.webhooks import get_eol_only_changes

    result = get_eol_only_changes(base_json, head_json)

    assert result == expected_data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mock_files_response,base_json,head_json,expected_result,expected_data",
    [
        (
            [
                {
                    "filename": "flathub.json",
                }
            ],
            {
                "end-of-life": "This application has been replaced by org.old.App.",
                "end-of-life-rebase": "org.old.App",
            },
            {
                "end-of-life": "This application has been replaced by org.new.App.",
                "end-of-life-rebase": "org.new.App",
            },
            True,
            {
                "end_of_life": "This application has been replaced by org.new.App.",
                "end_of_life_rebase": "org.new.App",
            },
        ),
        (
            [
                {
                    "filename": "flathub.json",
                }
            ],
            {"name": "Old", "end-of-life": "This application is no longer maintained."},
            {"name": "New", "end-of-life": "This application is no longer maintained."},
            False,
            None,
        ),
        (
            [
                {"filename": "flathub.json", "patch": "foo"},
                {"filename": "other.json", "patch": "bar"},
            ],
            {},
            {},
            False,
            None,
        ),
    ],
)
async def test_is_eol_only_pr(
    mock_files_response,
    base_json,
    head_json,
    expected_result,
    expected_data,
    mock_httpx,
):
    from app.routes.webhooks import is_eol_only_pr

    payload = {
        "repository": {"full_name": "test-owner/test-repo"},
        "pull_request": {
            "number": 123,
            "base": {"sha": "base-sha"},
            "head": {"sha": "head-sha"},
        },
    }

    mock_httpx.set_response("request", json_data=mock_files_response)

    with (
        mock_httpx.patch(),
        patch(
            "app.routes.webhooks.fetch_flathub_json",
            AsyncMock(side_effect=[base_json, head_json]),
        ) as mock_fetch,
    ):
        result, data = await is_eol_only_pr(payload)
        assert result is expected_result
        assert data == expected_data
        if (
            mock_files_response
            and len(mock_files_response) == 1
            and mock_files_response[0].get("filename") == "flathub.json"
        ):
            assert mock_fetch.await_count == 2
        else:
            assert mock_fetch.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mock_files_response,base_json,head_json,expected_result,expected_data",
    [
        (
            [
                {
                    "filename": "flathub.json",
                }
            ],
            {
                "end-of-life": "This application has been replaced by org.old.App.",
                "end-of-life-rebase": "org.old.App",
            },
            {
                "end-of-life": "This application has been replaced by org.new.App.",
                "end-of-life-rebase": "org.new.App",
            },
            True,
            {
                "end_of_life": "This application has been replaced by org.new.App.",
                "end_of_life_rebase": "org.new.App",
            },
        ),
        (
            [
                {
                    "filename": "flathub.json",
                }
            ],
            {"name": "Old", "end-of-life": "This application is no longer maintained."},
            {"name": "New", "end-of-life": "This application is no longer maintained."},
            False,
            None,
        ),
        (
            [
                {"filename": "flathub.json", "patch": "foo"},
                {"filename": "other.json", "patch": "bar"},
            ],
            {},
            {},
            False,
            None,
        ),
    ],
)
async def test_is_eol_only_push(
    mock_files_response,
    base_json,
    head_json,
    expected_result,
    expected_data,
    mock_httpx,
):
    from app.routes.webhooks import is_eol_only_push

    payload = {
        "repository": {"full_name": "test-owner/test-repo"},
        "before": "abc123",
        "after": "def456",
    }

    mock_httpx.set_response("request", json_data={"files": mock_files_response})

    with (
        mock_httpx.patch(),
        patch(
            "app.routes.webhooks.fetch_flathub_json",
            AsyncMock(side_effect=[base_json, head_json]),
        ) as mock_fetch,
    ):
        result, data = await is_eol_only_push(payload)
        assert result is expected_result
        assert data == expected_data
        if (
            mock_files_response
            and len(mock_files_response) == 1
            and mock_files_response[0].get("filename") == "flathub.json"
        ):
            assert mock_fetch.await_count == 2
        else:
            assert mock_fetch.await_count == 0


@pytest.mark.asyncio
async def test_is_eol_only_push_skips_zero_sha(mock_httpx):
    from app.routes.webhooks import is_eol_only_push

    payload = {
        "repository": {"full_name": "test-owner/test-repo"},
        "before": "0" * 40,
        "after": "def456",
    }

    with mock_httpx.patch():
        result, data = await is_eol_only_push(payload)

    assert result is False
    assert data is None
    mock_httpx.request.assert_not_called()


def github_repo(contents: dict[str, str], tree: list[dict] | None = None, **compare):
    tree = tree or [
        {"path": path, "type": "blob", "mode": "100644"} for path in contents
    ]

    async def request(method, url, **kwargs):
        response = MagicMock()
        if "/compare/" in url:
            response.json.return_value = compare
        elif "/git/trees/" in url:
            response.json.return_value = {"truncated": False, "tree": tree}
        else:
            path = url.split("/contents/", 1)[1].split("?", 1)[0]
            if path not in contents:
                return None
            response.text = contents[path]
        return response

    client = MagicMock()
    client.request = request
    return patch("app.routes.webhooks.get_github_client", return_value=client)


SKIP_CI_MANIFEST = """
id: org.test.App
modules:
  - modules/dep.json
  - name: app
    sources:
      - type: file
        path: org.test.App.metainfo.xml
      - type: patch
        paths: [patches/a.patch]
      - shared-modules/lib/lib.json
"""
SKIP_CI_FILES = {
    "org.test.App.yml": SKIP_CI_MANIFEST,
    "modules/dep.json": '{"name": "dep", "sources": [{"type": "dir", "path": "src"}]}',
    "org.test.App.metainfo.xml": "",
    "patches/a.patch": "",
    "README.md": "",
}
SKIP_CI_TREE = [
    *({"path": path, "type": "blob", "mode": "100644"} for path in SKIP_CI_FILES),
    {"path": "shared-modules", "type": "commit", "mode": "160000"},
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changed", "messages", "status", "expected"),
    [
        ([{"filename": "README.md"}], ["Docs [skip ci]"], "ahead", True),
        ([{"filename": "docs/shot.png"}], ["Docs [skip ci]"], "ahead", True),
        ([{"filename": "README.md"}], ["[skip ci]", "[skip ci]"], "ahead", True),
        ([{"filename": "README.md"}], ["Docs"], "ahead", False),
        ([{"filename": "README.md"}], ["[skip ci]", "Docs"], "ahead", False),
        ([{"filename": "README.md"}], ["Docs [skip ci]"], "diverged", False),
        ([{"filename": "org.test.App.yml"}], ["[skip ci]"], "ahead", False),
        ([{"filename": "modules/dep.json"}], ["[skip ci]"], "ahead", False),
        ([{"filename": "modules/src/main.c"}], ["[skip ci]"], "ahead", False),
        ([{"filename": "patches/a.patch"}], ["[skip ci]"], "ahead", False),
        ([{"filename": "shared-modules"}], ["[skip ci]"], "ahead", False),
        ([{"filename": "flathub.json"}], ["[skip ci]"], "ahead", False),
        (
            [{"filename": "notes.txt", "previous_filename": "patches/a.patch"}],
            ["[skip ci]"],
            "ahead",
            False,
        ),
    ],
)
async def test_is_skip_ci_change(changed, messages, status, expected):
    from app.routes.webhooks import is_skip_ci_change

    with github_repo(
        SKIP_CI_FILES,
        SKIP_CI_TREE,
        status=status,
        commits=[{"commit": {"message": message}} for message in messages],
        total_commits=len(messages),
        files=changed,
    ):
        result = await is_skip_ci_change(
            "flathub/org.test.App", "a" * 40, "b" * 40, require_fast_forward=True
        )

    assert result is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("files", "tree"),
    [
        ({**SKIP_CI_FILES, "modules/dep.json": None}, None),
        ({**SKIP_CI_FILES, "modules/dep.json": "{not json"}, None),
        (
            SKIP_CI_FILES,
            [
                *SKIP_CI_TREE,
                {"path": "patches", "type": "blob", "mode": "120000"},
            ],
        ),
        ({"README.md": ""}, None),
    ],
    ids=["missing-include", "broken-include", "symlinked-path", "no-manifest"],
)
async def test_is_skip_ci_change_builds_when_manifest_unresolvable(files, tree):
    from app.routes.webhooks import is_skip_ci_change

    files = {path: text for path, text in files.items() if text is not None}
    with github_repo(
        files,
        tree
        or [p for p in SKIP_CI_TREE if p["path"] in files or p["type"] == "commit"],
        status="ahead",
        commits=[{"commit": {"message": "[skip ci]"}}],
        total_commits=1,
        files=[{"filename": "README.md"}],
    ):
        result = await is_skip_ci_change(
            "flathub/org.test.App", "a" * 40, "b" * 40, require_fast_forward=True
        )

    assert result is False


@pytest.mark.asyncio
async def test_handle_eol_only_pr_satisfies_required_checks(mock_httpx):
    from app.routes.webhooks import handle_eol_only_pr

    payload = {
        "repository": {"full_name": "test-owner/test-repo"},
        "pull_request": {
            "number": 123,
            "head": {"sha": "abcdef123456"},
        },
    }
    eol_data = {
        "end_of_life": "This application has been replaced by org.new.App.",
        "end_of_life_rebase": "org.new.App",
    }

    mock_httpx.set_response("request", status_code=201)
    with (
        mock_httpx.patch(),
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()),
    ):
        await handle_eol_only_pr(payload, eol_data)

    status_url = (
        "https://api.github.com/repos/test-owner/test-repo/statuses/abcdef123456"
    )
    statuses = {
        request.kwargs["json"]["context"]: request.kwargs["json"]["state"]
        for request in mock_httpx.request.call_args_list
        if request.args[1] == status_url
    }
    assert statuses == {"flathub/build": "success", "flathub/permissions": "success"}


@pytest.mark.asyncio
async def test_handle_eol_only_push_republish():
    from app.routes.webhooks import handle_eol_only_push

    event = WebhookEvent(
        id=uuid.uuid4(),
        payload={},
        repository="test-owner/test-repo",
        actor="test-actor",
    )
    eol_data = {"end_of_life": "This application is no longer maintained."}

    mock_client = AsyncMock()
    mock_client.republish = AsyncMock(return_value={"id": 12345, "status": "ok"})

    with (
        patch(
            "app.routes.webhooks.get_flat_manager_client", return_value=mock_client
        ) as mock_get_flat_manager_client,
        patch("app.routes.webhooks.update_commit_status", AsyncMock()) as mock_status,
    ):
        await handle_eol_only_push(event, "refs/heads/master", "abcdef123456", eol_data)

        mock_get_flat_manager_client.assert_called_once_with()
        mock_client.republish.assert_awaited_once_with(
            repo="stable",
            app_id="test-repo",
            end_of_life="This application is no longer maintained.",
            end_of_life_rebase=None,
        )

        assert mock_status.await_args_list[0].kwargs["state"] == "pending"
        assert mock_status.await_args_list[1].kwargs["state"] == "success"
        assert (
            mock_status.await_args_list[1].kwargs["target_url"]
            == f"{settings.flat_manager_url}/status/12345"
        )


@pytest.mark.asyncio
async def test_create_pipeline_pr(db_session_maker):
    """Test creating a pipeline from a PR webhook event."""
    event_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    webhook_event = WebhookEvent(
        id=event_id,
        payload=SAMPLE_GITHUB_PAYLOAD,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="org.flathub.test-repo",
        params={
            "repo": "test-owner/test-repo",
            "pr_number": "123",
            "sha": "a" * 40,
            "start_after": 1,
        },
        status=PipelineStatus.PENDING,
    )

    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = mock_pipeline
    mock_pipeline_service.prepare_pipeline_for_start.return_value = mock_pipeline
    mock_pipeline_service.supersede_conflicting_test_pipelines.return_value = None
    mock_pipeline_service.should_queue_test_build.return_value = False
    mock_pipeline_service.start_pipeline.return_value = mock_pipeline

    mock_db = AsyncMock(spec=AsyncSession)
    mock_db.get.return_value = mock_pipeline

    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
        patch(
            "app.routes.webhooks.is_runtime_update_pr",
            AsyncMock(return_value=False),
        ),
        patch("app.routes.webhooks.get_penalty_until", AsyncMock(return_value=None)),
        patch("app.routes.webhooks.BuildPipeline", return_value=mock_pipeline_service),
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.pipelines.build.get_db", mock_get_db),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()),
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()),
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

        assert result == pipeline_id

        mock_pipeline_service.start_pipeline.assert_not_called()


@pytest.mark.asyncio
async def test_create_pipeline_push():
    """Test creating a pipeline from a push webhook event."""
    event_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()

    modified_payload = dict(SAMPLE_PUSH_PAYLOAD)
    modified_payload["after"] = "dddddddddddddddddddddddddddddddddddddddd"

    webhook_event = WebhookEvent(
        id=event_id,
        payload=modified_payload,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="org.flathub.test-repo",
        params={},
        status=PipelineStatus.PENDING,
    )

    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = mock_pipeline
    mock_pipeline_service.prepare_pipeline_for_start.return_value = mock_pipeline
    mock_pipeline_service.supersede_conflicting_test_pipelines.return_value = None
    mock_pipeline_service.should_queue_test_build.return_value = False
    mock_pipeline_service.start_pipeline.return_value = mock_pipeline

    mock_db = AsyncMock(spec=AsyncSession)
    mock_db.get.return_value = mock_pipeline

    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.BuildPipeline", return_value=mock_pipeline_service),
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.pipelines.build.get_db", mock_get_db),
        patch(
            "app.routes.webhooks.is_eol_only_push",
            AsyncMock(return_value=(False, None)),
        ),
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

        assert result == pipeline_id

        # Verify the parameters passed to create_pipeline
        _args, kwargs = mock_pipeline_service.create_pipeline.call_args
        assert "params" in kwargs
        assert kwargs["params"].get("ref") == "refs/heads/master"
        assert kwargs["params"].get("push") == "true"

        assert mock_pipeline_service.create_pipeline.called
        assert mock_pipeline_service.start_pipeline.called
        assert isinstance(result, uuid.UUID)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "is_pr", "expected"),
    [
        ("bot, build", True, "pr"),
        ("bot, retry", True, "pr"),
        ("bot, build", False, "issue"),
        ("bot, retry", False, "issue"),
    ],
)
async def test_create_pipeline_command_routing(body, is_pr, expected):
    from app.routes.webhooks import create_pipeline

    pipeline_id = uuid.uuid4()
    issue: dict[str, Any] = {
        "number": 42,
        "body": "Commit SHA: " + "a" * 40,
        "user": {"login": "flathubbot"},
    }
    if is_pr:
        issue["pull_request"] = {"url": "https://example.invalid/pull/42"}
    event = WebhookEvent(
        id=uuid.uuid4(),
        payload={
            "action": "created",
            "issue": issue,
            "comment": {"body": body, "id": 1, "user": {"login": "test-user"}},
        },
        repository="test-owner/test-repo",
        actor="test-user",
    )

    retry = AsyncMock(return_value=pipeline_id)
    comment = AsyncMock()
    with (
        patch("app.routes.webhooks.handle_issue_retry", retry),
        patch("app.routes.webhooks.create_pr_comment", comment),
        patch("app.routes.webhooks.settings.ff_disable_test_builds", True),
    ):
        result = await create_pipeline(event)

    if expected == "issue":
        assert result == pipeline_id
        retry.assert_awaited_once()
        assert retry.await_args is not None
        assert retry.await_args.kwargs["issue_number"] == 42
        comment.assert_not_awaited()
    else:
        assert result is None
        retry.assert_not_awaited()
        comment.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_pipeline_comment(db_session_maker):
    """Test creating a pipeline from a comment webhook event."""
    event_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()

    comment_payload: dict[str, Any] = dict(SAMPLE_COMMENT_PAYLOAD)
    comment_payload["issue"] = {
        "number": 42,
        "pull_request": {
            "url": "https://api.github.com/repos/test-owner/test-repo/pulls/42"
        },
    }
    comment_payload["comment"] = {
        "body": "bot, build",
        "id": 12345,
        "user": {"login": "test-user"},
        "html_url": "https://github.com/test-owner/test-repo/pull/42#comment-12345",
    }
    comment_payload["after"] = "fedcba654321"

    webhook_event = WebhookEvent(
        id=event_id,
        payload=comment_payload,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="org.flathub.test-repo",
        params={},
        status=PipelineStatus.PENDING,
    )

    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = mock_pipeline
    mock_pipeline_service.prepare_pipeline_for_start.return_value = mock_pipeline
    mock_pipeline_service.supersede_conflicting_test_pipelines.return_value = None
    mock_pipeline_service.should_queue_test_build.return_value = False
    mock_pipeline_service.start_pipeline.return_value = mock_pipeline

    mock_db = AsyncMock(spec=AsyncSession)
    mock_db.get.return_value = mock_pipeline

    mock_get_db = create_mock_get_db(mock_db)
    mock_pr_response = MagicMock()
    mock_pr_response.json.return_value = {
        "head": {"sha": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"},
        "base": {
            "sha": "ffffffffffffffffffffffffffffffffffffffff",
            "ref": "master",
        },
        "state": "open",
    }
    mock_github_client = AsyncMock()
    mock_github_client.request.return_value = mock_pr_response

    with (
        patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
        patch("app.routes.webhooks.BuildPipeline", return_value=mock_pipeline_service),
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.pipelines.build.get_db", mock_get_db),
        patch("app.routes.webhooks.get_github_client", return_value=mock_github_client),
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

        assert result == pipeline_id

        _args, kwargs = mock_pipeline_service.create_pipeline.call_args
        assert "params" in kwargs
        assert kwargs["params"].get("pr_number") == "42"
        assert kwargs["params"].get("ref") == "refs/pull/42/head"
        assert kwargs["params"].get("sha") == "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
        assert (
            kwargs["params"].get("base_sha")
            == "ffffffffffffffffffffffffffffffffffffffff"
        )
        assert mock_pipeline_service.create_pipeline.called
        assert mock_pipeline_service.start_pipeline.called
        assert isinstance(result, uuid.UUID)


@pytest.mark.asyncio
@pytest.mark.parametrize("org_member", [True, False])
async def test_create_pipeline_bot_build_debounce_skips_org_members(
    db_session_maker, org_member
):
    event_id = uuid.uuid4()
    comment_payload: dict[str, Any] = dict(SAMPLE_COMMENT_PAYLOAD)
    comment_payload["issue"] = {
        "number": 42,
        "pull_request": {
            "url": "https://api.github.com/repos/test-owner/test-repo/pulls/42"
        },
    }
    comment_payload["comment"] = {
        "body": "bot, build",
        "id": 12345,
        "user": {"login": "test-user"},
    }
    webhook_event = WebhookEvent(
        id=event_id,
        payload=comment_payload,
        repository="test-owner/test-repo",
        actor="test-user",
    )
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="test-repo",
        params={},
        status=PipelineStatus.PENDING,
    )
    service = AsyncMock()
    service.create_pipeline.return_value = pipeline
    service.prepare_pipeline_for_start.return_value = pipeline
    service.should_queue_test_build.return_value = False
    service.start_pipeline.return_value = pipeline
    db = AsyncMock(spec=AsyncSession)
    db.get.return_value = pipeline
    get_db = create_mock_get_db(db)
    pr_response = MagicMock()
    pr_response.json.return_value = {
        "head": {"sha": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"},
        "base": {"ref": "master"},
        "state": "open",
    }
    github_client = AsyncMock()
    github_client.request.return_value = pr_response

    with (
        patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
        patch("app.routes.webhooks.BuildPipeline", return_value=service),
        patch("app.routes.webhooks.get_db", get_db),
        patch("app.pipelines.build.get_db", get_db),
        patch("app.routes.webhooks.get_github_client", return_value=github_client),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()),
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()),
        patch(
            "app.routes.webhooks.is_org_member", AsyncMock(return_value=org_member)
        ) as is_member,
    ):
        from app.routes.webhooks import create_pipeline

        await create_pipeline(webhook_event)

    is_member.assert_awaited_once_with("flathub", "test-user")
    params = service.create_pipeline.call_args.kwargs["params"]
    assert ("start_after" in params) is not org_member
    assert ("explicit_pr_build" in params) is not org_member


@pytest.mark.asyncio
async def test_create_pipeline_debounces_spot_pr_request_before_capacity_check(
    db_session_maker,
):
    event_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    webhook_event = WebhookEvent(
        id=event_id,
        payload=SAMPLE_GITHUB_PAYLOAD,
        repository="test-owner/test-repo",
        actor="test-actor",
    )
    pipeline = Pipeline(
        id=pipeline_id,
        app_id="test-repo",
        params={
            "repo": "test-owner/test-repo",
            "sha": "abcdef123456",
            "pr_number": "123",
            "ref": "refs/pull/123/head",
            "build_type": "medium",
            "start_after": 1,
        },
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
    )
    service = AsyncMock()
    service.create_pipeline.return_value = pipeline
    service.prepare_pipeline_for_start.return_value = pipeline
    service.supersede_conflicting_test_pipelines.return_value = None
    service.start_pipeline.return_value = pipeline
    db = AsyncMock(spec=AsyncSession)
    db.get.return_value = pipeline
    get_db = create_mock_get_db(db)

    with (
        patch("app.routes.webhooks.BuildPipeline", return_value=service),
        patch("app.routes.webhooks.get_db", get_db),
        patch("app.pipelines.build.get_db", get_db),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()) as status,
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as comment,
    ):
        from app.routes.webhooks import create_pipeline

        assert await create_pipeline(webhook_event) == pipeline_id

    service.start_pipeline.assert_not_awaited()
    service.should_queue_test_build.assert_not_awaited()
    assert status.await_args is not None
    assert comment.await_args is not None
    assert status.await_args.kwargs["description"] == "Build enqueued"
    assert comment.await_args.kwargs["comment"] == "🚧 Test build enqueued."


@pytest.mark.asyncio
async def test_create_pipeline_debounces_default_pr_build_at_capacity(
    db_session_maker,
):
    event_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    webhook_event = WebhookEvent(
        id=event_id,
        payload=SAMPLE_GITHUB_PAYLOAD,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    prepared_pipeline = Pipeline(
        id=pipeline_id,
        app_id="test-repo",
        params={
            "repo": "test-owner/test-repo",
            "sha": "abcdef123456",
            "pr_number": "123",
            "ref": "refs/pull/123/head",
            "build_type": "default",
            "start_after": 1,
        },
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
    )

    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = prepared_pipeline
    mock_pipeline_service.prepare_pipeline_for_start.return_value = prepared_pipeline
    mock_pipeline_service.supersede_conflicting_test_pipelines.return_value = None
    mock_pipeline_service.should_queue_test_build.return_value = False
    mock_pipeline_service.start_pipeline.return_value = prepared_pipeline

    mock_db = AsyncMock(spec=AsyncSession)
    mock_db.get.return_value = prepared_pipeline
    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
        patch("app.routes.webhooks.BuildPipeline", return_value=mock_pipeline_service),
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.pipelines.build.get_db", mock_get_db),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()) as mock_status,
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as mock_comment,
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

    assert result == pipeline_id
    mock_pipeline_service.start_pipeline.assert_not_awaited()
    assert mock_status.await_args is not None
    assert mock_comment.await_args is not None
    assert mock_status.await_args.kwargs["description"] == "Build enqueued"
    assert mock_comment.await_args.kwargs["comment"] == "🚧 Test build enqueued."


@pytest.mark.asyncio
async def test_debounced_pr_notification_continues_after_status_failure(
    db_session_maker,
):
    event = WebhookEvent(
        id=uuid.uuid4(),
        payload=SAMPLE_GITHUB_PAYLOAD,
        repository="test-owner/test-repo",
        actor="test-actor",
    )
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="test-repo",
        params={
            "repo": "test-owner/test-repo",
            "sha": "a" * 40,
            "pr_number": "123",
            "ref": "refs/pull/123/head",
            "start_after": 1,
        },
        status=PipelineStatus.PENDING,
        flat_manager_repo="test",
    )
    service = AsyncMock()
    service.create_pipeline.return_value = pipeline
    service.prepare_pipeline_for_start.return_value = pipeline
    service.supersede_conflicting_test_pipelines.return_value = None
    db = AsyncMock(spec=AsyncSession)
    db.get.return_value = pipeline

    with (
        patch("app.routes.webhooks.BuildPipeline", return_value=service),
        patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
        patch("app.pipelines.build.get_db", create_mock_get_db(db)),
        patch(
            "app.routes.webhooks.update_commit_status",
            AsyncMock(side_effect=RuntimeError("GitHub unavailable")),
        ) as status,
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as comment,
    ):
        from app.routes.webhooks import create_pipeline

        assert await create_pipeline(event) == pipeline.id

    status.assert_awaited_once()
    comment.assert_awaited_once()
    service.start_pipeline.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_pipeline_starts_stable_build_even_at_capacity():
    event_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()

    modified_payload = dict(SAMPLE_PUSH_PAYLOAD)
    modified_payload["after"] = "dddddddddddddddddddddddddddddddddddddddd"

    webhook_event = WebhookEvent(
        id=event_id,
        payload=modified_payload,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    prepared_pipeline = Pipeline(
        id=pipeline_id,
        app_id="test-repo",
        params={
            "repo": "test-owner/test-repo",
            "sha": "abcdef123456",
            "ref": "refs/heads/master",
            "build_type": "medium",
        },
        status=PipelineStatus.PENDING,
        flat_manager_repo="stable",
    )

    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = prepared_pipeline
    mock_pipeline_service.prepare_pipeline_for_start.return_value = prepared_pipeline
    mock_pipeline_service.supersede_conflicting_test_pipelines.return_value = None
    mock_pipeline_service.should_queue_test_build.return_value = False
    mock_pipeline_service.start_pipeline.return_value = prepared_pipeline

    mock_db = AsyncMock(spec=AsyncSession)
    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.BuildPipeline", return_value=mock_pipeline_service),
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.pipelines.build.get_db", mock_get_db),
        patch(
            "app.routes.webhooks.is_eol_only_push",
            AsyncMock(return_value=(False, None)),
        ),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()) as mock_status,
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

    assert result == pipeline_id
    mock_pipeline_service.start_pipeline.assert_awaited_once_with(
        pipeline_id=pipeline_id
    )
    assert mock_status.await_args is not None
    assert mock_status.await_args.kwargs["description"] == "Build enqueued"


@pytest.mark.asyncio
async def test_receive_webhook_creates_pipeline(mock_db):
    """Test that PR webhook events create pipelines."""
    delivery_id = str(uuid.uuid4())
    pipeline_id = uuid.uuid4()

    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch(
            "app.routes.webhooks.create_pipeline",
            AsyncMock(return_value=pipeline_id),
        ),
        patch(
            "app.routes.webhooks.is_eol_only_pr",
            AsyncMock(return_value=(False, None)),
        ),
    ):
        response_data = await process_github_webhook(
            uuid.UUID(delivery_id), None, SAMPLE_GITHUB_PAYLOAD
        )

        assert response_data["message"] == "Webhook received"
        assert response_data["pipeline_id"] == str(pipeline_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ping_disabled, should_post",
    [
        (False, True),
        (True, False),
    ],
)
async def test_create_pipeline_admin_ping(ping_disabled, should_post):
    event_id = uuid.uuid4()
    comment_payload: dict[str, Any] = dict(SAMPLE_COMMENT_PAYLOAD)
    comment_payload["issue"] = {
        "number": 99,
        "pull_request": {
            "url": "https://api.github.com/repos/test-owner/test-repo/pulls/99"
        },
    }
    comment_payload["comment"] = {
        "body": "bot, ping admins",
        "id": 54321,
        "user": {"login": "test-user"},
        "html_url": "https://github.com/test-owner/test-repo/pull/99#comment-54321",
    }

    webhook_event = WebhookEvent(
        id=event_id,
        payload=comment_payload,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_db = AsyncMock(spec=AsyncSession)
    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch(
            "app.routes.webhooks.settings.ff_disable_admin_ping_comment",
            ping_disabled,
        ),
        patch(
            "app.routes.webhooks.add_issue_comment",
            new_callable=AsyncMock,
        ) as mock_add_comment,
        patch("app.routes.webhooks.get_db", mock_get_db),
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

        assert result is None

        if should_post:
            mock_add_comment.assert_awaited_once_with(
                git_repo="test-owner/test-repo",
                issue_number=99,
                comment="Contacted Flathub admins: cc @flathub/reviewers",
                check_duplicates=True,
            )
        else:
            mock_add_comment.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag_enabled",
    [True, False],
)
async def test_create_pipeline_disable_test_builds_pr(flag_enabled, db_session_maker):
    event_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    webhook_event = WebhookEvent(
        id=event_id,
        payload=SAMPLE_GITHUB_PAYLOAD,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="org.flathub.test-repo",
        params={},
        status=PipelineStatus.PENDING,
    )

    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = mock_pipeline
    mock_pipeline_service.prepare_pipeline_for_start.return_value = mock_pipeline
    mock_pipeline_service.supersede_conflicting_test_pipelines.return_value = None
    mock_pipeline_service.should_queue_test_build.return_value = False
    mock_pipeline_service.start_pipeline.return_value = mock_pipeline

    mock_db = AsyncMock(spec=AsyncSession)
    mock_db.get.return_value = mock_pipeline
    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.settings.ff_disable_test_builds", flag_enabled),
        patch(
            "app.routes.webhooks.settings.statuspage_url",
            "https://status.example.test",
        ),
        patch(
            "app.routes.webhooks.create_pr_comment",
            new_callable=AsyncMock,
        ) as mock_pr_comment,
        patch("app.routes.webhooks.BuildPipeline", return_value=mock_pipeline_service),
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.pipelines.build.get_db", mock_get_db),
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

        if flag_enabled:
            assert result is None
            mock_pr_comment.assert_awaited_once()
            call_kwargs = mock_pr_comment.call_args.kwargs
            assert call_kwargs["git_repo"] == "test-owner/test-repo"
            assert call_kwargs["pr_number"] == 123
            assert "bot, build" in call_kwargs["comment"]
            assert "https://status.example.test" in call_kwargs["comment"]
            mock_pipeline_service.create_pipeline.assert_not_called()
        else:
            assert result == pipeline_id
            mock_pr_comment.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag_enabled",
    [True, False],
)
async def test_create_pipeline_disable_test_builds_bot_build(
    flag_enabled, db_session_maker
):
    event_id = uuid.uuid4()
    comment_payload: dict[str, Any] = dict(SAMPLE_COMMENT_PAYLOAD)
    comment_payload["issue"] = {
        "number": 99,
        "body": "",
        "pull_request": {
            "url": "https://api.github.com/repos/test-owner/test-repo/pulls/99"
        },
        "user": {"login": "test-user"},
    }
    comment_payload["comment"] = {
        "body": "bot, build",
        "id": 54321,
        "user": {"login": "test-user"},
        "html_url": "https://github.com/test-owner/test-repo/pull/99#comment-54321",
    }

    webhook_event = WebhookEvent(
        id=event_id,
        payload=comment_payload,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    pipeline_id = uuid.uuid4()
    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="org.flathub.test-repo",
        params={},
        status=PipelineStatus.PENDING,
    )
    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = mock_pipeline
    mock_pipeline_service.prepare_pipeline_for_start.return_value = mock_pipeline
    mock_pipeline_service.supersede_conflicting_test_pipelines.return_value = None
    mock_pipeline_service.should_queue_test_build.return_value = False
    mock_pipeline_service.start_pipeline.return_value = mock_pipeline

    mock_db = AsyncMock(spec=AsyncSession)
    mock_get_db = create_mock_get_db(mock_db)

    pr_data = {
        "head": {"sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        "state": "open",
        "base": {"ref": "master"},
    }

    with (
        patch("app.routes.webhooks.settings.ff_disable_test_builds", flag_enabled),
        patch(
            "app.routes.webhooks.settings.statuspage_url",
            "https://status.example.test",
        ),
        patch(
            "app.routes.webhooks.create_pr_comment",
            new_callable=AsyncMock,
        ) as mock_pr_comment,
        patch("app.routes.webhooks.BuildPipeline", return_value=mock_pipeline_service),
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.pipelines.build.get_db", mock_get_db),
    ):
        mock_httpx = MockHttpxClient()
        mock_response = mock_httpx.set_response("request")
        mock_response.json.return_value = pr_data

        with mock_httpx.patch():
            from app.routes.webhooks import create_pipeline

            result = await create_pipeline(webhook_event)

        if flag_enabled:
            assert result is None
            mock_pr_comment.assert_awaited_once()
            call_kwargs = mock_pr_comment.call_args.kwargs
            assert call_kwargs["git_repo"] == "test-owner/test-repo"
            assert call_kwargs["pr_number"] == 99
            assert "bot, build" in call_kwargs["comment"]
            assert "https://status.example.test" in call_kwargs["comment"]
            mock_pipeline_service.create_pipeline.assert_not_called()
        else:
            assert result == pipeline_id
            mock_pr_comment.assert_not_awaited()


# Test data for retry functionality
SAMPLE_ISSUE_BODY_STABLE = """The stable build pipeline for `test-app` failed.

Commit SHA: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
Build log: https://github.com/flathub-infra/vorarbeiter/actions/runs/123456789"""

SAMPLE_ISSUE_BODY_BETA = """The beta build pipeline for `test-app` failed.

Commit SHA: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
Build log: https://github.com/flathub-infra/vorarbeiter/actions/runs/987654321"""

SAMPLE_ISSUE_BODY_BETA_JOB_FAILURE = """The publish job for `test-app` failed in the beta repository.

**Build Information:**
- Commit SHA: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
- Build ID: 456
- Build log: https://example.com/log/123"""

SAMPLE_ISSUE_BODY_BETA_VALIDATION_FAILURE = """The build for `test-app` failed validation during publication in the beta repository.

**Build Information:**
- Commit SHA: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
- Build ID: 456
- Build log: https://github.com/flathub-infra/vorarbeiter/actions/runs/987654321"""

SAMPLE_ISSUE_BODY_JOB_FAILURE = """The commit job for `test-app` failed in the stable repository.

**Build Information:**
- Commit SHA: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
- Build ID: 456
- Build log: https://example.com/log/123

**Job Details:**
- Job ID: 789
- Job status: https://hub.flathub.org/status/789

cc @flathub/build-moderation"""

SAMPLE_ISSUE_BODY_VALIDATION_FAILURE = """The build for `test-app` failed validation during publication in the stable repository.

**Build Information:**
- Commit SHA: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
- Build ID: 456
- Build log: https://github.com/flathub-infra/vorarbeiter/actions/runs/123456789

**Validation Failure:**
```
1 out of 1 checks failed (flathub-hooks)
```

cc @flathub/build-moderation"""

SAMPLE_RETRY_COMMENT_PAYLOAD = {
    "repository": {"full_name": "flathub/test-app"},
    "sender": {"login": "test-actor"},
    "action": "created",
    "comment": {"body": "bot, retry", "user": {"login": "test-user"}},
    "issue": {
        "number": 123,
        "body": SAMPLE_ISSUE_BODY_STABLE,
        "state": "open",
        "user": {"login": "flathubbot"},
    },
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("issue_body", "workflow_title", "sha", "ref", "flat_manager_repo"),
    [
        (
            SAMPLE_ISSUE_BODY_STABLE,
            "Build from refs/heads/master",
            "a" * 40,
            "refs/heads/master",
            "stable",
        ),
        (SAMPLE_ISSUE_BODY_BETA, None, "b" * 40, "refs/heads/beta", "beta"),
    ],
)
async def test_parse_failure_issue_build(
    issue_body, workflow_title, sha, ref, flat_manager_repo
):
    from app.routes.webhooks import parse_failure_issue

    with patch(
        "app.utils.github.get_workflow_run_title",
        AsyncMock(return_value=workflow_title),
    ):
        result = await parse_failure_issue(issue_body, "flathub/test-app")

    assert result is not None
    assert result["sha"] == sha
    assert result["repo"] == "flathub/test-app"
    assert result["ref"] == ref
    assert result["flat_manager_repo"] == flat_manager_repo
    assert result["issue_type"] == "build_failure"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("issue_body", "sha", "ref", "flat_manager_repo", "job_type"),
    [
        (
            SAMPLE_ISSUE_BODY_JOB_FAILURE,
            "a" * 40,
            "refs/heads/master",
            "stable",
            "commit",
        ),
        (
            SAMPLE_ISSUE_BODY_BETA_JOB_FAILURE,
            "b" * 40,
            "refs/heads/beta",
            "beta",
            "publish",
        ),
    ],
)
async def test_parse_failure_issue_job_failure(
    issue_body, sha, ref, flat_manager_repo, job_type
):
    from app.routes.webhooks import parse_failure_issue

    result = await parse_failure_issue(issue_body, "flathub/test-app")

    assert result is not None
    assert result["sha"] == sha
    assert result["repo"] == "flathub/test-app"
    assert result["ref"] == ref
    assert result["flat_manager_repo"] == flat_manager_repo
    assert result["issue_type"] == "job_failure"
    assert result["job_type"] == job_type


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("issue_body", "workflow_title", "sha", "ref", "flat_manager_repo"),
    [
        (
            SAMPLE_ISSUE_BODY_VALIDATION_FAILURE,
            "Build from refs/heads/master",
            "a" * 40,
            "refs/heads/master",
            "stable",
        ),
        (
            SAMPLE_ISSUE_BODY_BETA_VALIDATION_FAILURE,
            None,
            "b" * 40,
            "refs/heads/beta",
            "beta",
        ),
    ],
)
async def test_parse_failure_issue_validation_failure(
    issue_body, workflow_title, sha, ref, flat_manager_repo
):
    from app.routes.webhooks import parse_failure_issue

    with patch(
        "app.utils.github.get_workflow_run_title",
        AsyncMock(return_value=workflow_title),
    ):
        result = await parse_failure_issue(issue_body, "flathub/test-app")

    assert result is not None
    assert result["sha"] == sha
    assert result["repo"] == "flathub/test-app"
    assert result["ref"] == ref
    assert result["flat_manager_repo"] == flat_manager_repo
    assert result["issue_type"] == "validation_failure"


@pytest.mark.asyncio
async def test_parse_failure_issue_invalid():
    from app.routes.webhooks import parse_failure_issue

    invalid_body = "This is not a build failure issue."
    result = await parse_failure_issue(invalid_body, "flathub/test-app")

    assert result is None


def rejection_issue_body(build_id: int, pipeline_id: uuid.UUID) -> str:
    return (
        f"A change in [build {build_id}](https://builds.flathub.org/api/pipelines/"
        f"{pipeline_id}/log_url) has been reviewed by the Flathub team "
        "(@flathub/build-moderation), and rejected for the following reason:\n"
        "\n> Is there any reason it can't use the Secrets portal?\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flat_manager_repo", "ref"),
    [("stable", "refs/heads/master"), ("beta", "refs/heads/beta")],
)
async def test_parse_failure_issue_build_rejection(
    db_session_maker, flat_manager_repo, ref
):
    from app.routes.webhooks import parse_failure_issue

    pipeline_id = uuid.uuid4()
    async with db_session_maker() as db:
        db.add(
            Pipeline(
                id=pipeline_id,
                app_id="test-app",
                params={"repo": "flathub/test-app", "ref": ref, "sha": "a" * 40},
                flat_manager_repo=flat_manager_repo,
                build_id=324427,
                status=PipelineStatus.FAILED,
            )
        )
        await db.commit()

        with patch("app.routes.webhooks.get_db", create_mock_get_db(db)):
            result = await parse_failure_issue(
                rejection_issue_body(324427, pipeline_id), "flathub/test-app"
            )

    assert result == {
        "sha": "a" * 40,
        "repo": "flathub/test-app",
        "ref": ref,
        "flat_manager_repo": flat_manager_repo,
        "issue_type": "build_rejection",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("build_id", "repo", "flat_manager_repo", "exists"),
    [
        (324427, "flathub/test-app", "stable", False),
        (1, "flathub/test-app", "stable", True),
        (324427, "flathub/other-app", "stable", True),
        (324427, "flathub/test-app", "test", True),
    ],
)
async def test_parse_failure_issue_build_rejection_mismatch(
    db_session_maker, build_id, repo, flat_manager_repo, exists
):
    from app.routes.webhooks import parse_failure_issue

    pipeline_id = uuid.uuid4()
    async with db_session_maker() as db:
        if exists:
            db.add(
                Pipeline(
                    id=pipeline_id,
                    app_id="test-app",
                    params={
                        "repo": repo,
                        "ref": "refs/heads/master",
                        "sha": "a" * 40,
                    },
                    flat_manager_repo=flat_manager_repo,
                    build_id=324427,
                    status=PipelineStatus.FAILED,
                )
            )
            await db.commit()

        with patch("app.routes.webhooks.get_db", create_mock_get_db(db)):
            result = await parse_failure_issue(
                rejection_issue_body(build_id, pipeline_id), "flathub/test-app"
            )

    assert result is None


def test_should_store_event_bot_retry():
    from app.routes.webhooks import should_store_event

    payload = {"comment": {"body": "bot, retry"}, "action": "created"}

    assert should_store_event(payload) is True


def test_should_store_event_bot_retry_case_insensitive():
    from app.routes.webhooks import should_store_event

    payload = {"comment": {"body": "Bot, Retry"}, "action": "created"}

    assert should_store_event(payload) is True


@pytest.mark.asyncio
async def test_validate_retry_permissions_collaborator(mock_httpx):
    from app.routes.webhooks import validate_retry_permissions

    mock_httpx.set_response("request", status_code=204)

    with (
        mock_httpx.patch(),
        patch("app.routes.webhooks.settings.flathubbot_token", "test-token"),
    ):
        result = await validate_retry_permissions("flathub/test-app", "test-user")

        assert result is True


@pytest.mark.asyncio
async def test_validate_retry_permissions_org_member(mock_httpx):
    from app.routes.webhooks import validate_retry_permissions

    collab_response = MagicMock()
    collab_response.status_code = 404

    org_response = MagicMock()
    org_response.status_code = 204

    mock_httpx.set_response("request", side_effect=[collab_response, org_response])

    with (
        mock_httpx.patch(),
        patch("app.routes.webhooks.settings.flathubbot_token", "test-token"),
    ):
        result = await validate_retry_permissions("flathub/test-app", "test-user")

        assert result is True


@pytest.mark.asyncio
async def test_validate_retry_permissions_denied(mock_httpx):
    from app.routes.webhooks import validate_retry_permissions

    collab_response = MagicMock()
    collab_response.status_code = 404

    org_response = MagicMock()
    org_response.status_code = 404

    mock_httpx.set_response("request", side_effect=[collab_response, org_response])

    with (
        mock_httpx.patch(),
        patch("app.routes.webhooks.settings.flathubbot_token", "test-token"),
    ):
        result = await validate_retry_permissions("flathub/test-app", "test-user")

        assert result is False


@pytest.mark.asyncio
async def test_handle_issue_retry_success():
    from app.routes.webhooks import handle_issue_retry

    pipeline_id = uuid.uuid4()

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="test-app",
        params={"retry_count": 1, "retry_from_issue": 123},
        status=PipelineStatus.PENDING,
    )

    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = mock_pipeline
    mock_pipeline_service.prepare_pipeline_for_start.return_value = mock_pipeline
    mock_pipeline_service.supersede_conflicting_test_pipelines.return_value = None
    mock_pipeline_service.should_queue_test_build.return_value = False
    mock_pipeline_service.start_pipeline.return_value = mock_pipeline

    with (
        patch("app.routes.webhooks.validate_retry_permissions", return_value=True),
        patch("app.routes.webhooks.is_issue_edited", AsyncMock(return_value=False)),
        patch(
            "app.routes.webhooks.BuildFailureIssueService.get_retry_params",
            AsyncMock(return_value=None),
        ) as get_retry_params,
        patch(
            "app.utils.github.get_workflow_run_title",
            AsyncMock(return_value="Build from refs/heads/master"),
        ),
        patch(
            "app.routes.webhooks.find_retry_base_sha",
            AsyncMock(return_value="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"),
        ),
        patch("app.routes.webhooks.BuildPipeline", return_value=mock_pipeline_service),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()),
        patch("app.routes.webhooks.add_issue_comment", AsyncMock()),
        patch("app.routes.webhooks.close_github_issue", AsyncMock()),
    ):
        result = await handle_issue_retry(
            git_repo="flathub/test-app",
            issue_number=123,
            issue_body=SAMPLE_ISSUE_BODY_STABLE,
            comment_author="test-user",
        )

        assert result == pipeline_id
        mock_pipeline_service.create_pipeline.assert_called_once()
        params = mock_pipeline_service.create_pipeline.call_args.kwargs["params"]
        assert params["sha"] == "a" * 40
        assert params["base_sha"] == "b" * 40
        mock_pipeline_service.start_pipeline.assert_called_once()
        get_retry_params.assert_awaited_once_with("flathub/test-app", "test-app", 123)


@pytest.mark.asyncio
async def test_handle_issue_retry_permission_denied():
    from app.routes.webhooks import handle_issue_retry

    with (
        patch("app.routes.webhooks.validate_retry_permissions", return_value=False),
        patch("app.routes.webhooks.is_issue_edited", AsyncMock(return_value=False)),
        patch(
            "app.routes.webhooks.BuildFailureIssueService.get_retry_params",
            AsyncMock(),
        ) as get_retry_params,
        patch("app.utils.github.get_workflow_run_title", AsyncMock(return_value=None)),
        patch("app.routes.webhooks.add_issue_comment", AsyncMock()) as mock_comment,
    ):
        result = await handle_issue_retry(
            git_repo="flathub/test-app",
            issue_number=123,
            issue_body=SAMPLE_ISSUE_BODY_STABLE,
            comment_author="unauthorized-user",
        )

        assert result is None
        mock_comment.assert_called_once()
        _args, kwargs = mock_comment.call_args
        assert "does not have permission" in kwargs["comment"]
        get_retry_params.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("org_member", [True, False])
async def test_handle_issue_retry_build_rejection_requires_org_member(org_member):
    from app.routes.webhooks import handle_issue_retry

    pipeline_id = uuid.uuid4()
    mock_pipeline = Pipeline(
        id=pipeline_id, app_id="test-app", params={}, status=PipelineStatus.PENDING
    )
    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = mock_pipeline
    mock_pipeline_service.start_pipeline.return_value = mock_pipeline
    rejection_params = {
        "sha": "a" * 40,
        "repo": "flathub/test-app",
        "ref": "refs/heads/master",
        "flat_manager_repo": "stable",
        "issue_type": "build_rejection",
    }

    with (
        patch("app.routes.webhooks.is_issue_edited", AsyncMock(return_value=False)),
        patch(
            "app.routes.webhooks.is_org_member", AsyncMock(return_value=org_member)
        ) as is_org_member,
        patch(
            "app.routes.webhooks.validate_retry_permissions",
            AsyncMock(return_value=True),
        ) as validate_permissions,
        patch(
            "app.routes.webhooks.BuildFailureIssueService.get_retry_params",
            AsyncMock(return_value=None),
        ),
        patch(
            "app.routes.webhooks.parse_failure_issue",
            AsyncMock(return_value=rejection_params),
        ),
        patch("app.routes.webhooks.find_retry_base_sha", AsyncMock(return_value=None)),
        patch("app.routes.webhooks.BuildPipeline", return_value=mock_pipeline_service),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()),
        patch("app.routes.webhooks.add_issue_comment", AsyncMock()) as add_comment,
        patch("app.routes.webhooks.close_github_issue", AsyncMock()),
    ):
        result = await handle_issue_retry(
            git_repo="flathub/test-app",
            issue_number=93,
            issue_body=rejection_issue_body(324427, uuid.uuid4()),
            comment_author="maintainer",
        )

    is_org_member.assert_awaited_once_with("flathub", "maintainer")
    validate_permissions.assert_not_awaited()
    if org_member:
        assert result == pipeline_id
        mock_pipeline_service.create_pipeline.assert_awaited_once()
    else:
        assert result is None
        mock_pipeline_service.create_pipeline.assert_not_awaited()
        assert "does not have permission" in add_comment.call_args.kwargs["comment"]


@pytest.mark.asyncio
async def test_handle_issue_retry_prefers_tracked_failure_metadata():
    from app.routes.webhooks import handle_issue_retry

    pipeline_id = uuid.uuid4()
    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="test-app",
        params={},
        status=PipelineStatus.PENDING,
    )
    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = mock_pipeline
    mock_pipeline_service.start_pipeline.return_value = mock_pipeline
    tracked_params = {
        "sha": "b" * 40,
        "repo": "flathub/test-app",
        "ref": "refs/heads/branch/24.08",
        "flat_manager_repo": "stable",
        "issue_type": "build_failure",
    }

    with (
        patch("app.routes.webhooks.validate_retry_permissions", return_value=True),
        patch("app.routes.webhooks.is_issue_edited", AsyncMock(return_value=False)),
        patch(
            "app.routes.webhooks.BuildFailureIssueService.get_retry_params",
            AsyncMock(return_value=tracked_params),
        ) as get_retry_params,
        patch(
            "app.routes.webhooks.parse_failure_issue", AsyncMock()
        ) as parse_failure_issue,
        patch(
            "app.routes.webhooks.find_retry_base_sha",
            AsyncMock(return_value=None),
        ),
        patch("app.routes.webhooks.BuildPipeline", return_value=mock_pipeline_service),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()),
        patch("app.routes.webhooks.add_issue_comment", AsyncMock()),
        patch("app.routes.webhooks.close_github_issue", AsyncMock()),
    ):
        result = await handle_issue_retry(
            git_repo="flathub/test-app",
            issue_number=123,
            issue_body="Legacy body with stale metadata",
            comment_author="test-user",
        )

    assert result == pipeline_id
    get_retry_params.assert_awaited_once_with("flathub/test-app", "test-app", 123)
    parse_failure_issue.assert_not_awaited()
    params = mock_pipeline_service.create_pipeline.call_args.kwargs["params"]
    assert params["sha"] == "b" * 40
    assert params["ref"] == "refs/heads/branch/24.08"
    assert params["retry_from_issue"] == 123


@pytest.mark.asyncio
async def test_handle_issue_retry_edited_issue_aborts_before_lookup():
    from app.routes.webhooks import handle_issue_retry

    validate_permissions = AsyncMock(return_value=True)
    get_retry_params = AsyncMock()
    build_pipeline = AsyncMock()
    with (
        patch("app.routes.webhooks.is_issue_edited", AsyncMock(return_value=True)),
        patch("app.routes.webhooks.validate_retry_permissions", validate_permissions),
        patch(
            "app.routes.webhooks.BuildFailureIssueService.get_retry_params",
            get_retry_params,
        ),
        patch("app.routes.webhooks.BuildPipeline", build_pipeline),
        patch("app.routes.webhooks.add_issue_comment", AsyncMock()) as add_comment,
    ):
        result = await handle_issue_retry(
            git_repo="flathub/test-app",
            issue_number=123,
            issue_body=SAMPLE_ISSUE_BODY_STABLE,
            comment_author="test-user",
        )

    assert result is None
    validate_permissions.assert_not_awaited()
    get_retry_params.assert_not_awaited()
    build_pipeline.assert_not_called()
    add_comment.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_issue_retry_invalid_issue():
    from app.routes.webhooks import handle_issue_retry

    invalid_body = "This is not a build failure issue."

    with (
        patch("app.routes.webhooks.validate_retry_permissions", return_value=True),
        patch("app.routes.webhooks.is_issue_edited", AsyncMock(return_value=False)),
        patch(
            "app.routes.webhooks.BuildFailureIssueService.get_retry_params",
            AsyncMock(return_value=None),
        ),
        patch("app.utils.github.get_workflow_run_title", AsyncMock(return_value=None)),
        patch("app.routes.webhooks.add_issue_comment", AsyncMock()) as mock_comment,
    ):
        result = await handle_issue_retry(
            git_repo="flathub/test-app",
            issue_number=123,
            issue_body=invalid_body,
            comment_author="test-user",
        )

        assert result is None
        mock_comment.assert_called_once()
        _args, kwargs = mock_comment.call_args
        assert "Could not parse build parameters" in kwargs["comment"]


SAMPLE_CLOSED_PR_PAYLOAD = {
    "repository": {"full_name": "test-owner/test-repo"},
    "sender": {"login": "test-actor"},
    "action": "synchronize",
    "pull_request": {
        "number": 123,
        "state": "closed",
        "head": {
            "ref": "feature-branch",
            "sha": "abcdef123456",
        },
        "base": {
            "ref": "main",
        },
    },
}

SAMPLE_COMMENT_CLOSED_PR_PAYLOAD = {
    "repository": {"full_name": "test-owner/test-repo"},
    "sender": {"login": "test-actor"},
    "action": "created",
    "comment": {"body": "bot, build"},
    "issue": {
        "number": 42,
        "pull_request": {
            "url": "https://api.github.com/repos/test-owner/test-repo/pulls/42"
        },
    },
}


@pytest.mark.asyncio
async def test_create_pipeline_pr_closed_state(db_session_maker):
    event_id = uuid.uuid4()
    webhook_event = WebhookEvent(
        id=event_id,
        payload=SAMPLE_CLOSED_PR_PAYLOAD,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    async with db_session_maker() as db:
        with (
            patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
            patch("app.routes.webhooks.logger") as mock_logger,
        ):
            from app.routes.webhooks import create_pipeline

            result = await create_pipeline(webhook_event)

            assert result is None
            mock_logger.info.assert_called_once_with(
                "PR is closed, skipping pipeline creation",
                pr_number=123,
                repo="test-owner/test-repo",
                action="synchronize",
            )


@pytest.mark.asyncio
async def test_create_pipeline_pr_opened_closed_state():
    """Test that create_pipeline returns None for opened action on closed PR."""
    event_id = uuid.uuid4()

    closed_pr_payload = dict(SAMPLE_CLOSED_PR_PAYLOAD)
    closed_pr_payload["action"] = "opened"

    webhook_event = WebhookEvent(
        id=event_id,
        payload=closed_pr_payload,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_db = AsyncMock(spec=AsyncSession)
    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.routes.webhooks.logger") as mock_logger,
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

        assert result is None
        mock_logger.info.assert_called_once_with(
            "PR is closed, skipping pipeline creation",
            pr_number=123,
            repo="test-owner/test-repo",
            action="opened",
        )


@pytest.mark.asyncio
async def test_create_pipeline_pr_reopened_closed_state():
    """Test that create_pipeline returns None for reopened action on closed PR."""
    event_id = uuid.uuid4()

    closed_pr_payload = dict(SAMPLE_CLOSED_PR_PAYLOAD)
    closed_pr_payload["action"] = "reopened"

    webhook_event = WebhookEvent(
        id=event_id,
        payload=closed_pr_payload,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_db = AsyncMock(spec=AsyncSession)
    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.routes.webhooks.logger") as mock_logger,
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

        assert result is None
        mock_logger.info.assert_called_once_with(
            "PR is closed, skipping pipeline creation",
            pr_number=123,
            repo="test-owner/test-repo",
            action="reopened",
        )


@pytest.mark.asyncio
async def test_create_pipeline_bot_build_closed_pr():
    """Test that create_pipeline returns None and posts comment for 'bot, build' on closed PR."""
    event_id = uuid.uuid4()
    webhook_event = WebhookEvent(
        id=event_id,
        payload=SAMPLE_COMMENT_CLOSED_PR_PAYLOAD,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_db = AsyncMock(spec=AsyncSession)
    mock_get_db = create_mock_get_db(mock_db)

    mock_pr_response = {
        "number": 42,
        "state": "closed",
        "head": {"sha": "abcdef123456"},
    }

    mock_httpx = MockHttpxClient()
    mock_response = mock_httpx.set_response("request")
    mock_response.json.return_value = mock_pr_response

    with (
        patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.routes.webhooks.logger") as mock_logger,
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as mock_comment,
        patch("app.routes.webhooks.settings.flathubbot_token", "test-token"),
        mock_httpx.patch(),
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

        assert result is None
        mock_logger.info.assert_called_once_with(
            "PR is closed/merged, ignoring 'bot, build' command",
            pr_number=42,
            repo="test-owner/test-repo",
            pr_state="closed",
        )
        mock_comment.assert_called_once_with(
            git_repo="test-owner/test-repo",
            pr_number=42,
            comment="❌ Cannot build closed or merged PR. Please reopen the PR if you want to trigger a build.",
        )


@pytest.mark.asyncio
async def test_create_pipeline_bot_build_merged_pr():
    """Test that create_pipeline returns None and posts comment for 'bot, build' on merged PR."""
    event_id = uuid.uuid4()
    webhook_event = WebhookEvent(
        id=event_id,
        payload=SAMPLE_COMMENT_CLOSED_PR_PAYLOAD,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_db = AsyncMock(spec=AsyncSession)
    mock_get_db = create_mock_get_db(mock_db)

    mock_pr_response = {
        "number": 42,
        "state": "merged",
        "head": {"sha": "abcdef123456"},
    }

    mock_httpx = MockHttpxClient()
    mock_response = mock_httpx.set_response("request")
    mock_response.json.return_value = mock_pr_response

    with (
        patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.routes.webhooks.logger") as mock_logger,
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as mock_comment,
        patch("app.routes.webhooks.settings.flathubbot_token", "test-token"),
        mock_httpx.patch(),
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

        assert result is None
        mock_logger.info.assert_called_once_with(
            "PR is closed/merged, ignoring 'bot, build' command",
            pr_number=42,
            repo="test-owner/test-repo",
            pr_state="merged",
        )
        mock_comment.assert_called_once_with(
            git_repo="test-owner/test-repo",
            pr_number=42,
            comment="❌ Cannot build closed or merged PR. Please reopen the PR if you want to trigger a build.",
        )


@pytest.mark.asyncio
async def test_create_pipeline_bot_build_open_pr_continues(db_session_maker):
    """Test that create_pipeline continues normally for 'bot, build' on open PR."""
    event_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    webhook_event = WebhookEvent(
        id=event_id,
        payload=SAMPLE_COMMENT_CLOSED_PR_PAYLOAD,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="test-repo",
        params={"pr_number": "42", "ref": "refs/pull/42/head"},
        status=PipelineStatus.PENDING,
    )

    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = mock_pipeline
    mock_pipeline_service.prepare_pipeline_for_start.return_value = mock_pipeline
    mock_pipeline_service.supersede_conflicting_test_pipelines.return_value = None
    mock_pipeline_service.should_queue_test_build.return_value = False
    mock_pipeline_service.start_pipeline.return_value = mock_pipeline

    mock_db = AsyncMock(spec=AsyncSession)
    mock_db.get.return_value = mock_pipeline
    mock_get_db = create_mock_get_db(mock_db)

    mock_pr_response = {
        "number": 42,
        "state": "open",
        "head": {"sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        "base": {"ref": "master"},
    }

    mock_httpx = MockHttpxClient()
    mock_response = mock_httpx.set_response("request")
    mock_response.json.return_value = mock_pr_response

    with (
        patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.pipelines.build.get_db", mock_get_db),
        patch(
            "app.routes.webhooks.BuildPipeline",
            return_value=mock_pipeline_service,
        ),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()),
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()),
        patch("app.routes.webhooks.settings.flathubbot_token", "test-token"),
        mock_httpx.patch(),
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

        assert result == pipeline_id
        mock_pipeline_service.create_pipeline.assert_called_once()
        mock_pipeline_service.start_pipeline.assert_called_once()


@pytest.mark.asyncio
async def test_handle_eol_only_push_beta_ref():
    """Test that beta ref uses 'beta' flat-manager repo."""
    from app.routes.webhooks import handle_eol_only_push

    event = WebhookEvent(
        id=uuid.uuid4(),
        payload={},
        repository="test-owner/test-repo",
        actor="test-actor",
    )
    eol_data = {"end_of_life": "This application is no longer maintained."}

    mock_client = AsyncMock()
    mock_client.republish = AsyncMock(return_value={"status": "ok"})

    with (
        patch("app.routes.webhooks.get_flat_manager_client", return_value=mock_client),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()),
    ):
        await handle_eol_only_push(event, "refs/heads/beta", "abcdef123456", eol_data)

        mock_client.republish.assert_awaited_once_with(
            repo="beta",
            app_id="test-repo",
            end_of_life="This application is no longer maintained.",
            end_of_life_rebase=None,
        )


@pytest.mark.asyncio
async def test_handle_eol_only_push_branch_ref():
    """Test that branch/* refs use 'stable' flat-manager repo."""
    from app.routes.webhooks import handle_eol_only_push

    event = WebhookEvent(
        id=uuid.uuid4(),
        payload={},
        repository="test-owner/test-repo",
        actor="test-actor",
    )
    eol_data = {"end_of_life": "This application is no longer maintained."}

    mock_client = AsyncMock()
    mock_client.republish = AsyncMock(return_value={"status": "ok"})

    with (
        patch("app.routes.webhooks.get_flat_manager_client", return_value=mock_client),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()),
    ):
        await handle_eol_only_push(
            event, "refs/heads/branch/foo", "abcdef123456", eol_data
        )

        mock_client.republish.assert_awaited_once_with(
            repo="stable",
            app_id="test-repo",
            end_of_life="This application is no longer maintained.",
            end_of_life_rebase=None,
        )


@pytest.mark.asyncio
async def test_handle_eol_only_push_non_production_ref():
    """Test that non-production refs are skipped."""
    from app.routes.webhooks import handle_eol_only_push

    event = WebhookEvent(
        id=uuid.uuid4(),
        payload={},
        repository="test-owner/test-repo",
        actor="test-actor",
    )
    eol_data = {"end_of_life": "This application is no longer maintained."}

    mock_client = AsyncMock()
    mock_client.republish = AsyncMock(return_value={"status": "ok"})

    with (
        patch("app.routes.webhooks.get_flat_manager_client", return_value=mock_client),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()) as mock_status,
    ):
        await handle_eol_only_push(
            event, "refs/heads/develop", "abcdef123456", eol_data
        )

        mock_client.republish.assert_not_awaited()
        mock_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_fetch_flathub_json_http_error(mock_httpx):
    """Test that HTTP errors return None."""
    from app.routes.webhooks import fetch_flathub_json

    mock_httpx.set_response("request", side_effect=httpx.HTTPError("Server error"))

    with mock_httpx.patch():
        result = await fetch_flathub_json("test-owner/test-repo", "abc123")

    assert result is None


@pytest.mark.asyncio
async def test_republish_http_error():
    """Test that republish HTTP error sets failure status."""
    from app.routes.webhooks import handle_eol_only_push

    event = WebhookEvent(
        id=uuid.uuid4(),
        payload={},
        repository="test-owner/test-repo",
        actor="test-actor",
    )
    eol_data = {"end_of_life": "This application is no longer maintained."}

    mock_client = AsyncMock()
    mock_client.republish = AsyncMock(
        side_effect=httpx.HTTPStatusError(
            "Internal Server Error",
            request=MagicMock(),
            response=MagicMock(status_code=500),
        )
    )

    with (
        patch("app.routes.webhooks.get_flat_manager_client", return_value=mock_client),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()) as mock_status,
    ):
        await handle_eol_only_push(event, "refs/heads/master", "abcdef123456", eol_data)

        assert mock_status.await_args_list[0].kwargs["state"] == "pending"
        assert mock_status.await_args_list[1].kwargs["state"] == "failure"
        assert "failed" in mock_status.await_args_list[1].kwargs["description"]


def test_get_eol_only_changes_boolean_value():
    """Test that boolean EOL values return None."""
    from app.routes.webhooks import get_eol_only_changes

    base_json = {"end-of-life": "Old message"}
    head_json = {"end-of-life": True}

    result = get_eol_only_changes(base_json, head_json)

    assert result is None


@pytest.mark.asyncio
async def test_fetch_flathub_json_non_object(mock_httpx):
    """Test that non-object JSON returns empty dict."""
    from app.routes.webhooks import fetch_flathub_json

    mock_httpx.set_response("request", json_data=["array", "instead", "of", "object"])

    with mock_httpx.patch():
        result = await fetch_flathub_json("test-owner/test-repo", "abc123")

    assert result == {}


def test_should_store_event_bot_cancel():
    from app.routes.webhooks import should_store_event

    assert should_store_event(SAMPLE_BOT_CANCEL_PAYLOAD) is True


def test_should_store_event_bot_cancel_in_code_ticks():
    from app.routes.webhooks import should_store_event

    payload = {
        "repository": {"full_name": "test-owner/test-repo"},
        "sender": {"login": "test-actor"},
        "action": "created",
        "comment": {"body": "`bot, cancel`"},
    }
    assert should_store_event(payload) is False


@pytest.mark.asyncio
async def test_create_pipeline_bot_cancel_active_pipelines():
    event_id = uuid.uuid4()
    pipeline_id_1 = uuid.uuid4()
    pipeline_id_2 = uuid.uuid4()

    webhook_event = WebhookEvent(
        id=event_id,
        payload=SAMPLE_BOT_CANCEL_PAYLOAD,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_pipeline_1 = Pipeline(
        id=pipeline_id_1,
        app_id="test-repo",
        params={"ref": "refs/pull/42/head"},
        status=PipelineStatus.RUNNING,
        build_id=100,
        provider_data={"owner": "flathub-infra", "repo": "vorarbeiter", "run_id": 999},
    )
    mock_pipeline_2 = Pipeline(
        id=pipeline_id_2,
        app_id="test-repo",
        params={"ref": "refs/pull/42/head"},
        status=PipelineStatus.PENDING,
        provider_data={},
    )

    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = [
        mock_pipeline_1,
        mock_pipeline_2,
    ]

    mock_db = AsyncMock(spec=AsyncSession)
    mock_db.execute.return_value = mock_result
    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch(
            "app.routes.webhooks.create_pr_comment", new_callable=AsyncMock
        ) as mock_comment,
        patch("app.routes.webhooks.get_flat_manager_client") as mock_get_flat_manager,
        patch("app.routes.webhooks.GitHubActionsService") as MockGHActions,
    ):
        mock_fm = AsyncMock()
        mock_get_flat_manager.return_value = mock_fm

        mock_gh_actions = AsyncMock()
        MockGHActions.return_value = mock_gh_actions

        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

        assert result is None
        assert mock_pipeline_1.status == PipelineStatus.CANCELLED
        assert mock_pipeline_2.status == PipelineStatus.CANCELLED
        assert mock_pipeline_1.finished_at is not None
        assert mock_pipeline_2.finished_at is not None

        mock_fm.purge.assert_awaited_once_with(100)
        mock_gh_actions.cancel.assert_awaited_once_with(
            str(pipeline_id_1),
            {"owner": "flathub-infra", "repo": "vorarbeiter", "run_id": 999},
        )
        mock_comment.assert_awaited_once_with(
            git_repo="test-owner/test-repo",
            pr_number=42,
            comment="Cancelled 2 active build(s).",
        )
        mock_db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_pipeline_bot_cancel_passes_snapshot_data_to_helper():
    event_id = uuid.uuid4()
    pipeline_id_1 = uuid.uuid4()
    pipeline_id_2 = uuid.uuid4()

    webhook_event = WebhookEvent(
        id=event_id,
        payload=SAMPLE_BOT_CANCEL_PAYLOAD,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_pipeline_1 = Pipeline(
        id=pipeline_id_1,
        app_id="test-repo",
        params={"ref": "refs/pull/42/head"},
        status=PipelineStatus.RUNNING,
        build_id=100,
        provider_data={"owner": "flathub-infra", "repo": "vorarbeiter", "run_id": 999},
    )
    mock_pipeline_2 = Pipeline(
        id=pipeline_id_2,
        app_id="test-repo",
        params={"ref": "refs/pull/42/head"},
        status=PipelineStatus.PENDING,
        provider_data={},
    )

    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = [
        mock_pipeline_1,
        mock_pipeline_2,
    ]

    mock_db = AsyncMock(spec=AsyncSession)
    mock_db.execute.return_value = mock_result
    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch(
            "app.routes.webhooks.create_pr_comment", new_callable=AsyncMock
        ) as mock_comment,
        patch(
            "app.routes.webhooks.cancel_pipeline", new_callable=AsyncMock
        ) as mock_cancel_pipeline,
        patch("app.routes.webhooks.get_flat_manager_client") as mock_get_flat_manager,
        patch("app.routes.webhooks.GitHubActionsService") as MockGHActions,
    ):
        mock_get_flat_manager.return_value = AsyncMock()
        MockGHActions.return_value = AsyncMock()

        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

        assert result is None
        assert mock_cancel_pipeline.await_args_list == [
            call(
                pipeline_id_1,
                100,
                {"owner": "flathub-infra", "repo": "vorarbeiter", "run_id": 999},
                mock_get_flat_manager.return_value,
                github_actions=MockGHActions.return_value,
            ),
            call(
                pipeline_id_2,
                None,
                None,
                mock_get_flat_manager.return_value,
                github_actions=MockGHActions.return_value,
            ),
        ]
        mock_comment.assert_awaited_once_with(
            git_repo="test-owner/test-repo",
            pr_number=42,
            comment="Cancelled 2 active build(s).",
        )
        mock_db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_pipeline_bot_cancel_no_active_pipelines():
    event_id = uuid.uuid4()

    webhook_event = WebhookEvent(
        id=event_id,
        payload=SAMPLE_BOT_CANCEL_PAYLOAD,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = []

    mock_db = AsyncMock(spec=AsyncSession)
    mock_db.execute.return_value = mock_result
    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch(
            "app.routes.webhooks.create_pr_comment", new_callable=AsyncMock
        ) as mock_comment,
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

        assert result is None
        mock_comment.assert_awaited_once_with(
            git_repo="test-owner/test-repo",
            pr_number=42,
            comment="No active builds found to cancel.",
        )


@pytest.mark.asyncio
async def test_create_pipeline_bot_cancel_no_pr_url():
    event_id = uuid.uuid4()

    payload = {
        "repository": {"full_name": "test-owner/test-repo"},
        "sender": {"login": "test-actor"},
        "action": "created",
        "comment": {"body": "bot, cancel", "user": {"login": "test-actor"}},
        "issue": {
            "number": 42,
            "user": {"login": "issue-author"},
            "body": "",
        },
    }

    webhook_event = WebhookEvent(
        id=event_id,
        payload=payload,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    from app.routes.webhooks import create_pipeline

    result = await create_pipeline(webhook_event)
    assert result is None


@pytest.mark.asyncio
async def test_bot_cancel_finds_running_submission_with_resolved_app_id(
    db_session_maker,
):
    from sqlalchemy import select

    from app.routes.webhooks import create_pipeline

    running = Pipeline(
        app_id="org.example.App",
        params={"repo": "flathub/flathub", "ref": "refs/pull/42/head"},
        status=PipelineStatus.RUNNING,
    )
    other_repo = Pipeline(
        app_id="org.other.App",
        params={"repo": "flathub/org.other.App", "ref": "refs/pull/42/head"},
        status=PipelineStatus.RUNNING,
    )
    payload = {
        **SAMPLE_BOT_CANCEL_PAYLOAD,
        "repository": {"full_name": "flathub/flathub"},
    }
    event = WebhookEvent(
        id=uuid.uuid4(),
        payload=payload,
        repository="flathub/flathub",
        actor="test-actor",
    )
    async with db_session_maker() as db:
        db.add_all([running, other_repo])
        await db.commit()
        with (
            patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
            patch("app.routes.webhooks.cancel_pipeline", AsyncMock()) as cancel,
            patch("app.routes.webhooks.create_pr_comment", AsyncMock()),
            patch("app.routes.webhooks.get_flat_manager_client"),
            patch("app.routes.webhooks.GitHubActionsService"),
        ):
            assert await create_pipeline(event) is None

        statuses = {row.id: row.status for row in await db.scalars(select(Pipeline))}
    assert statuses == {
        running.id: PipelineStatus.CANCELLED,
        other_repo.id: PipelineStatus.RUNNING,
    }
    assert [c.args[0] for c in cancel.await_args_list] == [running.id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_ref, expected_pr_target_branch",
    [
        ("master", "master"),
        ("beta", "beta"),
        ("branch/feature-x", "branch/feature-x"),
    ],
)
async def test_create_pipeline_pr_stores_target_branch(
    base_ref, expected_pr_target_branch, db_session_maker
):
    event_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()

    payload = {
        "repository": {"full_name": "test-owner/test-repo"},
        "sender": {"login": "test-actor"},
        "action": "opened",
        "pull_request": {
            "number": 123,
            "state": "open",
            "head": {
                "ref": "feature-branch",
                "sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            },
            "base": {"ref": base_ref},
        },
    }

    webhook_event = WebhookEvent(
        id=event_id,
        payload=payload,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="test-repo",
        params={},
        status=PipelineStatus.PENDING,
    )

    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = mock_pipeline
    mock_pipeline_service.prepare_pipeline_for_start.return_value = mock_pipeline
    mock_pipeline_service.supersede_conflicting_test_pipelines.return_value = None
    mock_pipeline_service.should_queue_test_build.return_value = False
    mock_pipeline_service.start_pipeline.return_value = mock_pipeline

    mock_db = AsyncMock(spec=AsyncSession)
    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
        patch("app.routes.webhooks.BuildPipeline", return_value=mock_pipeline_service),
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.pipelines.build.get_db", mock_get_db),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()),
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()),
    ):
        from app.routes.webhooks import create_pipeline

        await create_pipeline(webhook_event)

        _, kwargs = mock_pipeline_service.create_pipeline.call_args
        assert kwargs["params"].get("pr_target_branch") == expected_pr_target_branch


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_ref, expected_pr_target_branch",
    [
        ("master", "master"),
        ("beta", "beta"),
    ],
)
async def test_create_pipeline_bot_build_stores_target_branch(
    base_ref, expected_pr_target_branch, db_session_maker
):
    event_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()

    comment_payload = {
        "repository": {"full_name": "test-owner/test-repo"},
        "sender": {"login": "test-actor"},
        "action": "created",
        "comment": {"body": "bot, build", "user": {"login": "test-user"}},
        "issue": {
            "number": 42,
            "body": "",
            "pull_request": {
                "url": "https://api.github.com/repos/test-owner/test-repo/pulls/42"
            },
            "user": {"login": "test-user"},
        },
    }

    webhook_event = WebhookEvent(
        id=event_id,
        payload=comment_payload,
        repository="test-owner/test-repo",
        actor="test-actor",
    )

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="test-repo",
        params={},
        status=PipelineStatus.PENDING,
    )

    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = mock_pipeline
    mock_pipeline_service.prepare_pipeline_for_start.return_value = mock_pipeline
    mock_pipeline_service.supersede_conflicting_test_pipelines.return_value = None
    mock_pipeline_service.should_queue_test_build.return_value = False
    mock_pipeline_service.start_pipeline.return_value = mock_pipeline

    mock_db = AsyncMock(spec=AsyncSession)
    mock_get_db = create_mock_get_db(mock_db)

    pr_data = {
        "head": {"sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        "state": "open",
        "base": {"ref": base_ref},
    }

    with (
        patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
        patch("app.routes.webhooks.BuildPipeline", return_value=mock_pipeline_service),
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.pipelines.build.get_db", mock_get_db),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()),
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()),
    ):
        mock_httpx = MockHttpxClient()
        mock_response = mock_httpx.set_response("request")
        mock_response.json.return_value = pr_data

        with mock_httpx.patch():
            from app.routes.webhooks import create_pipeline

            await create_pipeline(webhook_event)

        _, kwargs = mock_pipeline_service.create_pipeline.call_args
        assert kwargs["params"].get("pr_target_branch") == expected_pr_target_branch


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "repo,files,expected",
    [
        (
            "flathub/com.example.bar",
            [
                {
                    "filename": "com.example.bar.yml",
                    "patch": (
                        "@@ -1,6 +1,6 @@\n"
                        " app-id: com.example.bar\n"
                        " runtime: org.kde.Platform\n"
                        "-runtime-version: '6.9'\n"
                        "+runtime-version: '6.10'\n"
                        " sdk: org.kde.Sdk\n"
                    ),
                }
            ],
            True,
        ),
        (
            "flathub/com.example.bar",
            [
                {
                    "filename": "com.example.bar.json",
                    "patch": (
                        "@@ -1,7 +1,7 @@\n"
                        " {\n"
                        '     "id": "com.example.bar",\n'
                        '     "runtime": "org.kde.Platform",\n'
                        '-    "runtime-version": "6.9",\n'
                        '+    "runtime-version": "6.10",\n'
                        '     "sdk": "org.kde.Sdk",\n'
                    ),
                }
            ],
            True,
        ),
        (
            "flathub/com.example.bar",
            [
                {
                    "filename": "com.example.bar.yml",
                    "patch": (
                        "@@ -1,3 +1,3 @@\n"
                        " app-id: com.example.bar\n"
                        "-appstream-compose: true\n"
                        "+appstream-compose: false\n"
                    ),
                }
            ],
            False,
        ),
        (
            "flathub/com.example.bar",
            [
                {
                    "filename": "foobarbaz.yml",
                    "patch": ("-runtime-version: '6.9'\n+runtime-version: '6.10'\n"),
                }
            ],
            False,
        ),
    ],
)
async def test_is_runtime_update_pr(repo, files, expected):
    from app.routes.webhooks import is_runtime_update_pr

    payload = {
        "repository": {"full_name": repo},
        "pull_request": {"number": 123},
    }

    with patch(
        "app.routes.webhooks.get_pr_files",
        AsyncMock(return_value=files),
    ):
        result = await is_runtime_update_pr(payload)
        assert result == expected


@pytest.mark.asyncio
async def test_create_pipeline_labels_runtime_update_pr(db_session_maker):
    event_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()

    payload = {
        "repository": {"full_name": "flathub/com.example.bar"},
        "sender": {"login": "test-actor"},
        "action": "opened",
        "pull_request": {
            "number": 123,
            "state": "open",
            "head": {
                "ref": "feature-branch",
                "sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            },
            "base": {"ref": "master"},
        },
    }

    webhook_event = WebhookEvent(
        id=event_id,
        payload=payload,
        repository="flathub/com.example.bar",
        actor="test-actor",
    )

    mock_pipeline = Pipeline(
        id=pipeline_id,
        app_id="com.example.bar",
        params={},
        status=PipelineStatus.PENDING,
    )

    mock_pipeline_service = AsyncMock()
    mock_pipeline_service.create_pipeline.return_value = mock_pipeline
    mock_pipeline_service.prepare_pipeline_for_start.return_value = mock_pipeline
    mock_pipeline_service.supersede_conflicting_test_pipelines.return_value = None
    mock_pipeline_service.should_queue_test_build.return_value = False
    mock_pipeline_service.start_pipeline.return_value = mock_pipeline

    mock_db = AsyncMock(spec=AsyncSession)
    mock_get_db = create_mock_get_db(mock_db)

    with (
        patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
        patch("app.routes.webhooks.BuildPipeline", return_value=mock_pipeline_service),
        patch("app.routes.webhooks.get_db", mock_get_db),
        patch("app.pipelines.build.get_db", mock_get_db),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()),
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()),
        patch("app.routes.webhooks.is_runtime_update_pr", AsyncMock(return_value=True)),
        patch("app.routes.webhooks.set_pr_labels", AsyncMock()) as mock_set_labels,
    ):
        from app.routes.webhooks import create_pipeline

        result = await create_pipeline(webhook_event)

    assert result == pipeline_id
    mock_set_labels.assert_awaited_once_with(
        git_repo="flathub/com.example.bar",
        pr_number=123,
        labels=["runtime"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("before", "after", "commit_ids"),
    [
        ("1" * 40, "2" * 40, ["2" * 40]),
        ("3" * 40, "4" * 40, ["5" * 40, "4" * 40]),
        ("5" * 40, "6" * 40, ["6" * 40]),
    ],
)
async def test_create_pipeline_push_persists_baseline(before, after, commit_ids):
    from app.routes.webhooks import create_pipeline

    event = WebhookEvent(
        id=uuid.uuid4(),
        payload={
            "ref": "refs/heads/master",
            "before": before,
            "after": after,
            "commits": [{"id": commit_id} for commit_id in commit_ids],
        },
        repository="test-owner/test-repo",
        actor="test-actor",
    )
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="test-repo",
        params={},
        status=PipelineStatus.PENDING,
    )
    service = AsyncMock()
    service.create_pipeline.return_value = pipeline
    service.prepare_pipeline_for_start.return_value = pipeline
    service.supersede_conflicting_test_pipelines.return_value = None
    service.should_queue_test_build.return_value = False
    service.start_pipeline.return_value = pipeline
    db = AsyncMock(spec=AsyncSession)

    with (
        patch("app.routes.webhooks.BuildPipeline", return_value=service),
        patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
        patch("app.pipelines.build.get_db", create_mock_get_db(db)),
        patch(
            "app.routes.webhooks.is_eol_only_push",
            AsyncMock(return_value=(False, None)),
        ),
    ):
        await create_pipeline(event)

    params = service.create_pipeline.call_args.kwargs["params"]
    assert params["sha"] == after
    assert params["base_sha"] == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ref",
    [
        "refs/heads/master",
        "refs/heads/beta",
        "refs/heads/branch/feature-x",
    ],
)
async def test_create_pipeline_initial_push_without_baseline(ref):
    from app.routes.webhooks import create_pipeline

    after = "A" * 40
    event = WebhookEvent(
        id=uuid.uuid4(),
        payload={
            "ref": ref,
            "before": "0" * 40,
            "after": after,
            "commits": [{"id": after}],
        },
        repository="test-owner/test-repo",
        actor="test-actor",
    )
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="test-repo",
        params={},
        status=PipelineStatus.PENDING,
    )
    service = AsyncMock()
    service.create_pipeline.return_value = pipeline
    service.prepare_pipeline_for_start.return_value = pipeline
    service.supersede_conflicting_test_pipelines.return_value = None
    service.should_queue_test_build.return_value = False
    service.start_pipeline.return_value = pipeline
    db = AsyncMock(spec=AsyncSession)

    with (
        patch("app.routes.webhooks.BuildPipeline", return_value=service),
        patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
        patch("app.pipelines.build.get_db", create_mock_get_db(db)),
        patch(
            "app.routes.webhooks.is_eol_only_push",
            AsyncMock(return_value=(False, None)),
        ),
    ):
        result = await create_pipeline(event)

    assert result == pipeline.id
    params = service.create_pipeline.call_args.kwargs["params"]
    assert params == {
        "repo": "test-owner/test-repo",
        "ref": ref,
        "push": "true",
        "sha": "a" * 40,
    }
    service.prepare_pipeline_for_start.assert_awaited_once_with(pipeline.id)
    service.start_pipeline.assert_awaited_once_with(pipeline_id=pipeline.id)


@pytest.mark.asyncio
async def test_create_pipeline_push_ignores_branch_lifecycle():
    from app.routes.webhooks import create_pipeline

    event = WebhookEvent(
        id=uuid.uuid4(),
        payload={
            "ref": "refs/heads/master",
            "before": "1" * 40,
            "after": "0" * 40,
            "commits": [],
        },
        repository="test-owner/test-repo",
        actor="test-actor",
    )
    service = AsyncMock()
    with patch("app.routes.webhooks.BuildPipeline", return_value=service):
        assert await create_pipeline(event) is None

    service.create_pipeline.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["opened", "synchronize"])
async def test_create_pipeline_pr_persists_base_sha(action, db_session_maker):
    from app.routes.webhooks import create_pipeline

    head_sha = "1" * 40 if action == "opened" else "2" * 40
    event = WebhookEvent(
        id=uuid.uuid4(),
        payload={
            "action": action,
            "pull_request": {
                "number": 123,
                "state": "open",
                "head": {"sha": head_sha},
                "base": {
                    "sha": "5" * 40,
                    "ref": "master",
                },
            },
        },
        repository="test-owner/test-repo",
        actor="test-actor",
    )
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="test-repo",
        params={},
        status=PipelineStatus.PENDING,
    )
    service = AsyncMock()
    service.create_pipeline.return_value = pipeline
    service.prepare_pipeline_for_start.return_value = pipeline
    service.supersede_conflicting_test_pipelines.return_value = None
    service.should_queue_test_build.return_value = False
    service.start_pipeline.return_value = pipeline
    db = AsyncMock(spec=AsyncSession)

    with (
        patch("app.routes.webhooks.BuildPipeline", return_value=service),
        patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
        patch("app.pipelines.build.get_db", create_mock_get_db(db)),
        patch(
            "app.routes.webhooks.is_runtime_update_pr",
            AsyncMock(return_value=False),
        ),
    ):
        await create_pipeline(event)

    params = service.create_pipeline.call_args.kwargs["params"]
    assert params["sha"] == head_sha
    assert params["base_sha"] == "5" * 40
    assert params["pr_target_branch"] == "master"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("candidate_baselines", "expected"),
    [
        (["b" * 40, "b" * 40], "b" * 40),
        (["b" * 40, "c" * 40], None),
        ([None], None),
        ([], None),
    ],
)
async def test_find_retry_base_sha_candidate_sets(
    db_session_maker, candidate_baselines, expected
):
    from app.routes.webhooks import find_retry_base_sha

    app_id = "test-app"
    repo = "flathub/test-app"
    ref = "refs/heads/master"
    sha = "a" * 40

    async with db_session_maker() as db:
        for baseline in candidate_baselines:
            params = {"repo": repo, "ref": ref, "sha": sha}
            if baseline is not None:
                params["base_sha"] = baseline
            db.add(
                Pipeline(
                    id=uuid.uuid4(),
                    app_id=app_id,
                    params=params,
                    status=PipelineStatus.FAILED,
                )
            )
        await db.commit()

        with patch("app.routes.webhooks.get_db", create_mock_get_db(db)):
            result = await find_retry_base_sha(app_id, repo, ref, sha)

    assert result == expected


@pytest.fixture
def pr_lifecycle_event():
    def make(action: str, draft: bool | None) -> WebhookEvent:
        pull_request = {**SAMPLE_GITHUB_PAYLOAD["pull_request"]}
        if draft is not None:
            pull_request["draft"] = draft
        return WebhookEvent(
            id=uuid.uuid4(),
            repository="test-owner/test-repo",
            actor="test-actor",
            payload={
                **SAMPLE_GITHUB_PAYLOAD,
                "action": action,
                "pull_request": pull_request,
            },
        )

    return make


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,started,covered",
    [
        (PipelineStatus.PENDING, False, True),
        (PipelineStatus.RUNNING, True, True),
        (PipelineStatus.FAILED, True, True),
        (PipelineStatus.SUCCEEDED, True, True),
        (PipelineStatus.CANCELLED, True, True),
        (PipelineStatus.SUPERSEDED, True, True),
        (PipelineStatus.CANCELLED, False, False),
        (PipelineStatus.SUPERSEDED, False, False),
    ],
)
async def test_ready_head_history(
    db_session_maker, pr_lifecycle_event, status, started, covered
):
    from app.routes.webhooks import create_pipeline

    event = pr_lifecycle_event("ready_for_review", False)
    previous = Pipeline(
        app_id="test-repo",
        status=status,
        params={"repo": event.repository, "ref": "refs/pull/123/head", "sha": "a" * 40},
        started_at=datetime.now(UTC) if started else None,
        provider_data={},
    )
    async with db_session_maker() as db:
        db.add(previous)
        await db.commit()
    with (
        patch(
            "app.pipelines.build.get_app_p90_build_time", AsyncMock(return_value=None)
        ),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()),
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()),
        patch(
            "app.pipelines.build.BuildPipeline.should_queue_test_build",
            AsyncMock(return_value=True),
        ),
    ):
        pipeline_id = await create_pipeline(event)
    assert (pipeline_id is None) == covered
    if pipeline_id is not None:
        async with db_session_maker() as db:
            pipeline = await db.get(Pipeline, pipeline_id)
            assert pipeline.params["action"] == "ready_for_review"
            assert pipeline.status == PipelineStatus.PENDING


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action", ["opened", "synchronize", "reopened", "converted_to_draft"]
)
async def test_draft_event_cancels_pending_and_skips_dispatch(
    db_session_maker, pr_lifecycle_event, action
):
    from app.routes.webhooks import create_pipeline

    event = pr_lifecycle_event(action, True if action != "converted_to_draft" else None)
    pending = Pipeline(
        app_id="test-repo",
        status=PipelineStatus.PENDING,
        params={
            "repo": event.repository,
            "ref": "refs/pull/123/head",
            "action": "opened",
        },
        provider_data={},
    )
    async with db_session_maker() as db:
        db.add(pending)
        await db.commit()
    with patch("app.routes.webhooks.ensure_draft_pr_comment", AsyncMock()) as comment:
        assert await create_pipeline(event) is None
    comment.assert_awaited_once_with(event.repository, 123)
    async with db_session_maker() as db:
        current = await db.get(Pipeline, pending.id)
        assert current.status == PipelineStatus.CANCELLED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "repo,actor,base",
    [
        ("flathub/org.chromium.Chromium", "test-actor", "unsupported"),
        ("flathub/org.test.App", "test-actor", "unsupported"),
        ("flathub/org.test.App", "dependabot[bot]", "unsupported"),
    ],
)
async def test_draft_conversion_bypasses_build_filters(
    db_session_maker, repo, actor, base
):

    from app.routes import webhooks

    payload = {
        **SAMPLE_GITHUB_PAYLOAD,
        "action": "converted_to_draft",
        "repository": {"full_name": repo},
        "sender": {"login": actor},
        "pull_request": {
            **SAMPLE_GITHUB_PAYLOAD["pull_request"],
            "base": {"ref": base},
        },
    }
    pending = Pipeline(
        app_id=repo.split("/")[-1],
        status=PipelineStatus.PENDING,
        params={
            "repo": repo,
            "ref": "refs/pull/123/head",
            "action": "ready_for_review",
        },
        provider_data={},
    )
    async with db_session_maker() as db:
        db.add(pending)
        await db.commit()
    with (
        patch.object(settings, "ff_disable_test_builds", True),
        patch.object(webhooks, "ensure_draft_pr_comment", AsyncMock()) as comment,
    ):
        await process_github_webhook(uuid.uuid4(), None, payload)
    comment.assert_awaited_once_with(repo, 123)
    async with db_session_maker() as db:
        current = await db.get(Pipeline, pending.id)
        assert current.status == PipelineStatus.CANCELLED


@pytest.mark.asyncio
async def test_draft_comment_retries_after_failed_lookup(db_session_maker):
    from app.routes.webhooks import ensure_draft_pr_comment

    comments = []
    client = MagicMock()
    fail_lookup = True

    async def request(method, url, **kwargs):
        if method == "get":
            if not comments and fail_lookup:
                return None
            response = MagicMock()
            response.json.return_value = [{"body": body} for body in comments]
            return response
        comments.append(kwargs["json"]["body"])
        return MagicMock()

    client.request = AsyncMock(side_effect=request)
    with patch("app.utils.github.get_github_client", return_value=client):
        await ensure_draft_pr_comment("flathub/test", 23)
        assert comments == []
        fail_lookup = False
        await ensure_draft_pr_comment("flathub/test", 23)
        await ensure_draft_pr_comment("flathub/test", 23)
    assert len(comments) == 1


@pytest.mark.asyncio
async def test_cancelled_queue_has_no_pending_status_or_comment(
    db_session_maker, pr_lifecycle_event
):
    from sqlalchemy import select

    from app.routes.webhooks import create_pipeline

    event = pr_lifecycle_event("converted_to_draft", True)
    queued = Pipeline(
        app_id="test-repo",
        params={
            "repo": event.repository,
            "ref": "refs/pull/123/head",
            "pr_number": "123",
            "action": "opened",
            "sha": "a" * 40,
            "start_after": 1,
        },
        flat_manager_repo="test",
    )
    async with db_session_maker() as db:
        db.add(queued)
        await db.commit()
        queued_id = queued.id
        with (
            patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
            patch("app.pipelines.build.get_db", create_mock_get_db(db)),
            patch("app.routes.webhooks.ensure_draft_pr_comment", AsyncMock()),
            patch("app.routes.webhooks.update_commit_status", AsyncMock()) as status,
            patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as comment,
        ):
            assert await create_pipeline(event) is None

        cancelled = await db.scalar(select(Pipeline).where(Pipeline.id == queued_id))
        assert cancelled is not None
        assert cancelled.status is PipelineStatus.CANCELLED
    status.assert_not_awaited()
    comment.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "actor,app_id,paused",
    [
        ("contributor", "org.example.App", True),
        ("flathubbot", "org.example.App", False),
        ("contributor", "org.chromium.Chromium", False),
    ],
)
async def test_pr_penalty_gate(actor, app_id, paused):
    from app.routes.webhooks import create_pipeline
    from app.services.test_build_penalty import BUILDING_LOCALLY_URL

    repo = f"flathub/{app_id}"
    event = WebhookEvent(
        id=uuid.uuid4(),
        repository=repo,
        actor=actor,
        payload={
            "action": "synchronize",
            "pull_request": {
                "number": 42,
                "head": {"sha": "a" * 40},
                "base": {"ref": "master"},
            },
        },
    )
    pipeline = Pipeline(
        id=uuid.uuid4(), app_id=app_id, params={}, status=PipelineStatus.PENDING
    )
    service = AsyncMock()
    service.create_pipeline.return_value = pipeline
    service.prepare_pipeline_for_start.return_value = pipeline
    service.start_pipeline.return_value = pipeline
    service.should_queue_test_build.return_value = False
    until = datetime(2026, 9, 26, 13, 0, tzinfo=UTC)
    with (
        patch(
            "app.routes.webhooks.get_penalty_until", AsyncMock(return_value=until)
        ) as penalty,
        patch("app.routes.webhooks.BuildPipeline", return_value=service),
        patch("app.routes.webhooks.update_commit_status", AsyncMock()) as status,
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as comment,
    ):
        result = await create_pipeline(event)

    if paused:
        assert result is None
        service.create_pipeline.assert_not_awaited()
        status.assert_awaited_once_with(
            sha="a" * 40,
            state="error",
            git_repo=repo,
            description="Test builds paused until 13:00 UTC after 3 failed builds",
            target_url=BUILDING_LOCALLY_URL,
        )
        comment.assert_not_awaited()
        penalty.assert_awaited_once_with(repo, "42")
    else:
        assert result == pipeline.id
        service.create_pipeline.assert_awaited_once()
        penalty.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("collaborator", [False, True])
async def test_comment_penalty_gate(collaborator, db_session_maker):
    from app.routes.webhooks import create_pipeline
    from app.services.test_build_penalty import BUILDING_LOCALLY_URL

    event = WebhookEvent(
        id=uuid.uuid4(),
        repository="flathub/org.example.App",
        actor="contributor",
        payload={
            "comment": {"body": "bot, build", "user": {"login": "contributor"}},
            "issue": {
                "number": 42,
                "pull_request": {"url": "https://api.github.com/pulls/42"},
            },
        },
    )
    response = MagicMock()
    response.json.return_value = {
        "state": "open",
        "head": {"sha": "a" * 40},
        "base": {"ref": "master"},
    }
    github = AsyncMock()
    github.request.return_value = response
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="org.example.App",
        params={},
        status=PipelineStatus.PENDING,
    )
    service = AsyncMock()
    service.create_pipeline.return_value = pipeline
    service.prepare_pipeline_for_start.return_value = pipeline
    service.start_pipeline.return_value = pipeline
    service.should_queue_test_build.return_value = False
    async with db_session_maker() as db:
        with (
            patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
            patch("app.routes.webhooks.get_github_client", return_value=github),
            patch(
                "app.routes.webhooks.get_penalty_until",
                AsyncMock(return_value=datetime(2026, 9, 26, 13, 0, tzinfo=UTC)),
            ),
            patch(
                "app.routes.webhooks.validate_retry_permissions",
                AsyncMock(return_value=collaborator),
            ) as permissions,
            patch("app.routes.webhooks.BuildPipeline", return_value=service),
            patch("app.routes.webhooks.update_commit_status", AsyncMock()),
            patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as comment,
        ):
            result = await create_pipeline(event)

    permissions.assert_awaited_once_with(event.repository, "contributor")
    if collaborator:
        assert result == pipeline.id
        service.create_pipeline.assert_awaited_once()
    else:
        assert result is None
        service.create_pipeline.assert_not_awaited()
        assert comment.await_args is not None
        assert BUILDING_LOCALLY_URL in comment.await_args.kwargs["comment"]


@pytest.mark.asyncio
async def test_paused_pr_event_reads_failed_builds_from_database(db_session_maker):
    from datetime import timedelta

    from app.routes.webhooks import create_pipeline
    from app.services.test_build_penalty import BUILDING_LOCALLY_URL

    repo = "flathub/org.example.App"
    now = datetime.now(UTC)
    async with db_session_maker() as db:
        for index in range(3):
            db.add(
                Pipeline(
                    app_id="org.example.App",
                    params={"repo": repo, "pr_number": "42"},
                    flat_manager_repo="test",
                    status=PipelineStatus.FAILED,
                    created_at=now + timedelta(seconds=index),
                    finished_at=now,
                )
            )
        await db.commit()

    event = WebhookEvent(
        id=uuid.uuid4(),
        repository=repo,
        actor="contributor",
        payload={
            "action": "synchronize",
            "pull_request": {
                "number": 42,
                "head": {"sha": "a" * 40},
                "base": {"ref": "master"},
            },
        },
    )
    with (
        patch("app.routes.webhooks.cancel_automatic_pending_pr_builds", AsyncMock()),
        patch("app.routes.webhooks.BuildPipeline") as service,
        patch("app.routes.webhooks.update_commit_status", AsyncMock()) as status,
        patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as comment,
    ):
        assert await create_pipeline(event) is None

    service.assert_not_called()
    comment.assert_not_awaited()
    assert status.await_args is not None
    assert status.await_args.kwargs["state"] == "error"
    assert status.await_args.kwargs["target_url"] == BUILDING_LOCALLY_URL


@pytest.mark.asyncio
async def test_paused_pr_still_skips_build_when_commit_status_fails():
    from app.routes.webhooks import create_pipeline

    event = WebhookEvent(
        id=uuid.uuid4(),
        repository="flathub/org.example.App",
        actor="contributor",
        payload={
            "action": "synchronize",
            "pull_request": {
                "number": 42,
                "head": {"sha": "a" * 40},
                "base": {"ref": "master"},
            },
        },
    )
    with (
        patch("app.routes.webhooks.cancel_automatic_pending_pr_builds", AsyncMock()),
        patch(
            "app.routes.webhooks.get_penalty_until",
            AsyncMock(return_value=datetime.now(UTC)),
        ),
        patch("app.routes.webhooks.BuildPipeline"),
        patch(
            "app.routes.webhooks.update_commit_status",
            AsyncMock(side_effect=RuntimeError("GitHub unavailable")),
        ) as status,
    ):
        assert await create_pipeline(event) is None

    status.assert_awaited_once()


@pytest.mark.asyncio
async def test_explicit_pr_refresh_updates_persisted_request(db_session_maker):
    from sqlalchemy import select

    from app.routes.webhooks import refresh_pending_explicit_pr_build

    repo = "test-owner/test-repo"
    original_event = WebhookEvent(
        id=uuid.uuid4(),
        repository=repo,
        actor="maintainer",
        payload={"comment": {"body": "bot, build"}},
    )
    pipeline = Pipeline(
        app_id="test-repo",
        params={
            "repo": repo,
            "ref": "refs/pull/42/head",
            "pr_number": "42",
            "sha": "a" * 40,
            "base_sha": "b" * 40,
            "pr_target_branch": "master",
            "explicit_pr_build": True,
            "use_spot": False,
            "start_after": 1,
        },
        flat_manager_repo="test",
        actor=original_event.actor,
    )
    push_event = WebhookEvent(
        id=uuid.uuid4(),
        repository=repo,
        actor="dependabot[bot]",
        payload={
            "action": "synchronize",
            "pull_request": {
                "number": 42,
                "state": "open",
                "draft": True,
                "head": {"sha": "c" * 40},
                "base": {"sha": "d" * 40, "ref": "beta"},
            },
        },
    )

    async with db_session_maker() as db:
        db.add(pipeline)
        await db.commit()
        pipeline_id = pipeline.id

        with (
            patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
            patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
            patch("app.routes.webhooks.update_commit_status", AsyncMock()) as status,
            patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as comment,
        ):
            result = await refresh_pending_explicit_pr_build(push_event)

        assert result == pipeline_id
        refreshed = await db.scalar(select(Pipeline).where(Pipeline.id == pipeline_id))
        assert refreshed is not None
        assert refreshed.status is PipelineStatus.PENDING
        assert refreshed.actor == "maintainer"
        assert refreshed.params["sha"] == "c" * 40
        assert refreshed.params["base_sha"] == "d" * 40
        assert refreshed.params["pr_target_branch"] == "beta"
        assert refreshed.params["explicit_pr_build"] is True
        assert refreshed.params["use_spot"] is False
        assert refreshed.params["start_after"] > 0
        assert "action" not in refreshed.params
        status.assert_awaited_once()
        assert status.await_args is not None
        assert status.await_args.kwargs["sha"] == "c" * 40
        comment.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pull_request", "disabled"),
    [
        (
            {"state": "closed", "head": {"sha": "c" * 40}, "base": {"ref": "master"}},
            False,
        ),
        (
            {"state": "open", "head": {"sha": "invalid"}, "base": {"ref": "master"}},
            False,
        ),
        ({"state": "open", "head": {"sha": "c" * 40}, "base": {"ref": ""}}, False),
        (
            {
                "state": "open",
                "head": {"sha": "a" * 40},
                "base": {"sha": "a" * 40, "ref": "master"},
            },
            False,
        ),
        (
            {
                "state": "open",
                "head": {"sha": "c" * 40},
                "base": {"ref": 42},
            },
            False,
        ),
        ({"state": "open", "head": {"sha": "c" * 40}, "base": {"ref": "master"}}, True),
    ],
)
async def test_explicit_pr_refresh_rejects_stale_request(
    db_session_maker, pull_request, disabled
):
    from sqlalchemy import select

    from app.routes.webhooks import refresh_pending_explicit_pr_build

    repo = "test-owner/test-repo"
    original_event = WebhookEvent(
        id=uuid.uuid4(),
        repository=repo,
        actor="maintainer",
        payload={"comment": {"body": "bot, build"}},
    )
    pipeline = Pipeline(
        app_id="test-repo",
        params={
            "repo": repo,
            "ref": "refs/pull/42/head",
            "pr_number": "42",
            "sha": "a" * 40,
            "base_sha": "b" * 40,
            "pr_target_branch": "master",
            "explicit_pr_build": True,
            "use_spot": False,
            "start_after": 1,
        },
        flat_manager_repo="test",
        actor=original_event.actor,
    )
    event = WebhookEvent(
        id=uuid.uuid4(),
        repository=repo,
        actor="contributor",
        payload={
            "action": "synchronize",
            "pull_request": {"number": 42, **pull_request},
        },
    )

    async with db_session_maker() as db:
        db.add(pipeline)
        await db.commit()
        pipeline_id = pipeline.id
        with (
            patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
            patch("app.routes.webhooks.settings.ff_disable_test_builds", disabled),
            patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as comment,
            patch("app.routes.webhooks.update_commit_status", AsyncMock()) as status,
        ):
            assert await refresh_pending_explicit_pr_build(event) == pipeline_id

        cancelled = await db.scalar(select(Pipeline).where(Pipeline.id == pipeline_id))
        assert cancelled is not None
        assert cancelled.status is PipelineStatus.CANCELLED
        assert cancelled.params["sha"] == "a" * 40
        assert cancelled.finished_at is not None
        status.assert_not_awaited()
        if disabled:
            comment.assert_awaited_once()
            assert comment.await_args is not None
            assert "disabled" in comment.await_args.kwargs["comment"].lower()
        else:
            comment.assert_not_awaited()


@pytest.mark.asyncio
async def test_automatic_pr_request_persists_debounced_pending_pipeline(
    db_session_maker,
):
    from sqlalchemy import select

    from app.routes.webhooks import create_pipeline

    repo = "test-owner/test-repo"
    event = WebhookEvent(
        id=uuid.uuid4(),
        repository=repo,
        actor="test-actor",
        payload={
            "action": "opened",
            "pull_request": {
                "number": 123,
                "state": "open",
                "head": {"sha": "a" * 40},
                "base": {"sha": "b" * 40, "ref": "master"},
            },
        },
    )

    async with db_session_maker() as db:
        with (
            patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
            patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
            patch("app.pipelines.build.get_db", create_mock_get_db(db)),
            patch(
                "app.pipelines.build.get_app_p90_build_time",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.routes.webhooks.is_runtime_update_pr",
                AsyncMock(return_value=False),
            ),
            patch("app.routes.webhooks.update_commit_status", AsyncMock()) as status,
            patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as comment,
            patch(
                "app.pipelines.build.get_flat_manager_client",
                return_value=AsyncMock(),
            ),
            patch(
                "app.pipelines.build.github_actions_service",
                AsyncMock(),
            ) as provider,
        ):
            pipeline_id = await create_pipeline(event)

        assert pipeline_id is not None
        pipeline = await db.scalar(select(Pipeline).where(Pipeline.id == pipeline_id))
        assert pipeline is not None
        assert pipeline.status is PipelineStatus.PENDING
        assert pipeline.actor == event.actor
        assert pipeline.params["sha"] == "a" * 40
        assert pipeline.params["start_after"] > 0
        assert "explicit_pr_build" not in pipeline.params
        status.assert_awaited_once()
        assert status.await_args is not None
        assert status.await_args.kwargs["state"] == "pending"
        assert status.await_args.kwargs["description"] == "Build enqueued"
        comment.assert_awaited_once()
        assert comment.await_args is not None
        assert comment.await_args.kwargs["comment"] == "🚧 Test build enqueued."
        provider.dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_filtered_synchronize_cancels_pending_automatic_request(db_session_maker):
    repo = "test-owner/test-repo"
    payload = {
        "repository": {"full_name": repo},
        "sender": {"login": "test-actor"},
        "action": "synchronize",
        "pull_request": {
            "number": 42,
            "state": "open",
            "head": {"sha": "c" * 40},
            "base": {"ref": "master"},
        },
    }
    pipeline = Pipeline(
        app_id="test-repo",
        status=PipelineStatus.PENDING,
        triggered_by=PipelineTrigger.WEBHOOK,
        params={
            "repo": repo,
            "ref": "refs/pull/42/head",
            "pr_number": "42",
            "action": "opened",
            "sha": "a" * 40,
            "start_after": 1,
        },
        flat_manager_repo="test",
    )

    async with db_session_maker() as db:
        db.add(pipeline)
        await db.commit()
        pipeline_id = pipeline.id

        with (
            patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
            patch("app.pipelines.build.get_db", create_mock_get_db(db)),
            patch(
                "app.routes.webhooks.is_inactive_repository",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.routes.webhooks.is_eol_only_pr",
                AsyncMock(return_value=(False, None)),
            ),
        ):
            response = await process_github_webhook(uuid.uuid4(), None, payload)

        assert (
            response["message"]
            == "Pull request webhook received but ignored due to inactivity."
        )
        stored = await db.get(Pipeline, pipeline_id)
        assert stored is not None
        assert stored.status is PipelineStatus.CANCELLED
        assert stored.params["sha"] == "a" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repo", "actor", "draft", "inactive", "large_app"),
    [
        ("test-owner/test-repo", "dependabot[bot]", True, False, False),
        ("test-owner/test-repo", "dependabot[bot]", False, False, False),
        ("flathub/shared-modules", "contributor", False, False, False),
        ("test-owner/large-app", "contributor", False, False, True),
        ("test-owner/inactive-app", "contributor", False, True, False),
    ],
)
async def test_synchronize_refreshes_explicit_request_before_filters(
    db_session_maker, repo, actor, draft, inactive, large_app
):
    original_event = WebhookEvent(
        id=uuid.uuid4(),
        repository=repo,
        actor="maintainer",
        payload={"comment": {"body": "bot, build"}},
    )
    pipeline = Pipeline(
        app_id=repo.split("/")[-1],
        params={
            "repo": repo,
            "ref": "refs/pull/42/head",
            "pr_number": "42",
            "sha": "a" * 40,
            "base_sha": "b" * 40,
            "pr_target_branch": "master",
            "explicit_pr_build": True,
            "use_spot": False,
            "start_after": 1,
        },
        flat_manager_repo="test",
        actor=original_event.actor,
    )
    payload = {
        "repository": {"full_name": repo},
        "sender": {"login": actor},
        "action": "synchronize",
        "pull_request": {
            "number": 42,
            "state": "open",
            "draft": draft,
            "head": {"sha": "c" * 40},
            "base": {"sha": "d" * 40, "ref": "beta"},
        },
    }

    async with db_session_maker() as db:
        db.add(pipeline)
        await db.commit()
        pipeline_id = pipeline.id

        with (
            patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
            patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
            patch(
                "app.routes.webhooks.is_inactive_repository",
                AsyncMock(return_value=inactive),
            ),
            patch("app.routes.webhooks.app_build_types", {"large-app": "medium"}),
            patch(
                "app.routes.webhooks.is_eol_only_pr",
                AsyncMock(return_value=(False, None)),
            ),
            patch("app.routes.webhooks.update_commit_status", AsyncMock()) as status,
            patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as comment,
        ):
            response = await process_github_webhook(uuid.uuid4(), None, payload)

        assert response["message"] == "Webhook received"
        assert response["pipeline_id"] == str(pipeline_id)
        refreshed = await db.get(Pipeline, pipeline_id)
        assert refreshed is not None
        assert refreshed.status is PipelineStatus.PENDING
        assert refreshed.params["sha"] == "c" * 40
        assert refreshed.params["base_sha"] == "d" * 40
        assert refreshed.params["pr_target_branch"] == "beta"
        assert refreshed.params["explicit_pr_build"] is True
        assert refreshed.params["use_spot"] is False
        assert refreshed.actor == "maintainer"
        status.assert_awaited_once()
        comment.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("large_app", "previous_params", "expected_spot"),
    [
        (False, None, True),
        (True, None, False),
        (False, {"infra_cancelled": True}, False),
        (False, {}, True),
    ],
)
async def test_explicit_bot_build_persists_debounced_pipeline(
    db_session_maker, large_app, previous_params, expected_spot
):
    from sqlalchemy import select

    from app.routes.webhooks import create_pipeline

    repo = "test-owner/test-repo"
    event = WebhookEvent(
        id=uuid.uuid4(),
        repository=repo,
        actor="test-actor",
        payload={
            "comment": {"body": "bot, build", "user": {"login": "maintainer"}},
            "issue": {
                "number": 42,
                "pull_request": {
                    "url": f"https://api.github.com/repos/{repo}/pulls/42"
                },
            },
        },
    )
    github = AsyncMock()
    response = MagicMock()
    response.json.return_value = {
        "state": "open",
        "head": {"sha": "a" * 40},
        "base": {"sha": "b" * 40, "ref": "master"},
    }
    github.request.return_value = response

    async with db_session_maker() as db:
        if previous_params is not None:
            db.add(
                Pipeline(
                    app_id="test-repo",
                    status=PipelineStatus.CANCELLED,
                    params={
                        "repo": repo,
                        "ref": "refs/pull/42/head",
                        **previous_params,
                    },
                    flat_manager_repo="test",
                )
            )
        await db.commit()
        with (
            patch(
                "app.routes.webhooks.app_build_types",
                {"test-repo": "large"} if large_app else {},
            ),
            patch("app.routes.webhooks.settings.ff_disable_test_builds", False),
            patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
            patch("app.pipelines.build.get_db", create_mock_get_db(db)),
            patch(
                "app.pipelines.build.get_app_p90_build_time",
                AsyncMock(return_value=None),
            ),
            patch("app.routes.webhooks.get_github_client", return_value=github),
            patch("app.routes.webhooks.update_commit_status", AsyncMock()) as status,
            patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as comment,
            patch(
                "app.pipelines.build.get_flat_manager_client",
                return_value=AsyncMock(),
            ),
            patch(
                "app.pipelines.build.github_actions_service",
                AsyncMock(),
            ) as provider,
        ):
            pipeline_id = await create_pipeline(event)

        assert pipeline_id is not None
        pipeline = await db.scalar(select(Pipeline).where(Pipeline.id == pipeline_id))
        assert pipeline is not None
        assert pipeline.status is PipelineStatus.PENDING
        assert pipeline.actor == event.actor
        assert pipeline.params["sha"] == "a" * 40
        assert pipeline.params["start_after"] > 0
        assert pipeline.params["explicit_pr_build"] is True
        assert pipeline.params["use_spot"] is expected_spot
        status.assert_awaited_once()
        comment.assert_awaited_once()
        provider.dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_penalty_rejected_bot_build_creates_no_explicit_pipeline(
    db_session_maker,
):
    from datetime import timedelta

    from sqlalchemy import select

    from app.routes.webhooks import create_pipeline

    repo = "test-owner/test-repo"
    event = WebhookEvent(
        id=uuid.uuid4(),
        repository=repo,
        actor="contributor",
        payload={
            "comment": {"body": "bot, build", "user": {"login": "contributor"}},
            "issue": {
                "number": 42,
                "pull_request": {"url": "https://api.github.com/pulls/42"},
            },
        },
    )
    github = AsyncMock()
    response = MagicMock()
    response.json.return_value = {
        "state": "open",
        "head": {"sha": "a" * 40},
        "base": {"sha": "b" * 40, "ref": "master"},
    }
    github.request.return_value = response

    async with db_session_maker() as db:
        with (
            patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
            patch("app.routes.webhooks.get_github_client", return_value=github),
            patch(
                "app.routes.webhooks.get_penalty_until",
                AsyncMock(return_value=datetime.now(UTC) + timedelta(hours=1)),
            ),
            patch(
                "app.routes.webhooks.validate_retry_permissions",
                AsyncMock(return_value=False),
            ),
            patch("app.routes.webhooks.create_pr_comment", AsyncMock()) as comment,
            patch("app.routes.webhooks.update_commit_status", AsyncMock()),
        ):
            assert await create_pipeline(event) is None

        pipelines = (
            await db.scalars(
                select(Pipeline).where(
                    Pipeline.params["explicit_pr_build"].as_boolean().is_(True)
                )
            )
        ).all()
        assert pipelines == []
        comment.assert_awaited_once()


@pytest.mark.parametrize("repos, expected", [(["stable"], 1), ([], 0)])
@pytest.mark.asyncio
async def test_edited_base_sets_status_and_enqueues_review(
    db_session_maker, repos, expected, deferred
):
    payload = {
        "repository": {"full_name": "test-owner/test-repo"},
        "sender": {"login": "test-actor"},
        "action": "edited",
        "changes": {"base": {"ref": {"from": "master"}}},
        "pull_request": {
            "number": 42,
            "state": "open",
            "head": {"sha": "c" * 40},
            "base": {"ref": "feature", "sha": "d" * 40},
        },
    }

    async with db_session_maker() as db:
        with (
            patch("app.routes.webhooks.get_db", create_mock_get_db(db)),
            patch.object(settings, "permission_status_repos", repos),
            patch(
                "app.services.permission_assessment.update_commit_status", AsyncMock()
            ) as status,
        ):
            await process_github_webhook(uuid.uuid4(), None, payload)

    assert deferred.await_count == expected
    if expected:
        assert deferred.await_args is not None
        assert deferred.await_args.args[1] == "app.tasks.refresh_permission_review"
        assert deferred.await_args.kwargs == {
            "lock": "permission-review:test-owner/test-repo:42",
            "source_repository": "test-owner/test-repo",
            "pull_request_number": 42,
        }
    assert status.await_count == expected
    if expected:
        assert status.await_args is not None
        assert status.await_args.args[:3] == (
            "c" * 40,
            "pending",
            "test-owner/test-repo",
        )
