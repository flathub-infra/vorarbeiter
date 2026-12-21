import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx2 as httpx
import structlog
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import InactiveRepoSnapshot
from app.utils.github import get_github_client
from app.utils.github_app import (
    RATE_LIMIT_MAX_ATTEMPTS,
    RATE_LIMIT_MAX_TOTAL_DELAY,
    SERVER_RETRIES,
    GitHubAppInstallationAuth,
    GitHubAppLegalRestrictionError,
    GitHubAppRequestError,
    InstallationAuth,
    InstallationClient,
    request_with_installation_auth,
)

logger = structlog.get_logger(__name__)

BOT_AUTHORS = {"dependabot[bot]", "flathubbot", "github-actions[bot]"}
PAGE_SIZE = 100
PR_THRESHOLD = 5
INACTIVITY_PERIOD = timedelta(days=21)
ISSUE_LABEL = "inactive repo"
ISSUE_TITLE = "Repository marked as inactive"
ISSUE_AUTHOR = "flathubbot"
REACTIVATED_COMMENT = "Repository is active again"


class InactiveRepoScanError(RuntimeError):
    pass


class GitHubLegalRestrictionError(InactiveRepoScanError):
    pass


@dataclass(frozen=True)
class InactiveRepoScanResult:
    organization: str
    scan_started_at: datetime
    scan_completed_at: datetime
    automatic_candidates: list[str]
    repositories_seen: int
    repositories_checked: int
    repositories_at_pr_threshold: int
    unobservable_repositories: list[str] = field(default_factory=list)
    default_branches: dict[str, str] = field(default_factory=dict)


class InactiveRepoScanner:
    def __init__(
        self,
        auth: InstallationAuth | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.auth = auth or GitHubAppInstallationAuth()
        self.sleep = sleep

    async def _request_json(
        self, url: str, *, params: dict[str, Any], context: dict[str, Any]
    ) -> Any:
        try:
            response = await request_with_installation_auth(
                self.auth,
                "get",
                url,
                context=context,
                sleep=self.sleep,
                server_retries=SERVER_RETRIES,
                max_rate_limit_attempts=RATE_LIMIT_MAX_ATTEMPTS,
                max_rate_limit_total_delay=RATE_LIMIT_MAX_TOTAL_DELAY,
                params=params,
            )
        except GitHubAppLegalRestrictionError as error:
            raise GitHubLegalRestrictionError(str(error)) from error
        except GitHubAppRequestError as error:
            raise InactiveRepoScanError(str(error)) from error
        try:
            return response.json()
        except ValueError as error:
            raise InactiveRepoScanError(
                f"GitHub returned invalid JSON for {url}"
            ) from error

    async def _pages(
        self, url: str, *, params: dict[str, Any], context: dict[str, Any]
    ) -> AsyncGenerator[list[Any]]:
        page = 1
        while True:
            body = await self._request_json(
                url,
                params={**params, "per_page": PAGE_SIZE, "page": page},
                context={**context, "page": page},
            )
            if not isinstance(body, list):
                raise InactiveRepoScanError(
                    f"GitHub returned an unexpected paginated response for {url}"
                )
            yield body
            if len(body) < PAGE_SIZE:
                return
            page += 1

    async def _has_bot_pr_threshold(self, organization: str, repository: str) -> bool:
        count = 0
        url = f"https://api.github.com/repos/{organization}/{repository}/pulls"
        async for page in self._pages(
            url,
            params={"state": "open"},
            context={"organization": organization, "repository": repository},
        ):
            for pull_request in page:
                try:
                    login = pull_request["user"]["login"]
                except (KeyError, TypeError) as error:
                    raise InactiveRepoScanError(
                        f"GitHub returned an unexpected pull request for {organization}/{repository}"
                    ) from error
                if not isinstance(login, str):
                    raise InactiveRepoScanError(
                        f"GitHub returned an unexpected pull request for {organization}/{repository}"
                    )
                if login in BOT_AUTHORS:
                    count += 1
                    if count >= PR_THRESHOLD:
                        return True
        return False

    async def _latest_commit_time(
        self, organization: str, repository: str, default_branch: str
    ) -> datetime | None:
        url = f"https://api.github.com/repos/{organization}/{repository}/commits"
        body = await self._request_json(
            url,
            params={"sha": default_branch, "per_page": 1},
            context={"organization": organization, "repository": repository},
        )
        if not isinstance(body, list):
            raise InactiveRepoScanError(
                f"GitHub returned an unexpected commit response for {organization}/{repository}"
            )
        if not body:
            return None
        try:
            value = body[0]["commit"]["committer"]["date"]
            commit_time = datetime.fromisoformat(value)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as error:
            raise InactiveRepoScanError(
                f"GitHub returned an unexpected commit for {organization}/{repository}"
            ) from error
        if commit_time.tzinfo is None:
            raise InactiveRepoScanError(
                f"GitHub returned a commit without a timezone for {organization}/{repository}"
            )
        return commit_time.astimezone(UTC)

    async def scan(
        self,
        organization: str = "flathub",
        scan_started_at: datetime | None = None,
    ) -> InactiveRepoScanResult:
        started_at = scan_started_at or datetime.now(UTC)
        if started_at.tzinfo is None:
            raise ValueError("scan_started_at must include a timezone")
        started_at = started_at.astimezone(UTC)
        cutoff = started_at - INACTIVITY_PERIOD
        candidates: dict[str, str] = {}
        repositories_seen = 0
        repositories_checked = 0
        repositories_at_pr_threshold = 0
        unobservable_repositories: set[str] = set()
        url = f"https://api.github.com/orgs/{organization}/repos"
        logger.info(
            "Inactive repository scan started",
            organization=organization,
            scan_started_at=started_at.isoformat(),
            cutoff=cutoff.isoformat(),
        )
        async for page in self._pages(
            url,
            params={"type": "public"},
            context={"organization": organization},
        ):
            for repository_data in page:
                repositories_seen += 1
                try:
                    name = repository_data["name"]
                    full_name = repository_data["full_name"]
                    owner = repository_data["owner"]["login"]
                    archived = repository_data["archived"]
                    private = repository_data["private"]
                except (KeyError, TypeError) as error:
                    raise InactiveRepoScanError(
                        "GitHub returned an unexpected repository response"
                    ) from error
                if (
                    not all(
                        isinstance(value, str) for value in (name, full_name, owner)
                    )
                    or not isinstance(archived, bool)
                    or not isinstance(private, bool)
                ):
                    raise InactiveRepoScanError(
                        "GitHub returned an unexpected repository response"
                    )
                if (
                    owner.casefold() != organization.casefold()
                    or full_name.casefold() != f"{organization}/{name}".casefold()
                    or private
                    or archived
                ):
                    continue
                default_branch = repository_data.get("default_branch")
                if not isinstance(default_branch, str) or not default_branch:
                    raise InactiveRepoScanError(
                        "GitHub returned an unexpected repository response"
                    )
                repositories_checked += 1
                try:
                    if not await self._has_bot_pr_threshold(organization, name):
                        continue
                    repositories_at_pr_threshold += 1
                    commit_time = await self._latest_commit_time(
                        organization, name, default_branch
                    )
                except GitHubLegalRestrictionError:
                    unobservable_repositories.add(name)
                    logger.warning(
                        "Inactive repository scan skipped legally restricted repository",
                        organization=organization,
                        repository=name,
                    )
                    continue
                if commit_time is not None and commit_time < cutoff:
                    candidates[name] = default_branch
        completed_at = datetime.now(UTC)
        result = InactiveRepoScanResult(
            organization=organization,
            scan_started_at=started_at,
            scan_completed_at=completed_at,
            automatic_candidates=sorted(candidates),
            repositories_seen=repositories_seen,
            repositories_checked=repositories_checked,
            repositories_at_pr_threshold=repositories_at_pr_threshold,
            unobservable_repositories=sorted(unobservable_repositories),
            default_branches=candidates,
        )
        logger.info(
            "Inactive repository scan completed",
            organization=organization,
            scan_completed_at=completed_at.isoformat(),
            repositories_seen=repositories_seen,
            repositories_checked=repositories_checked,
            repositories_at_pr_threshold=repositories_at_pr_threshold,
            automatic_candidates=len(candidates),
            repositories_unobservable=len(unobservable_repositories),
        )
        return result


async def publish_snapshot(db: AsyncSession, scan: InactiveRepoScanResult) -> bool:
    values = {
        "organization": scan.organization,
        "scan_started_at": scan.scan_started_at,
        "scan_completed_at": scan.scan_completed_at,
        "automatic_candidates": sorted(set(scan.automatic_candidates)),
    }
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        statement = postgresql_insert(InactiveRepoSnapshot).values(**values)
    elif dialect == "sqlite":
        statement = sqlite_insert(InactiveRepoSnapshot).values(**values)
    else:
        raise RuntimeError(f"Unsupported database dialect: {dialect}")
    statement = statement.on_conflict_do_update(
        index_elements=[InactiveRepoSnapshot.organization],
        set_={
            "scan_started_at": statement.excluded.scan_started_at,
            "scan_completed_at": statement.excluded.scan_completed_at,
            "automatic_candidates": statement.excluded.automatic_candidates,
        },
        where=InactiveRepoSnapshot.scan_started_at < statement.excluded.scan_started_at,
    )
    result = cast(
        CursorResult[Any],
        await db.execute(statement.execution_options(preserve_rowcount=True)),
    )
    return result.rowcount > 0


class FlathubbotAuth:
    async def get_client(self) -> InstallationClient:
        return get_github_client()

    def invalidate(self) -> None:
        pass


@dataclass(frozen=True)
class InactiveRepoIssueSyncResult:
    opened: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


class InactiveRepoIssueSync:
    def __init__(
        self,
        auth: InstallationAuth | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.auth = auth or FlathubbotAuth()
        self.sleep = sleep

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return await request_with_installation_auth(
            self.auth,
            method,
            f"https://api.github.com/{path}",
            context={"path": path},
            sleep=self.sleep,
            **kwargs,
        )

    async def _get_all(
        self, path: str, params: dict[str, Any], key: str | None = None
    ) -> list[Any]:
        items: list[Any] = []
        page = 1
        while True:
            response = await self._request(
                "get", path, params={**params, "per_page": PAGE_SIZE, "page": page}
            )
            body = response.json()
            batch = body[key] if key else body
            items.extend(batch)
            if len(batch) < PAGE_SIZE:
                return items
            page += 1

    async def _open(self, repo: str, default_branch: str) -> bool:
        response = await self._request(
            "get",
            f"{repo}/issues",
            params={"state": "open", "labels": ISSUE_LABEL, "creator": ISSUE_AUTHOR},
        )
        if any(issue["title"] == ISSUE_TITLE for issue in response.json()):
            return False
        collaborators = await self._get_all(
            f"{repo}/collaborators", {"affiliation": "direct", "permission": "push"}
        )
        mentions = "".join(
            f" @{collaborator['login']}"
            for collaborator in collaborators
            if collaborator["type"] != "Bot"
            and collaborator["login"] not in BOT_AUTHORS
        )
        try:
            await self._request("post", f"{repo}/labels", json={"name": ISSUE_LABEL})
        except GitHubAppRequestError as error:
            if error.status_code != 422:
                raise
        body = (
            "Automatic test builds on pull requests and external data checker "
            "runs are paused, because this "
            f"repository has {PR_THRESHOLD} or more open bot pull requests and no "
            f"commit on `{default_branch}` in {INACTIVITY_PERIOD.days} days. "
            "To request a test build, comment `bot, build` on the pull request. "
            "Merge or close the pending pull requests to reactivate it.\n\n"
            f"cc @flathub/reviewers{mentions}"
        )
        await self._request(
            "post",
            f"{repo}/issues",
            json={"title": ISSUE_TITLE, "body": body, "labels": [ISSUE_LABEL]},
        )
        return True

    async def _close(self, repo: str, number: int) -> None:
        issue = f"{repo}/issues/{number}"
        await self._request(
            "post", f"{issue}/comments", json={"body": REACTIVATED_COMMENT}
        )
        await self._request(
            "patch", issue, json={"state": "closed", "state_reason": "completed"}
        )

    async def sync(self, scan: InactiveRepoScanResult) -> InactiveRepoIssueSyncResult:
        organization = scan.organization
        keep_open = set(scan.automatic_candidates) | set(scan.unobservable_repositories)
        result = InactiveRepoIssueSyncResult()
        open_issues = await self._get_all(
            "search/issues",
            {
                "q": f'org:{organization} label:"{ISSUE_LABEL}" '
                f"author:{ISSUE_AUTHOR} is:issue is:open archived:false"
            },
            key="items",
        )
        for issue in open_issues:
            name = issue["repository_url"].rsplit("/", 1)[1]
            if name in keep_open or issue["title"] != ISSUE_TITLE:
                continue
            try:
                await self._close(f"repos/{organization}/{name}", issue["number"])
            except GitHubAppRequestError:
                logger.exception(
                    "Inactive repository issue close failed", repository=name
                )
                result.failed.append(name)
                continue
            result.closed.append(name)
        for name in scan.automatic_candidates:
            try:
                opened = await self._open(
                    f"repos/{organization}/{name}", scan.default_branches[name]
                )
            except GitHubAppRequestError:
                logger.exception(
                    "Inactive repository issue open failed", repository=name
                )
                result.failed.append(name)
                continue
            if opened:
                result.opened.append(name)
        logger.info(
            "Inactive repository issues synced",
            organization=organization,
            opened=len(result.opened),
            closed=len(result.closed),
            failed=len(result.failed),
        )
        return result
