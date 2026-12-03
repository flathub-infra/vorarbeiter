from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.schemas.default_branch import parse_set_default_branch_command
from app.services.default_branch import DefaultBranchService


class TestParseSetDefaultBranchCommand:
    @pytest.mark.parametrize(
        ("comment", "expected"),
        [
            (
                "/set-default-branch repo=org.example.App branch=beta",
                ("org.example.App", "beta"),
            ),
            (
                "/set-default-branch repo=flathub/org.example.App branch=release/1.0\nthanks",
                ("org.example.App", "release/1.0"),
            ),
        ],
    )
    def test_parses_repo_and_branch(self, comment, expected):
        assert parse_set_default_branch_command(comment) == expected

    @pytest.mark.parametrize(
        "comment",
        [
            "/set-default-branch",
            "/set-default-branch repo=org.example.App",
            "/set-default-branch branch=beta",
            "/set-default-branch repo= branch=beta",
            "/set-default-branch repo=org.example.App branch=",
            "/set-default-branch branch=beta repo=org.example.App",
            "/set-default-branch repo=org.example.App branch=beta extra",
            "/set-default-branch repo=../org.example.App branch=beta",
            "/set-default-branch repo=org.example.App branch=../beta/x y",
            "please /set-default-branch repo=org.example.App branch=beta",
            "",
        ],
    )
    def test_rejects_invalid(self, comment):
        assert parse_set_default_branch_command(comment) is None


def _response(status_code, data=None):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = data or {}
    return response


async def _run(
    comment,
    *,
    authorized=True,
    repo_response=None,
    branch_response=None,
    appid="org.example.App",
    patch_response=None,
):
    client = AsyncMock()
    client.request = AsyncMock(
        side_effect=[
            repo_response or _response(200, {"default_branch": "master"}),
            branch_response or _response(200),
            patch_response or _response(200),
        ]
    )
    post_comment = AsyncMock()
    with (
        patch(
            "app.services.default_branch.is_reviewer_or_admin",
            new=AsyncMock(return_value=authorized),
        ),
        patch("app.services.default_branch.get_github_client", return_value=client),
        patch(
            "app.services.default_branch.detect_appid_from_github",
            new=AsyncMock(return_value=("manifest.json", appid, {"id": appid})),
        ),
        patch("app.services.default_branch.add_issue_comment", new=post_comment),
    ):
        await DefaultBranchService().handle_set_default_branch_command(
            {
                "comment": {"body": comment, "user": {"login": "reviewer"}},
                "issue": {"number": 7},
            }
        )
    patches = [c for c in client.request.call_args_list if c.args[0] == "patch"]
    comments = [c.kwargs["comment"] for c in post_comment.call_args_list]
    return patches, comments


COMMAND = "/set-default-branch repo=org.example.App branch=beta"


class TestDefaultBranchService:
    @pytest.mark.asyncio
    async def test_unauthorized_author_is_ignored(self):
        patches, comments = await _run(COMMAND, authorized=False)
        assert patches == []
        assert comments == []

    @pytest.mark.asyncio
    async def test_invalid_command_refused(self):
        patches, comments = await _run("/set-default-branch org.example.App beta")
        assert patches == []
        assert comments[0].startswith("❌")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("repo_response", "branch_response", "appid"),
        [
            (_response(404), None, "org.example.App"),
            (
                _response(200, {"archived": True, "default_branch": "master"}),
                None,
                "org.example.App",
            ),
            (_response(200, {"default_branch": "beta"}), None, "org.example.App"),
            (None, _response(404), "org.example.App"),
            (None, None, None),
        ],
        ids=["missing", "archived", "already-default", "no-branch", "not-app"],
    )
    async def test_invalid_target_refused(self, repo_response, branch_response, appid):
        patches, comments = await _run(
            COMMAND,
            repo_response=repo_response,
            branch_response=branch_response,
            appid=appid,
        )
        assert patches == []
        assert len(comments) == 1

    @pytest.mark.asyncio
    async def test_sets_default_branch(self):
        patches, comments = await _run(COMMAND)
        assert len(patches) == 1
        assert patches[0].args[1] == (
            "https://api.github.com/repos/flathub/org.example.App"
        )
        assert patches[0].kwargs["content"] == '{"default_branch": "beta"}'
        assert comments[0].startswith("✅")

    @pytest.mark.asyncio
    async def test_reports_failed_update(self):
        patches, comments = await _run(COMMAND, patch_response=_response(403))
        assert len(patches) == 1
        assert comments[0].startswith("❌")
