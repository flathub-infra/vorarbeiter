import json
from urllib.parse import quote

import structlog

from app.schemas.default_branch import parse_set_default_branch_command
from app.utils.github import (
    add_issue_comment,
    get_github_client,
    is_reviewer_or_admin,
)
from app.utils.manifest import detect_appid_from_github

logger = structlog.get_logger(__name__)

FLATHUB_REPO = "flathub/flathub"
USAGE = "Usage: `/set-default-branch repo=<app id> branch=<branch>`"


class DefaultBranchService:
    async def handle_set_default_branch_command(self, payload: dict) -> None:
        comment_body = payload.get("comment", {}).get("body", "")
        issue_number = payload.get("issue", {}).get("number")
        comment_author = payload.get("comment", {}).get("user", {}).get("login", "")

        try:
            await self._process(comment_body, issue_number, comment_author)
        except Exception:
            logger.exception(
                "Set default branch command failed",
                issue_number=issue_number,
                comment_author=comment_author,
            )
            if issue_number:
                await self._post_comment(
                    issue_number,
                    "❌ Setting the default branch failed due to an unexpected error. Please check the logs.",
                )

    async def _process(
        self, comment_body: str, issue_number: int | None, comment_author: str
    ) -> None:
        if not issue_number:
            logger.error("Missing issue number in set default branch command payload")
            return

        if not await is_reviewer_or_admin(comment_author):
            logger.warning(
                "Unauthorized set default branch attempt",
                issue_number=issue_number,
                comment_author=comment_author,
            )
            return

        parsed = parse_set_default_branch_command(comment_body)
        if not parsed:
            await self._post_comment(
                issue_number,
                f"❌ Invalid `/set-default-branch` command format.\n{USAGE}",
            )
            return

        appid, branch = parsed
        repo = f"flathub/{appid}"
        client = get_github_client()
        response = await client.request(
            "get",
            f"https://api.github.com/repos/{repo}",
            context={"repo": repo},
            raise_for_status=False,
        )
        if not response or response.status_code != 200:
            await self._post_comment(
                issue_number, f"❌ Repository `{repo}` does not exist."
            )
            return

        repo_data = response.json()
        if repo_data.get("archived"):
            await self._post_comment(
                issue_number, f"❌ Repository `{repo}` is archived."
            )
            return

        if repo_data.get("default_branch") == branch:
            await self._post_comment(
                issue_number,
                f"ℹ️ `{branch}` is already the default branch of `{repo}`.",
            )
            return

        response = await client.request(
            "get",
            f"https://api.github.com/repos/{repo}/branches/{quote(branch, safe='')}",
            context={"repo": repo, "branch": branch},
            raise_for_status=False,
        )
        if not response or response.status_code != 200:
            await self._post_comment(
                issue_number, f"❌ Branch `{branch}` does not exist in `{repo}`."
            )
            return

        _, detected_appid, _ = await detect_appid_from_github(
            client, repo, repo_data["default_branch"]
        )
        if detected_appid != appid:
            await self._post_comment(
                issue_number, f"❌ Repository `{repo}` is not an app repository."
            )
            return

        logger.info(
            "Setting default branch",
            repo=repo,
            branch=branch,
            comment_author=comment_author,
        )
        response = await client.request(
            "patch",
            f"https://api.github.com/repos/{repo}",
            content=json.dumps({"default_branch": branch}),
            context={"repo": repo},
            raise_for_status=False,
        )
        status = response.status_code if response else None
        if status != 200:
            logger.error(
                "Failed to set default branch", repo=repo, branch=branch, status=status
            )
            await self._post_comment(
                issue_number, f"❌ Failed to set the default branch of `{repo}`."
            )
            return

        await self._post_comment(
            issue_number,
            f"✅ Default branch of `{repo}` is now `{branch}`.\n\ncc @flathub/reviewers",
        )

    async def _post_comment(self, issue_number: int, comment: str) -> None:
        await add_issue_comment(
            git_repo=FLATHUB_REPO, issue_number=issue_number, comment=comment
        )
