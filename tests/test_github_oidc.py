import json
import time
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from app.config import settings
from app.models import Pipeline, PipelineStatus
from app.models.merge_request import MergeRequest, MergeStatus
from app.pipelines.build import BuildPipeline
from app.services.merge import MergeService
from app.utils.github_oidc import ISSUER, is_token_for_run
from tests.test_merge import create_realistic_get_db

AUDIENCE = "https://vorarbeiter.test/callback"
PROVIDER_DATA = {"owner": "flathub-infra", "repo": "vorarbeiter", "run_id": "42"}
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def jwks():
    jwk = json.loads(RSAAlgorithm.to_jwk(KEY.public_key()))
    keys = {"keys": [{**jwk, "kid": "key", "use": "sig", "alg": "RS256"}]}
    client = jwt.PyJWKClient(ISSUER)
    with (
        patch.object(client, "fetch_data", return_value=keys),
        patch("app.utils.github_oidc._jwks_client", client),
    ):
        yield


def make_token(key=KEY, kid="key", **claims):
    now = int(time.time())
    payload = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": now,
        "exp": now + 300,
        "repository": "flathub-infra/vorarbeiter",
        "run_id": "42",
        **claims,
    }
    return jwt.encode(payload, key, algorithm="RS256", headers={"kid": kid})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "accepted"),
    [
        (make_token(), True),
        (make_token(run_id="43"), False),
        (make_token(repository="attacker/vorarbeiter"), False),
        (make_token(aud="https://vorarbeiter.test/other"), False),
        (make_token(iss="https://attacker.test"), False),
        (make_token(exp=1), False),
        (make_token(key=OTHER_KEY), False),
        (make_token(kid="unknown"), False),
        (jwt.encode({"run_id": "42"}, "x" * 32, headers={"kid": "key"}), False),
        ("not-a-jwt", False),
    ],
)
async def test_token_must_belong_to_run(token, accepted):
    assert await is_token_for_run(token, AUDIENCE, PROVIDER_DATA) is accepted


@pytest.mark.asyncio
async def test_token_rejected_when_run_is_unknown():
    token = make_token(run_id=None)
    assert not await is_token_for_run(
        token, AUDIENCE, {**PROVIDER_DATA, "run_id": None}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "run_id", "status_code"),
    [
        ({}, "42", 200),
        ({}, "43", 401),
        ({"status": PipelineStatus.CANCELLED}, "42", 409),
        ({"app_id": "flathub"}, "42", 409),
        ({"build_id": None}, "42", 409),
    ],
)
async def test_upload_token(db_session_maker, client, overrides, run_id, status_code):
    pipeline = Pipeline(
        **{
            "id": uuid.uuid4(),
            "app_id": "org.example.App",
            "status": PipelineStatus.RUNNING,
            "params": {},
            "build_id": 7,
            "provider_data": PROVIDER_DATA,
            **overrides,
        }
    )
    async with db_session_maker() as session:
        session.add(pipeline)
        await session.commit()

    url = f"/api/pipelines/{pipeline.id}/callback"
    token = make_token(aud=f"{settings.base_url}{url}", run_id=run_id)
    flat_manager = MagicMock(create_token_subset=AsyncMock(return_value="upload"))
    with (
        patch("app.pipelines.build.get_db", create_realistic_get_db(db_session_maker)),
        patch("app.pipelines.build.get_flat_manager_client", return_value=flat_manager),
    ):
        response = client.post(
            f"{url}/upload_token", headers={"Authorization": f"Bearer {token}"}
        )

    assert response.status_code == status_code
    if status_code == 200:
        assert response.json() == {"token": "upload"}
        flat_manager.create_token_subset.assert_awaited_once_with(
            build_id=7, app_id="org.example.App"
        )
    else:
        flat_manager.create_token_subset.assert_not_awaited()


@pytest.mark.asyncio
async def test_log_url_callback_keeps_dispatched_run_id(db_session_maker):
    pipeline = Pipeline(
        id=uuid.uuid4(),
        app_id="org.example.App",
        status=PipelineStatus.RUNNING,
        params={},
        provider_data=PROVIDER_DATA,
    )
    async with db_session_maker() as session:
        session.add(pipeline)
        await session.commit()

    with (
        patch("app.pipelines.build.get_db", create_realistic_get_db(db_session_maker)),
        patch(
            "app.pipelines.build.GitHubNotifier",
            return_value=MagicMock(handle_build_started=AsyncMock()),
        ),
    ):
        updated, _ = await BuildPipeline().handle_log_url_callback(
            pipeline.id, {"log_url": "https://github.com/x/y/actions/runs/43"}
        )

    assert updated.provider_data["run_id"] == "42"


@pytest.mark.asyncio
async def test_dispatched_merge_run_can_fetch_push_token(db_session_maker, client):
    merge_request = MergeRequest(
        id=uuid.uuid4(),
        pr_number=1,
        app_id="org.example.App",
        target_branch="master",
        pr_head_sha="a" * 40,
        collaborators=[],
        status=MergeStatus.PUSHING,
        comment_author="reviewer",
        fork_url="https://github.com/user/repo.git",
        fork_branch="main",
    )
    async with db_session_maker() as session:
        session.add(merge_request)
        await session.commit()

    github = MagicMock(
        request=AsyncMock(
            return_value=MagicMock(
                status_code=200, json=lambda: {"workflow_run_id": 42}
            )
        )
    )
    url = f"/api/merge/{merge_request.id}/callback"
    audience = f"{settings.base_url}{url}"

    def fetch(run_id):
        token = make_token(aud=audience, run_id=run_id)
        return client.post(
            f"{url}/push_token", headers={"Authorization": f"Bearer {token}"}
        )

    with (
        patch("app.services.merge.get_db", create_realistic_get_db(db_session_maker)),
        patch("app.services.merge.get_github_client", return_value=github),
        patch("app.services.merge.GitHubAppInstallationAuth") as auth,
    ):
        auth.return_value.scoped_token = AsyncMock(return_value="push")
        assert fetch("42").status_code == 401

        await MergeService()._dispatch_merge_workflow(merge_request)
        payload = json.loads(github.request.await_args.kwargs["content"])
        assert {"callback_token", "push_token"}.isdisjoint(payload["inputs"])

        response = fetch("42")
        assert response.status_code == 200
        assert response.json() == {"token": "push"}
        assert fetch("43").status_code == 401

        async with db_session_maker() as session:
            stored = await session.get(MergeRequest, merge_request.id)
            stored.status = MergeStatus.FAILED
            await session.commit()
        assert fetch("42").status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "db_error"),
    [({}, None), ({"workflow_run_id": 42}, RuntimeError("database down"))],
)
async def test_merge_dispatch_survives_run_storage_failure(body, db_error):
    github = MagicMock(
        request=AsyncMock(return_value=MagicMock(status_code=200, json=lambda: body))
    )
    merge_request = MergeRequest(id=uuid.uuid4(), app_id="org.example.App")
    with (
        patch("app.services.merge.get_db", side_effect=db_error),
        patch("app.services.merge.get_github_client", return_value=github),
    ):
        await MergeService()._dispatch_merge_workflow(merge_request)

    github.request.assert_awaited_once()
