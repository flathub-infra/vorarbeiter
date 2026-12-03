import json

import structlog

from app.schemas.unarchive import parse_unarchive_command
from app.utils.github import (
    add_issue_comment,
    get_github_client,
    is_reviewer_or_admin,
)
from app.utils.manifest import detect_appid_from_github

logger = structlog.get_logger(__name__)

FLATHUB_REPO = "flathub/flathub"
USAGE = "Usage: `/unarchive repo=<app id>`"


class UnarchiveService:
    async def handle_unarchive_command(self, payload: dict) -> None:
        comment_body = payload.get("comment", {}).get("body", "")
        issue_number = payload.get("issue", {}).get("number")
        comment_author = payload.get("comment", {}).get("user", {}).get("login", "")

        try:
            await self._process_unarchive(comment_body, issue_number, comment_author)
        except Exception:
            logger.exception(
                "Unarchive command failed",
                issue_number=issue_number,
                comment_author=comment_author,
            )
            if issue_number:
                await self._post_comment(
                    issue_number,
                    "❌ Unarchive failed due to an unexpected error. Please check the logs.",
                )

    async def _process_unarchive(
        self, comment_body: str, issue_number: int | None, comment_author: str
    ) -> None:
        if not issue_number:
            logger.error("Missing issue number in unarchive command payload")
            return

        if not await is_reviewer_or_admin(comment_author):
            logger.warning(
                "Unauthorized unarchive attempt",
                issue_number=issue_number,
                comment_author=comment_author,
            )
            return

        appid = parse_unarchive_command(comment_body)
        if not appid:
            await self._post_comment(
                issue_number, f"❌ Invalid `/unarchive` command format.\n{USAGE}"
            )
            return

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
        if not repo_data.get("archived"):
            await self._post_comment(
                issue_number, f"ℹ️ Repository `{repo}` is not archived."
            )
            return

        _, detected_appid, _ = await detect_appid_from_github(
            client, repo, repo_data.get("default_branch", "master")
        )
        if detected_appid != appid:
            await self._post_comment(
                issue_number, f"❌ Repository `{repo}` is not an app repository."
            )
            return

        logger.info("Unarchiving repository", repo=repo, comment_author=comment_author)
        response = await client.request(
            "patch",
            f"https://api.github.com/repos/{repo}",
            content=json.dumps({"archived": False}),
            context={"repo": repo},
            raise_for_status=False,
        )
        status = response.status_code if response else None
        if status != 200:
            logger.error("Failed to unarchive repository", repo=repo, status=status)
            await self._post_comment(issue_number, f"❌ Failed to unarchive `{repo}`.")
            return

        await self._post_comment(
            issue_number,
            f"✅ Repository `{repo}` is unarchived.\n\ncc @flathub/reviewers",
        )

    async def _post_comment(self, issue_number: int, comment: str) -> None:
        await add_issue_comment(
            git_repo=FLATHUB_REPO, issue_number=issue_number, comment=comment
        )
