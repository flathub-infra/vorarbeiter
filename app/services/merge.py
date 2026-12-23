import asyncio
import json
import secrets
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, cast

import httpx2 as httpx
import structlog
from gql import Client, gql
from gql.transport.exceptions import (
    TransportConnectionFailed,
    TransportProtocolError,
    TransportQueryError,
    TransportServerError,
)
from gql.transport.requests import RequestsHTTPTransport
from sqlalchemy import or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.database import get_db
from app.models import Pipeline, PipelineStatus
from app.models.merge_request import (
    ACTIVE_MERGE_STATUS_VALUES,
    MergeRequest,
    MergeStatus,
)
from app.schemas.merge import MergeCommand, parse_app_merge_command, parse_merge_command
from app.services.task_queue import defer
from app.utils.github import (
    GQL_EXCEPTIONS,
    REVIEWERS_TEAM,
    GitHubUnavailable,
    create_pr_comment,
    ensure_pr_comment,
    get_github_client,
    retry_after_hint,
    set_pr_labels,
    transient_failure,
)
from app.utils.github_app import GitHubAppInstallationAuth
from app.utils.github_oidc import is_token_for_run
from app.utils.manifest import detect_appid_from_github

logger = structlog.get_logger(__name__)

FLATHUB_REPO = "flathub/flathub"
MERGE_WORKFLOW_REPO = "flathub-infra/vorarbeiter"
MERGE_ERROR_REPO_CREATE_FAILED = "Failed to create repository"
MERGE_ERROR_WORKFLOW_DISPATCH_FAILED = "Failed to dispatch merge workflow"
MERGE_ERROR_GIT_PUSH_FAILED = "Git push workflow failed"
MERGE_ERROR_PUSH_TIMED_OUT = "Git push workflow did not report back"
MERGE_ERROR_FINALIZE_ABANDONED = "Merge finalization stopped without completing"
FINALIZE_TASK = "app.tasks.finalize_merge"
MERGE_COMPLETE_MARKER = "<!-- vorarbeiter:merge-complete:{merge_id} -->"
GITHUB_GRAPHQL_INTERNAL_ERROR = "Something went wrong while executing your query"
APP_MERGE_STATE_ATTEMPTS = 5
APP_MERGE_STATE_DELAY = 2.0
APP_MERGE_STATE_ERRORS = {
    "behind": "the branch is behind the base branch. Update the branch and "
    "wait for a new build",
    "blocked": "required checks are not satisfied",
    "dirty": "the PR has merge conflicts",
}

PROTECTED_BRANCH_PATTERNS = (
    "master",
    "main",
    "stable",
    "branch/*",
    "beta",
    "beta/*",
)

CHANNEL_TARGETS = {"stable": "master", "beta": "beta"}

EXTENSION_BRANCH_ERROR = (
    "This submission is a runtime extension, so it cannot be merged into "
    "`{target}`. Use `/merge branch={branch} head=<sha>`."
)
NON_EXTENSION_BRANCH_ERROR = (
    "`{target}` is not a valid merge target for an app submission. Use "
    "`/merge head=<sha>` for master or `/merge branch=beta head=<sha>` for beta."
)
EXTENSION_UNREADABLE_BRANCH_ERROR = (
    "This submission is a runtime extension whose manifest `branch` field "
    "is unreadable. Quote the value."
)


def resolve_target_branch(
    command: MergeCommand, manifest: dict[str, Any]
) -> tuple[str | None, str | None]:
    if manifest.get("build-extension") is not True:
        if command.target_branch.startswith("branch/"):
            return None, NON_EXTENSION_BRANCH_ERROR.format(target=command.target_branch)
        return command.target_branch, None

    if manifest.get("branch") is not None:
        manifest_branch = manifest["branch"]
        if not isinstance(manifest_branch, str) or not manifest_branch:
            return None, EXTENSION_UNREADABLE_BRANCH_ERROR
    elif command.target_branch == "master":
        manifest_branch = "stable"
    else:
        manifest_branch = command.target_branch.removeprefix("branch/")

    required = CHANNEL_TARGETS.get(manifest_branch, f"branch/{manifest_branch}")
    if command.branch_explicit and command.target_branch != required:
        return None, EXTENSION_BRANCH_ERROR.format(
            target=command.target_branch, branch=required.removeprefix("branch/")
        )
    return required, None


CLOSE_COMMENT_TEMPLATE = (
    "A repository for this submission has been created: {repo_url}\n\n"
    "It will be published to Flathub within a few hours.\n\n"
    "Next steps:\n\n"
    "- Accept the [invite]({repo_url}/invitations) to be a collaborator on the "
    "repository within a week. Make sure to enable 2FA on GitHub first.\n"
    '- Watch the [repository]({repo_url}) with "All Activity" to get notified '
    "about new issues and pull requests, including build failure reports.\n"
    "- If you have never maintained an app on Flathub before, go through the "
    "[App maintenance guide]"
    "(https://docs.flathub.org/docs/for-app-authors/maintenance).\n"
    "- If you are the original developer (or an authorized party), "
    "[verify your app](https://docs.flathub.org/docs/for-app-authors/verification) "
    "to let users know it's coming from you.\n"
    "- Follow the [Flathub blog](https://docs.flathub.org/blog) for the latest "
    "announcements.\n"
    "- Feel free to contact us at any time via our "
    "[Matrix channel](https://matrix.to/#/#flathub:matrix.org).\n\n"
    "Thanks!"
)

GQL_GET_BRANCH_PROTECTIONS = gql(
    """
    query get_branch_protections($repo: String!) {
        repository(name: $repo, owner: "flathub") {
            id
            branchProtectionRules(first: 100) {
                nodes {
                    pattern
                }
            }
        }
    }
    """
)

GQL_ADD_BRANCH_PROTECTION = gql(
    """
    mutation add_branch_protection($repositoryID: ID!, $pattern: String!) {
        createBranchProtectionRule(
            input: {
                allowsDeletions: false
                allowsForcePushes: false
                dismissesStaleReviews: false
                isAdminEnforced: false
                pattern: $pattern
                repositoryId: $repositoryID
                requiresApprovingReviews: true
                requiredApprovingReviewCount: 0
                requiresCodeOwnerReviews: false
                requiresStatusChecks: true
                requiresStrictStatusChecks: true
                restrictsReviewDismissals: false
                requiredStatusCheckContexts: ["flathub/build", "flathub/permissions"]
            }
        ) {
            branchProtectionRule {
                id
            }
        }
    }
    """
)


def _is_transient_graphql_error(err: Exception) -> bool:
    if isinstance(err, TransportQueryError):
        return any(
            error.get("type") == "RATE_LIMITED"
            or "rate limit" in str(error.get("message", "")).lower()
            or str(error.get("message", "")).startswith(GITHUB_GRAPHQL_INTERNAL_ERROR)
            for error in err.errors or []
        )
    return isinstance(
        err, (TransportConnectionFailed, TransportProtocolError, TransportServerError)
    )


@dataclass(frozen=True)
class _PrMetadata:
    labels: list[str]
    assignees: list[str]
    user_reviewers: list[str]
    team_reviewers: list[str]


@dataclass(frozen=True)
class _FinalizeContext:
    merge_id: uuid.UUID
    pr_number: int
    app_id: str
    target_branch: str
    pr_head_sha: str
    collaborators: list[str]
    repo_html_url: str | None
    pr_metadata: _PrMetadata | None = None


class MergeCallbackError(ValueError):
    pass


class MergeNotFoundError(MergeCallbackError):
    pass


class MergeInvalidTokenError(MergeCallbackError):
    pass


class MergeCallbackConflictError(MergeCallbackError):
    pass


class MergeService:
    async def handle_merge_command(self, payload: dict) -> None:
        comment_body = payload.get("comment", {}).get("body", "")
        pr_number = payload.get("issue", {}).get("number")
        comment_author = payload.get("comment", {}).get("user", {}).get("login", "")

        try:
            await self._process_merge(comment_body, pr_number, comment_author)
        except Exception:
            logger.exception(
                "Merge command failed",
                pr_number=pr_number,
                comment_author=comment_author,
            )
            if pr_number:
                await self._post_comment(
                    pr_number,
                    "❌ Merge failed due to an unexpected error. Please check the logs.",
                )

    async def _process_merge(
        self,
        comment_body: str,
        pr_number: int | None,
        comment_author: str,
    ) -> None:
        if not pr_number:
            logger.error("Missing PR number in merge command payload")
            return

        command = parse_merge_command(comment_body)
        if not command:
            await self._post_comment(
                pr_number,
                "❌ Invalid `/merge` command format.\n"
                "Usage: `/merge [branch=<branch>] head=<pr head commit sha 40 chars> "
                "<optional extra collaborators @foo @baz>`\n"
                "Apps default to `master`. Runtime extensions follow their "
                "manifest `branch`: `stable` merges into `master`, `beta` into "
                "`beta`, anything else into `branch/<branch>`.",
            )
            return

        logger.info(
            "Processing merge command",
            pr_number=pr_number,
            target_branch=command.target_branch,
            pr_head_sha=command.pr_head_sha,
            comment_author=comment_author,
        )

        if not await self._is_authorized(comment_author):
            logger.warning(
                "Unauthorized merge attempt",
                pr_number=pr_number,
                comment_author=comment_author,
            )
            return

        pr_details = await self._get_pr_details(pr_number)
        if not pr_details:
            await self._post_comment(pr_number, "❌ Failed to fetch PR details.")
            return

        if pr_details["state"] != "open":
            await self._post_comment(pr_number, "❌ Cannot merge: PR is not open.")
            return

        blocking_labels = [label for label in pr_details["labels"] if "block" in label]
        if blocking_labels:
            await self._post_comment(
                pr_number,
                "❌ Cannot merge: PR has blocking labels: "
                + ", ".join(f"`{label}`" for label in blocking_labels),
            )
            return

        current_sha = pr_details["head_sha"]
        if current_sha != command.pr_head_sha:
            await self._post_comment(
                pr_number,
                f"❌ SHA mismatch: PR HEAD is `{current_sha}` "
                f"but command specifies `{command.pr_head_sha}`.",
            )
            return
        if not await self._require_ready_build(pr_number, command.pr_head_sha):
            return

        fork_repo = pr_details["fork_repo"]
        fork_branch = pr_details["fork_branch"]
        fork_url = pr_details["fork_clone_url"]
        pr_author = pr_details["author"]

        client = get_github_client()
        manifest_file, appid, manifest = await detect_appid_from_github(
            client, fork_repo, command.pr_head_sha
        )
        if not manifest_file or not appid:
            await self._post_comment(
                pr_number, "❌ Failed to detect app ID from manifest."
            )
            return

        target_branch, branch_error = resolve_target_branch(command, manifest)
        if target_branch is None:
            await self._post_comment(pr_number, f"❌ {branch_error}")
            return

        logger.info(
            "Detected app ID",
            appid=appid,
            manifest_file=manifest_file,
            target_branch=target_branch,
        )

        if await self._has_active_merge_request(pr_number):
            await self._post_comment(
                pr_number,
                "❌ A merge operation is already in progress for this PR.",
            )
            return

        retry_repo_url: str | None = None
        repo_exists = await self._check_repo_exists(appid)
        if repo_exists:
            retry_repo_url = await self._get_retryable_repo_url(pr_number, appid)
            if not retry_repo_url:
                await self._post_comment(
                    pr_number,
                    f"❌ Repository `flathub/{appid}` already exists.",
                )
                return

        collaborators = list(command.additional_collaborators)
        collaborators.append(pr_author)

        merge_request = MergeRequest(
            id=uuid.uuid4(),
            pr_number=pr_number,
            app_id=appid,
            target_branch=target_branch,
            pr_head_sha=command.pr_head_sha,
            collaborators=collaborators,
            status=MergeStatus.PUSHING,
            comment_author=comment_author,
            fork_url=fork_url,
            fork_branch=fork_branch,
            repo_html_url=retry_repo_url,
        )

        try:
            async with get_db() as db:
                db.add(merge_request)
                await db.flush()
        except IntegrityError:
            await self._post_comment(
                pr_number,
                "❌ A merge operation is already in progress for this PR or app ID.",
            )
            return

        if not repo_exists:
            repo_html_url = await self._create_repo(appid)
            if not repo_html_url:
                await self._mark_failed(
                    merge_request.id,
                    MERGE_ERROR_REPO_CREATE_FAILED,
                )
                await self._post_comment(
                    pr_number, f"❌ Failed to create repository `flathub/{appid}`."
                )
                return

            merge_request.repo_html_url = repo_html_url

        try:
            await self._dispatch_merge_workflow(merge_request)
        except Exception:
            logger.exception(
                "Failed to dispatch merge workflow",
                merge_id=str(merge_request.id),
            )
            if await self._mark_failed(
                merge_request.id,
                MERGE_ERROR_WORKFLOW_DISPATCH_FAILED,
                repo_html_url=merge_request.repo_html_url,
            ):
                await self._post_comment(
                    pr_number, "❌ Failed to dispatch merge workflow."
                )
            return

        logger.info(
            "Merge workflow dispatched",
            merge_id=str(merge_request.id),
            appid=appid,
        )

    async def handle_app_merge_command(self, payload: dict) -> None:
        repo = payload.get("repository", {}).get("full_name", "")
        comment_body = payload.get("comment", {}).get("body", "")
        pr_number = payload.get("issue", {}).get("number")
        comment_author = payload.get("comment", {}).get("user", {}).get("login", "")

        try:
            await self._process_app_merge(repo, pr_number, comment_body, comment_author)
        except Exception:
            logger.exception(
                "App merge command failed",
                repo=repo,
                pr_number=pr_number,
                comment_author=comment_author,
            )
            if pr_number:
                await create_pr_comment(
                    repo,
                    pr_number,
                    "❌ Merge failed due to an unexpected error. Please check the logs.",
                )

    async def handle_close_command(self, payload: dict) -> None:
        repo = payload.get("repository", {}).get("full_name", "")
        number = payload.get("issue", {}).get("number")
        comment_author = payload.get("comment", {}).get("user", {}).get("login", "")
        if not await self._is_authorized(comment_author):
            logger.warning(
                "Unauthorized close attempt",
                repo=repo,
                number=number,
                comment_author=comment_author,
            )
            return

        response = await get_github_client().request(
            "patch",
            f"https://api.github.com/repos/{repo}/issues/{number}",
            content=json.dumps({"state": "closed"}),
            context={"git_repo": repo, "number": number},
            raise_for_status=False,
        )
        if response is None or response.status_code != 200:
            await create_pr_comment(repo, number, "❌ Failed to close.")
            return

        logger.info(
            "Closed via /close", repo=repo, number=number, comment_author=comment_author
        )

    async def _process_app_merge(
        self,
        repo: str,
        pr_number: int | None,
        comment_body: str,
        comment_author: str,
    ) -> None:
        if not pr_number:
            logger.error("Missing PR number in merge command payload", repo=repo)
            return

        command = parse_app_merge_command(comment_body)
        if not command:
            await create_pr_comment(
                repo,
                pr_number,
                "❌ Invalid `/merge` command format.\n"
                "Usage: `/merge [method=merge|squash|rebase] "
                "[force=true|false] head=<pr head commit sha 40 chars>`",
            )
            return

        sha = command.pr_head_sha
        merge_method = command.merge_method or (
            "rebase" if repo == "flathub/shared-modules" else "merge"
        )

        logger.info(
            "Processing app merge command",
            repo=repo,
            pr_number=pr_number,
            pr_head_sha=sha,
            comment_author=comment_author,
        )

        if not await self._is_authorized(comment_author):
            logger.warning(
                "Unauthorized merge attempt",
                repo=repo,
                pr_number=pr_number,
                comment_author=comment_author,
            )
            return

        pr = await self._get_app_pr(repo, pr_number)
        error = await self._app_merge_blocker(
            repo, pr, sha, comment_author, force=command.force
        )
        if error:
            await create_pr_comment(repo, pr_number, f"❌ Cannot merge: {error}.")
            return

        client = get_github_client()
        response = await client.request(
            "put",
            f"https://api.github.com/repos/{repo}/pulls/{pr_number}/merge",
            content=json.dumps(
                {
                    "sha": sha,
                    "merge_method": merge_method,
                    "commit_message": f"Merged via /merge by @{comment_author}",
                }
            ),
            context={"git_repo": repo, "pr_number": pr_number},
            raise_for_status=False,
        )
        if response is None or response.status_code != 200:
            message = "request failed"
            if response is not None:
                try:
                    message = response.json().get("message") or message
                except ValueError:
                    pass
            await create_pr_comment(repo, pr_number, f"❌ Merge failed: {message}.")
            return

        logger.info(
            "App PR merged",
            repo=repo,
            pr_number=pr_number,
            sha=sha,
            comment_author=comment_author,
        )

    async def _get_app_pr(self, repo: str, pr_number: int) -> dict[str, Any] | None:
        client = get_github_client()
        pr = None
        for attempt in range(APP_MERGE_STATE_ATTEMPTS):
            if attempt:
                await asyncio.sleep(APP_MERGE_STATE_DELAY)
            response = await client.request(
                "get",
                f"https://api.github.com/repos/{repo}/pulls/{pr_number}",
                context={"git_repo": repo, "pr_number": pr_number},
                raise_for_status=False,
            )
            if response is None or response.status_code != 200:
                return None
            pr = response.json()
            if pr.get("state") != "open" or pr.get("mergeable_state") not in (
                None,
                "unknown",
            ):
                return pr
        return pr

    async def _app_merge_blocker(
        self,
        repo: str,
        pr: dict[str, Any] | None,
        sha: str,
        comment_author: str,
        *,
        force: bool,
    ) -> str | None:
        if pr is None:
            return "failed to fetch PR details"
        shared_modules = repo == "flathub/shared-modules"
        if pr.get("user", {}).get("login") == comment_author and not shared_modules:
            return "you cannot merge your own pull request"
        if pr.get("state") != "open":
            return "PR is not open"
        if pr.get("draft"):
            return "PR is a draft"

        blocking_labels = [
            label["name"]
            for label in pr.get("labels") or []
            if "block" in label["name"]
        ]
        if blocking_labels:
            return "PR has blocking labels: " + ", ".join(
                f"`{label}`" for label in blocking_labels
            )

        head_sha = pr.get("head", {}).get("sha")
        if head_sha != sha:
            return f"PR HEAD is `{head_sha}` but command specifies `{sha}`"

        if force:
            return None

        client = get_github_client()
        base = pr.get("base", {}).get("ref")
        branch_response = await client.request(
            "get",
            f"https://api.github.com/repos/{repo}/branches/{base}",
            context={"git_repo": repo, "branch": base},
            raise_for_status=False,
        )
        if branch_response is None or branch_response.status_code != 200:
            return f"failed to fetch base branch `{base}`"
        if branch_response.json().get("protected") is not True:
            return f"base branch `{base}` is not protected"

        status_response = await client.request(
            "get",
            f"https://api.github.com/repos/{repo}/commits/{sha}/status?per_page=100",
            context={"git_repo": repo, "sha": sha},
            raise_for_status=False,
        )
        if status_response is None or status_response.status_code != 200:
            return f"failed to fetch commit statuses for `{sha}`"
        statuses = {
            s.get("context"): s.get("state")
            for s in status_response.json().get("statuses") or []
        }
        build_state = statuses.get("flathub/build")
        if build_state != "success" and not shared_modules:
            return f"`flathub/build` is `{build_state or 'missing'}` for `{sha}`"
        permissions_state = statuses.get("flathub/permissions")
        if permissions_state not in (None, "success"):
            return f"`flathub/permissions` is `{permissions_state}` for `{sha}`"

        mergeable_state = pr.get("mergeable_state")
        if mergeable_state != "clean":
            return APP_MERGE_STATE_ERRORS.get(
                str(mergeable_state), f"PR merge state is `{mergeable_state}`"
            )
        return None

    async def _get_verified_request(
        self, merge_id: uuid.UUID, token: str
    ) -> MergeRequest:
        async with get_db() as db:
            merge_request = await db.get(MergeRequest, merge_id)
        if not merge_request:
            logger.error("Merge request not found", merge_id=str(merge_id))
            raise MergeNotFoundError(f"Merge request {merge_id} not found")

        audience = f"{settings.base_url}/api/merge/{merge_id}/callback"
        if not secrets.compare_digest(
            token, merge_request.callback_token
        ) and not await is_token_for_run(token, audience, merge_request.provider_data):
            logger.error("Invalid callback token", merge_id=str(merge_id))
            raise MergeInvalidTokenError("Invalid callback token")
        return merge_request

    async def _create_push_token(self, app_id: str) -> str:
        return await GitHubAppInstallationAuth("github_push_app").scoped_token(
            [app_id], {"contents": "write", "workflows": "write"}
        )

    async def create_push_token(self, merge_id: uuid.UUID, token: str) -> str:
        merge_request = await self._get_verified_request(merge_id, token)
        if merge_request.status != MergeStatus.PUSHING:
            raise MergeCallbackConflictError(
                f"Merge request is in state {merge_request.status.value}"
            )
        return await self._create_push_token(merge_request.app_id)

    async def handle_callback(
        self, merge_id: uuid.UUID, callback_token: str, status: str
    ) -> None:
        target_status = (
            MergeStatus.FINALIZING if status == "success" else MergeStatus.FAILED
        )
        merge_request = await self._get_verified_request(merge_id, callback_token)

        async with get_db() as db:
            if merge_request.status != MergeStatus.PUSHING:
                logger.warning(
                    "Unexpected merge request status for callback",
                    merge_id=str(merge_id),
                    status=merge_request.status.value,
                )
                raise MergeCallbackConflictError(
                    f"Merge request is in state {merge_request.status.value}"
                )

            pr_number = merge_request.pr_number

            update_values: dict[str, Any] = {"status": target_status}
            if target_status == MergeStatus.FAILED:
                update_values["error"] = MERGE_ERROR_GIT_PUSH_FAILED
                update_values["completed_at"] = datetime.now(UTC)

            result = cast(
                CursorResult[Any],
                await db.execute(
                    update(MergeRequest)
                    .where(MergeRequest.id == merge_id)
                    .where(MergeRequest.status == MergeStatus.PUSHING)
                    .values(**update_values)
                ),
            )
            if result.rowcount != 1:
                logger.warning(
                    "Lost race transitioning merge request status",
                    merge_id=str(merge_id),
                    target_status=target_status.value,
                )
                raise MergeCallbackConflictError(
                    "Merge request status changed concurrently"
                )

            if target_status == MergeStatus.FINALIZING:
                await defer(db, FINALIZE_TASK, merge_id=str(merge_id))

        if status != "success":
            await self._post_comment(
                pr_number,
                "❌ Merge failed: git push workflow reported failure.",
            )

    async def finalize(self, merge_id: uuid.UUID, final_attempt: bool) -> None:
        async with get_db() as db:
            merge_request = await db.get(MergeRequest, merge_id)
            if merge_request is None or merge_request.status != MergeStatus.FINALIZING:
                return
            ctx = _FinalizeContext(
                merge_id=merge_request.id,
                pr_number=merge_request.pr_number,
                app_id=merge_request.app_id,
                target_branch=merge_request.target_branch,
                pr_head_sha=merge_request.pr_head_sha,
                collaborators=list(merge_request.collaborators),
                repo_html_url=merge_request.repo_html_url,
            )

        pr_metadata = None
        try:
            pr_details = await self._get_pr_details(ctx.pr_number)
        except Exception:
            logger.exception(
                "Failed to fetch PR metadata for finalization",
                merge_id=str(ctx.merge_id),
                pr_number=ctx.pr_number,
            )
        else:
            if pr_details:
                pr_metadata = _PrMetadata(
                    labels=list(pr_details.get("labels") or []),
                    assignees=list(pr_details.get("assignees") or []),
                    user_reviewers=list(pr_details.get("user_reviewers") or []),
                    team_reviewers=list(pr_details.get("team_reviewers") or []),
                )

        await self._finalize(replace(ctx, pr_metadata=pr_metadata), final_attempt)

    async def _finalize(self, ctx: _FinalizeContext, final_attempt: bool) -> None:
        merge_id = ctx.merge_id
        appid = ctx.app_id
        pr_number = ctx.pr_number
        errors: list[str] = []

        logger.info("Finalizing merge", merge_id=str(merge_id), appid=appid)

        try:
            if not await self._remove_collaborator(appid, "flathubbot"):
                errors.append("Failed to remove flathubbot from collaborators")

            if not await self._set_all_branch_protections(
                appid, PROTECTED_BRANCH_PATTERNS
            ):
                errors.append("Failed to set one or more branch protections")

            if not await self._add_collaborators(appid, ctx.collaborators):
                errors.append("Failed to add one or more collaborators")

            sha_ok, protected = await self._verify_branch_state(
                appid, ctx.target_branch, ctx.pr_head_sha
            )
            if not sha_ok:
                errors.append("Remote HEAD SHA verification failed")
            if not protected:
                errors.append("Branch protection verification failed")

            if ctx.pr_metadata is None:
                errors.append("Failed to fetch PR details")
            else:
                if not await self._set_labels(pr_number, ctx.pr_metadata.labels):
                    errors.append("Failed to set labels")

                if not await self._clear_pr_metadata(pr_number, ctx.pr_metadata):
                    errors.append("Failed to clear PR assignees/reviewers")

            repo_url = ctx.repo_html_url or f"https://github.com/flathub/{appid}"
            if not await self._close_and_lock_pr(pr_number, repo_url, merge_id):
                errors.append("Failed to close/lock PR")

            if errors and transient_failure.get() and not final_attempt:
                logger.warning(
                    "Retrying merge finalization",
                    merge_id=str(merge_id),
                    errors=errors,
                )
                raise GitHubUnavailable(retry_after_hint.get())

            if errors:
                await self._post_comment(
                    pr_number,
                    "⚠️ Merge finalization completed with errors. The push "
                    "succeeded but some post-merge steps require manual "
                    "intervention:\n\n" + "\n".join(f"- {e}" for e in errors),
                )
        except GitHubUnavailable:
            raise
        except Exception as err:
            logger.exception(
                "Unexpected error during merge finalization",
                merge_id=str(merge_id),
                appid=appid,
            )
            errors.append(f"Unexpected error: {err}")
            try:
                await self._post_comment(
                    pr_number,
                    "⚠️ Merge finalization aborted by an unexpected error. "
                    "The push succeeded but post-merge steps require manual "
                    f"intervention: `{err}`",
                )
            except Exception:
                logger.exception(
                    "Failed to post finalization error comment",
                    merge_id=str(merge_id),
                )

        error_msg = "; ".join(errors) if errors else None
        if error_msg:
            logger.error(
                "Merge finalization completed with errors",
                merge_id=str(merge_id),
                errors=errors,
            )
        else:
            logger.info("Merge completed successfully", merge_id=str(merge_id))

        async with get_db() as db:
            mr = await db.get(MergeRequest, merge_id, with_for_update=True)
            if mr and mr.status == MergeStatus.FINALIZING:
                mr.status = MergeStatus.FAILED if error_msg else MergeStatus.COMPLETED
                mr.error = error_msg
                mr.completed_at = datetime.now(UTC)
                await db.commit()

    async def _is_authorized(self, username: str) -> bool:
        client = get_github_client()
        response = await client.request(
            "get",
            f"https://api.github.com/orgs/flathub/teams/{REVIEWERS_TEAM}/memberships/{username}",
            context={"team": REVIEWERS_TEAM, "username": username},
            raise_for_status=False,
        )
        if not response or response.status_code != 200:
            return False
        try:
            return response.json().get("state") == "active"
        except ValueError:
            return False

    async def _get_pr_details(self, pr_number: int) -> dict[str, Any] | None:
        client = get_github_client()
        response = await client.request(
            "get",
            f"https://api.github.com/repos/{FLATHUB_REPO}/pulls/{pr_number}",
            context={"pr_number": pr_number},
        )
        if not response:
            return None

        data = response.json()
        head = data.get("head", {})
        head_repo = head.get("repo") or {}

        return {
            "state": data.get("state"),
            "head_sha": head.get("sha"),
            "fork_repo": head_repo.get("full_name"),
            "fork_branch": head.get("ref"),
            "fork_clone_url": head_repo.get("clone_url"),
            "author": data.get("user", {}).get("login"),
            "labels": [label["name"] for label in data.get("labels") or []],
            "assignees": [a["login"] for a in data.get("assignees") or []],
            "user_reviewers": [
                r["login"] for r in data.get("requested_reviewers") or []
            ],
            "team_reviewers": [t["slug"] for t in data.get("requested_teams") or []],
        }

    async def _check_repo_exists(self, appid: str) -> bool:
        client = get_github_client()
        response = await client.request(
            "get",
            f"https://api.github.com/repos/flathub/{appid}",
            context={"appid": appid},
            raise_for_status=False,
        )
        return response is not None and response.status_code == 200

    async def _has_active_merge_request(self, pr_number: int) -> bool:
        async with get_db() as db:
            result = await db.execute(
                select(MergeRequest.id).where(
                    MergeRequest.pr_number == pr_number,
                    MergeRequest.status.in_(ACTIVE_MERGE_STATUS_VALUES),
                )
            )
            return result.scalar_one_or_none() is not None

    async def _get_retryable_repo_url(self, pr_number: int, appid: str) -> str | None:
        async with get_db() as db:
            result = await db.execute(
                select(MergeRequest)
                .where(
                    MergeRequest.pr_number == pr_number,
                    MergeRequest.app_id == appid,
                )
                .order_by(MergeRequest.created_at.desc())
            )
            latest_request = result.scalars().first()

        if latest_request is None:
            return None

        if latest_request.status != MergeStatus.FAILED or latest_request.error not in (
            MERGE_ERROR_WORKFLOW_DISPATCH_FAILED,
            MERGE_ERROR_PUSH_TIMED_OUT,
        ):
            return None

        return latest_request.repo_html_url or f"https://github.com/flathub/{appid}"

    async def _create_repo(self, appid: str) -> str | None:
        client = get_github_client()

        response = await client.request(
            "post",
            "https://api.github.com/orgs/flathub/repos",
            content=json.dumps(
                {
                    "name": appid,
                    "homepage": f"https://flathub.org/apps/details/{appid}",
                    "delete_branch_on_merge": True,
                }
            ),
            context={"appid": appid},
        )
        if not response:
            return None

        return response.json().get("html_url")

    async def _dispatch_merge_workflow(self, merge_request: MergeRequest) -> None:
        client = get_github_client()
        callback_url = f"{settings.base_url}/api/merge/{merge_request.id}/callback"
        push_token = await self._create_push_token(merge_request.app_id)

        payload = {
            "ref": "main",
            "inputs": {
                "fork_url": merge_request.fork_url,
                "expected_sha": merge_request.pr_head_sha,
                "appid": merge_request.app_id,
                "target_branch": merge_request.target_branch,
                "push_token": push_token,
                "callback_url": callback_url,
                "callback_token": merge_request.callback_token,
            },
            "return_run_details": True,
        }

        response = await client.request(
            "post",
            f"https://api.github.com/repos/{MERGE_WORKFLOW_REPO}/actions/workflows/merge.yml/dispatches",
            content=json.dumps(payload),
            context={"merge_id": str(merge_request.id)},
        )

        if not response:
            raise RuntimeError("Failed to dispatch merge workflow")

        try:
            await self._store_workflow_run(merge_request.id, response)
        except Exception:
            logger.exception(
                "Failed to store merge workflow run",
                merge_id=str(merge_request.id),
            )

    async def _store_workflow_run(
        self, merge_id: uuid.UUID, response: httpx.Response
    ) -> None:
        owner, repo = MERGE_WORKFLOW_REPO.split("/")
        run_id = str(response.json()["workflow_run_id"])
        async with get_db() as db:
            await db.execute(
                update(MergeRequest)
                .where(MergeRequest.id == merge_id)
                .values(provider_data={"owner": owner, "repo": repo, "run_id": run_id})
            )

    async def _set_all_branch_protections(
        self, appid: str, patterns: tuple[str, ...]
    ) -> bool:
        try:
            return await asyncio.to_thread(
                self._set_all_branch_protections_sync, appid, patterns
            )
        except GQL_EXCEPTIONS as err:
            logger.error(
                "Failed to set branch protections",
                appid=appid,
                error=str(err),
            )
            if _is_transient_graphql_error(err):
                transient_failure.set(True)
            return False

    def _set_all_branch_protections_sync(
        self, appid: str, patterns: tuple[str, ...]
    ) -> bool:
        transport = RequestsHTTPTransport(
            url="https://api.github.com/graphql",
            headers={"Authorization": f"Bearer {settings.flathubbot_token}"},
        )
        client = Client(transport=transport, fetch_schema_from_transport=False)

        repo_data = client.execute(
            GQL_GET_BRANCH_PROTECTIONS, variable_values={"repo": appid}
        )
        if not isinstance(repo_data, dict):
            logger.error("Unexpected GraphQL response type", appid=appid)
            return False
        repository = repo_data.get("repository")
        if not isinstance(repository, dict) or not repository.get("id"):
            logger.error("GraphQL repository not found or inaccessible", appid=appid)
            return False

        existing = {
            node["pattern"] for node in repository["branchProtectionRules"]["nodes"]
        }
        for pattern in patterns:
            if pattern not in existing:
                client.execute(
                    GQL_ADD_BRANCH_PROTECTION,
                    variable_values={
                        "repositoryID": repository["id"],
                        "pattern": pattern,
                    },
                )
        return True

    async def _add_collaborators(self, appid: str, collaborators: list[str]) -> bool:
        client = get_github_client()
        teams_to_add: list[str] = ["trusted-maintainers"]

        if appid.startswith("org.kde."):
            teams_to_add.append("KDE")
        elif appid.startswith("org.gnome.") and appid.count(".") == 2:
            teams_to_add.append("GNOME")

        users = []
        for collab in collaborators:
            if collab.startswith("flathub/"):
                teams_to_add.append(collab.split("/", 1)[1])
            else:
                users.append(collab)

        success = True
        for user in dict.fromkeys(users):
            logger.info("Adding user collaborator", appid=appid, user=user)
            response = await client.request(
                "put",
                f"https://api.github.com/repos/flathub/{appid}/collaborators/{user}",
                content=json.dumps({"permission": "push"}),
                context={"appid": appid, "user": user},
            )
            if not response or response.status_code not in (201, 204):
                logger.error("Failed to add collaborator", appid=appid, user=user)
                success = False

        for team in dict.fromkeys(teams_to_add):
            logger.info("Adding team collaborator", appid=appid, team=team)
            response = await client.request(
                "put",
                f"https://api.github.com/orgs/flathub/teams/{team}/repos/flathub/{appid}",
                content=json.dumps({"permission": "push"}),
                context={"appid": appid, "team": team},
            )
            if not response or response.status_code not in (204,):
                logger.error("Failed to add team", appid=appid, team=team)
                success = False

        return success

    async def _remove_collaborator(self, appid: str, username: str) -> bool:
        client = get_github_client()
        response = await client.request(
            "delete",
            f"https://api.github.com/repos/flathub/{appid}/collaborators/{username}",
            context={"appid": appid, "username": username},
        )
        return response is not None and response.status_code == 204

    async def _verify_branch_state(
        self, appid: str, branch: str, expected_sha: str
    ) -> tuple[bool, bool]:
        client = get_github_client()
        response = await client.request(
            "get",
            f"https://api.github.com/repos/flathub/{appid}/branches/{branch}",
            context={"appid": appid, "branch": branch},
        )
        if not response or response.status_code != 200:
            return False, False

        data = response.json()
        actual_sha = data.get("commit", {}).get("sha")
        sha_ok = actual_sha == expected_sha
        if not sha_ok:
            logger.error(
                "Remote HEAD SHA mismatch",
                appid=appid,
                branch=branch,
                expected=expected_sha,
                actual=actual_sha,
            )
        return sha_ok, data.get("protected", False) is True

    async def _require_ready_build(self, pr_number: int, sha: str) -> bool:
        try:
            async with get_db() as db:
                query = (
                    select(Pipeline)
                    .where(
                        or_(
                            Pipeline.flat_manager_repo == "test",
                            Pipeline.flat_manager_repo.is_(None),
                        ),
                        Pipeline.params["repo"].as_string() == FLATHUB_REPO,
                        Pipeline.params["pr_number"].as_string() == str(pr_number),
                        Pipeline.params["sha"].as_string() == sha,
                        or_(
                            Pipeline.params["workflow_id"].as_string().is_(None),
                            Pipeline.params["workflow_id"].as_string() == "build.yml",
                        ),
                    )
                    .order_by(Pipeline.created_at.desc(), Pipeline.id.desc())
                    .limit(1)
                )
                result = await db.execute(query)
                pipeline = result.scalar_one_or_none()
        except Exception:
            logger.exception(
                "Failed to determine merge build readiness",
                pr_number=pr_number,
                sha=sha,
            )
            await self._post_comment(
                pr_number,
                f"❌ Cannot merge `{sha}`: test build readiness could not be "
                "determined. Please try again later.",
            )
            return False

        if pipeline is None:
            await self._post_comment(
                pr_number,
                f"❌ Cannot merge `{sha}`: no test build exists for this exact "
                "submission. Comment `bot, build` to request one.",
            )
            return False

        build_link = f" [Build]({pipeline.log_url})." if pipeline.log_url else ""
        state = pipeline.status.value

        if pipeline.status == PipelineStatus.COMMITTED:
            verified_sha = (pipeline.params or {}).get("verified_sha")
            if verified_sha == sha:
                return True
            await self._post_comment(
                pr_number,
                f"❌ Cannot merge `{sha}`: the newest matching build is committed, "
                "but its checkout SHA was not verified. Comment "
                "`bot, build` to request a new build.",
            )
            return False

        if pipeline.status in {
            PipelineStatus.FAILED,
            PipelineStatus.CANCELLED,
            PipelineStatus.SUPERSEDED,
            PipelineStatus.EXPIRED,
        }:
            await self._post_comment(
                pr_number,
                f"❌ Cannot merge `{sha}`: the newest matching build is "
                f"`{state}`.{build_link} Fix the failure and complete a successful "
                "rebuild.",
            )
            return False

        await self._post_comment(
            pr_number,
            f"❌ Cannot merge `{sha}`: the newest matching build is "
            f"`{state}`.{build_link} Wait until the build is ready.",
        )
        return False

    async def _set_labels(self, pr_number: int, current_labels: list[str]) -> bool:
        should_replace = "migrate-app-id" not in current_labels

        return await set_pr_labels(
            FLATHUB_REPO, pr_number, ["ready"], replace=should_replace
        )

    async def _clear_pr_metadata(
        self, pr_number: int, pr_metadata: _PrMetadata
    ) -> bool:
        client = get_github_client()
        assignees = pr_metadata.assignees
        user_reviewers = pr_metadata.user_reviewers
        team_reviewers = pr_metadata.team_reviewers

        success = True

        if assignees:
            logger.info("Removing assignees", pr_number=pr_number, assignees=assignees)
            response = await client.request(
                "delete",
                f"https://api.github.com/repos/{FLATHUB_REPO}/issues/{pr_number}/assignees",
                content=json.dumps({"assignees": assignees}),
                context={"pr_number": pr_number},
            )
            if not response or response.status_code != 200:
                logger.error("Failed to remove assignees", pr_number=pr_number)
                success = False

        if user_reviewers or team_reviewers:
            logger.info(
                "Removing review requests",
                pr_number=pr_number,
                users=user_reviewers,
                teams=team_reviewers,
            )
            response = await client.request(
                "delete",
                f"https://api.github.com/repos/{FLATHUB_REPO}/pulls/{pr_number}/requested_reviewers",
                content=json.dumps(
                    {
                        "reviewers": user_reviewers,
                        "team_reviewers": team_reviewers,
                    }
                ),
                context={"pr_number": pr_number},
            )
            if not response or response.status_code != 200:
                logger.error("Failed to remove review requests", pr_number=pr_number)
                success = False

        return success

    async def _close_and_lock_pr(
        self, pr_number: int, repo_url: str, merge_id: uuid.UUID
    ) -> bool:
        client = get_github_client()
        marker = MERGE_COMPLETE_MARKER.format(merge_id=merge_id)
        comment = f"{CLOSE_COMMENT_TEMPLATE.format(repo_url=repo_url)}\n\n{marker}"

        if not await ensure_pr_comment(FLATHUB_REPO, pr_number, marker, comment):
            logger.error("Failed to post close comment", pr_number=pr_number)
            return False

        close_response = await client.request(
            "patch",
            f"https://api.github.com/repos/{FLATHUB_REPO}/pulls/{pr_number}",
            content=json.dumps({"state": "closed"}),
            context={"pr_number": pr_number},
        )
        if not close_response or close_response.status_code != 200:
            logger.error("Failed to close PR", pr_number=pr_number)
            return False

        issue_response = await client.request(
            "get",
            f"https://api.github.com/repos/{FLATHUB_REPO}/issues/{pr_number}",
            context={"pr_number": pr_number},
        )
        already_locked = (
            issue_response is not None
            and issue_response.status_code == 200
            and issue_response.json().get("locked") is True
        )

        if not already_locked:
            lock_response = await client.request(
                "put",
                f"https://api.github.com/repos/{FLATHUB_REPO}/issues/{pr_number}/lock",
                content=json.dumps({"lock_reason": "resolved"}),
                context={"pr_number": pr_number},
            )
            if not lock_response or lock_response.status_code != 204:
                logger.error("Failed to lock PR", pr_number=pr_number)
                return False

        return True

    async def _post_comment(self, pr_number: int, comment: str) -> None:
        client = get_github_client()
        await client.request(
            "post",
            f"https://api.github.com/repos/{FLATHUB_REPO}/issues/{pr_number}/comments",
            content=json.dumps({"body": comment}),
            context={"pr_number": pr_number},
            raise_for_status=False,
        )

    async def _mark_failed(
        self,
        merge_id: uuid.UUID,
        error: str,
        repo_html_url: str | None = None,
    ) -> bool:
        async with get_db() as db:
            mr = await db.get(MergeRequest, merge_id, with_for_update=True)
            if mr is None or mr.status != MergeStatus.PUSHING:
                return False
            mr.status = MergeStatus.FAILED
            mr.error = error
            if repo_html_url and not mr.repo_html_url:
                mr.repo_html_url = repo_html_url
            mr.completed_at = datetime.now(UTC)
            await db.commit()
            return True
