from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.schemas.unarchive import parse_unarchive_command
from app.services.unarchive import UnarchiveService


class TestParseUnarchiveCommand:
    @pytest.mark.parametrize(
        "comment",
        [
            "/unarchive repo=org.example.App",
            "/unarchive repo=flathub/org.example.App\nthanks",
        ],
    )
    def test_parses_repo(self, comment):
        assert parse_unarchive_command(comment) == "org.example.App"

    @pytest.mark.parametrize(
        "comment",
        [
            "/unarchive",
            "/unarchive repo=",
            "/unarchive repo=org.example.App extra",
            "/unarchive repo=../org.example.App",
            "please /unarchive repo=org.example.App",
            "",
        ],
    )
    def test_rejects_invalid(self, comment):
        assert parse_unarchive_command(comment) is None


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
    appid="org.example.App",
    patch_response=None,
    rule_ids=("rule-1", "rule-2"),
    graphql_errors=False,
):
    async def request(method, url, **kwargs):
        if method == "get":
            return repo_response or _response(200, {"archived": True})
        if method == "patch":
            return patch_response or _response(200)
        if graphql_errors:
            return _response(200, {"errors": [{"message": "boom"}]})
        nodes = [{"id": rule_id} for rule_id in rule_ids]
        return _response(
            200,
            {"data": {"repository": {"branchProtectionRules": {"nodes": nodes}}}},
        )

    client = AsyncMock()
    client.request = AsyncMock(side_effect=request)
    post_comment = AsyncMock()
    with (
        patch(
            "app.services.unarchive.is_reviewer_or_admin",
            new=AsyncMock(return_value=authorized),
        ),
        patch("app.services.unarchive.get_github_client", return_value=client),
        patch(
            "app.services.unarchive.detect_appid_from_github",
            new=AsyncMock(return_value=("manifest.json", appid, {"id": appid})),
        ),
        patch("app.services.unarchive.add_issue_comment", new=post_comment),
    ):
        await UnarchiveService().handle_unarchive_command(
            {
                "comment": {"body": comment, "user": {"login": "reviewer"}},
                "issue": {"number": 7},
            }
        )
    patches = [c for c in client.request.call_args_list if c.args[0] == "patch"]
    mutations = [
        c.kwargs["json"]["variables"]
        for c in client.request.call_args_list
        if c.args[0] == "post"
        and "updateBranchProtectionRule" in c.kwargs["json"]["query"]
    ]
    comments = [c.kwargs["comment"] for c in post_comment.call_args_list]
    return patches, mutations, comments


class TestUnarchiveService:
    @pytest.mark.asyncio
    async def test_unauthorized_author_is_ignored(self):
        patches, _, comments = await _run(
            "/unarchive repo=org.example.App", authorized=False
        )
        assert patches == []
        assert comments == []

    @pytest.mark.asyncio
    async def test_invalid_command_refused(self):
        patches, _, comments = await _run("/unarchive org.example.App")
        assert patches == []
        assert comments[0].startswith("❌")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("repo_response", "appid"),
        [
            (_response(404), "org.example.App"),
            (_response(200, {"archived": False}), "org.example.App"),
            (_response(200, {"archived": True}), None),
        ],
        ids=["missing", "not-archived", "not-app"],
    )
    async def test_invalid_repo_refused(self, repo_response, appid):
        patches, _, comments = await _run(
            "/unarchive repo=org.example.App",
            repo_response=repo_response,
            appid=appid,
        )
        assert patches == []
        assert len(comments) == 1

    @pytest.mark.asyncio
    async def test_unarchives_repo(self):
        patches, _, comments = await _run("/unarchive repo=org.example.App")
        assert len(patches) == 1
        assert patches[0].args[1] == (
            "https://api.github.com/repos/flathub/org.example.App"
        )
        assert patches[0].kwargs["content"] == '{"archived": false}'
        assert comments[0].startswith("✅")

    @pytest.mark.asyncio
    async def test_reports_failed_unarchive(self):
        patches, _, comments = await _run(
            "/unarchive repo=org.example.App", patch_response=_response(403)
        )
        assert len(patches) == 1
        assert comments[0].startswith("❌")

    @pytest.mark.asyncio
    async def test_sets_required_checks_on_every_rule(self):
        _, mutations, comments = await _run("/unarchive repo=org.example.App")
        assert mutations == [
            {"id": rule_id, "contexts": ["flathub/build", "flathub/permissions"]}
            for rule_id in ("rule-1", "rule-2")
        ]
        assert comments[0].startswith("✅")

    @pytest.mark.asyncio
    async def test_reports_failed_required_checks(self):
        _, _, comments = await _run(
            "/unarchive repo=org.example.App", graphql_errors=True
        )
        assert len(comments) == 1
        assert comments[0].startswith("⚠️")
