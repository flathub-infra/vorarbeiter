import asyncio
from enum import IntEnum
from typing import Any, NotRequired, TypedDict
from urllib.parse import urlparse

import httpx2 as httpx
import structlog

logger = structlog.get_logger(__name__)

bundled_extension_prefixes = {
    "com.chowdsp.BYOD": ["org.freedesktop.LinuxAudio.Plugins.BYOD"],
    "com.thewavewarden.Odin2": ["org.freedesktop.LinuxAudio.Plugins.Odin2"],
    "net.sonobus.SonoBus": ["org.freedesktop.LinuxAudio.Plugins.SonoBus"],
    "org.guitarix.Guitarix": ["org.freedesktop.LinuxAudio.Plugins.Guitarix"],
    "org.stochas.Stochas": ["org.freedesktop.LinuxAudio.Plugins.Stochas"],
    "org.surge_synth_team.surge-xt": ["org.freedesktop.LinuxAudio.Plugins.Surge-XT"],
}


def get_flat_manager_repo(ref: str | None) -> str:
    if ref == "refs/heads/master":
        return "stable"
    elif ref == "refs/heads/beta":
        return "beta"
    elif isinstance(ref, str) and ref.startswith("refs/heads/branch/"):
        return "stable"
    else:
        return "test"


class JobStatus(IntEnum):
    NEW = 0
    STARTED = 1
    ENDED = 2
    BROKEN = 3


class JobKind(IntEnum):
    COMMIT = 0
    PUBLISH = 1
    UPDATE_REPO = 2
    REPUBLISH = 3
    CHECK = 4
    PRUNE = 5


class PublishedState(IntEnum):
    UNPUBLISHED = 0
    PUBLISHING = 1
    PUBLISHED = 2
    FAILED = 3


class RepoState(IntEnum):
    UPLOADING = 0
    COMMITTING = 1
    READY = 2
    FAILED = 3
    PURGING = 4
    PURGED = 5
    VALIDATING = 6


class CheckStatus(IntEnum):
    PENDING = 0
    PASSED = 1
    PASSED_WITH_WARNINGS = 2
    FAILED = 3
    REVIEW_REQUIRED = 4


class BuildResponse(TypedDict):
    id: int
    status: str
    repo: str
    ref: NotRequired[str]


class TokenResponse(TypedDict):
    token: str
    sub: str
    scope: list[str]


class JobResponse(TypedDict):
    id: int
    kind: JobKind
    status: JobStatus
    repo: str
    contents: str
    results: str
    log: str


class FlatManagerClient:
    def __init__(self, url: str, token: str, timeout: float = 30.0):
        self.url = url
        self.token = token
        self.headers = {"Authorization": f"Bearer {token}"}
        self.timeout = timeout
        self.client = httpx.AsyncClient()

    async def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        # Reads can safely be replayed after an upstream request timeout.
        # Mutating requests may already have taken effect, so only attempt once.
        max_attempts = 3 if method.upper() == "GET" else 1
        for attempt in range(max_attempts):
            response = await self.client.request(
                method,
                url,
                headers=self.headers,
                timeout=self.timeout,
                **kwargs,
            )
            if response.status_code != 408 or attempt == max_attempts - 1:
                break
            delay = 2**attempt
            logger.warning(
                "Flat-manager request timed out, retrying",
                url=url,
                attempt=attempt + 1,
                delay=delay,
            )
            await response.aclose()
            await asyncio.sleep(delay)
        response.raise_for_status()
        return response

    async def close(self) -> None:
        await self.client.aclose()

    async def create_build(
        self, repo: str, build_log_url: str, app_id: str | None = None
    ) -> BuildResponse:
        logger.debug("Creating build in flat-manager", repo=repo, app_id=app_id)
        try:
            response = await self._request(
                "POST",
                f"{self.url}/api/v1/build",
                json={
                    "repo": repo,
                    "build-log-url": build_log_url,
                    **({"app-id": app_id, "public-download": True} if app_id else {}),
                },
            )
            data: BuildResponse = response.json()
            logger.info(
                "Successfully created build in flat-manager",
                build_id=data["id"],
                repo=repo,
            )
            return data
        except httpx.HTTPStatusError as e:
            logger.error(
                "Failed to create build in flat-manager",
                repo=repo,
                status_code=e.response.status_code,
                response_text=e.response.text,
            )
            raise
        except Exception as e:
            logger.error(
                "Unexpected error creating build in flat-manager",
                repo=repo,
                error=str(e),
            )
            raise

    async def create_token_subset(
        self, build_id: int, app_id: str, duration: int = 24 * 60 * 60
    ) -> str:
        response = await self._request(
            "POST",
            f"{self.url}/api/v1/token_subset",
            json={
                "name": "upload",
                "sub": f"build/{build_id}",
                "scope": ["upload"],
                "prefixes": list(
                    dict.fromkeys(
                        [
                            app_id,
                            app_id.replace("-", "_"),
                            *bundled_extension_prefixes.get(app_id, []),
                        ]
                    )
                ),
                "duration": duration,
            },
        )
        data: TokenResponse = response.json()
        return data["token"]

    def get_build_url(self, build_id: int | str) -> str:
        # Handle case where build_id is already a full URL
        if isinstance(build_id, str) and build_id.startswith(("http://", "https://")):
            path_parts = urlparse(build_id).path.rstrip("/").split("/")
            if path_parts:
                numeric_id = path_parts[-1]
                return f"{self.url}/api/v1/build/{numeric_id}"
            return build_id

        return f"{self.url}/api/v1/build/{build_id}"

    def get_flatpakref_url(self, build_id: int, app_id: str) -> str:
        return f"https://dl.flathub.org/build-repo/{build_id}/{app_id}.flatpakref"

    async def commit(
        self,
        build_id: int,
        end_of_life: str | None = None,
        end_of_life_rebase: str | None = None,
    ):
        build_url = self.get_build_url(build_id)
        await self._request(
            "POST",
            f"{build_url}/commit",
            json={
                "endoflife": end_of_life,
                "endoflife_rebase": end_of_life_rebase,
            },
        )

    async def publish(self, build_id: int):
        build_url = self.get_build_url(build_id)
        await self._request("POST", f"{build_url}/publish", json={})

    async def purge(self, build_id: int):
        build_url = self.get_build_url(build_id)
        await self._request("POST", f"{build_url}/purge", json={})

    async def republish(
        self,
        repo: str,
        app_id: str,
        end_of_life: str | None = None,
        end_of_life_rebase: str | None = None,
    ) -> dict[str, Any]:
        logger.debug("Republishing app in flat-manager", repo=repo, app_id=app_id)
        try:
            response = await self._request(
                "POST",
                f"{self.url}/api/v1/repo/{repo}/republish",
                json={
                    "app": app_id,
                    "endoflife": end_of_life,
                    "endoflife_rebase": end_of_life_rebase,
                },
            )
            data = response.json()
            logger.info(
                "Successfully republished app in flat-manager",
                repo=repo,
                app_id=app_id,
            )
            return data
        except httpx.HTTPStatusError as e:
            logger.error(
                "Failed to republish in flat-manager",
                repo=repo,
                app_id=app_id,
                status_code=e.response.status_code,
                response_text=e.response.text,
            )
            raise
        except Exception as e:
            logger.error(
                "Unexpected error republishing in flat-manager",
                repo=repo,
                app_id=app_id,
                error=str(e),
            )
            raise

    async def get_build_info(self, build_id: int) -> dict[str, Any]:
        build_url = self.get_build_url(build_id)
        response = await self._request("GET", f"{build_url}/extended")
        return response.json()

    async def get_job(self, job_id: int) -> JobResponse:
        response = await self._request(
            "GET",
            f"{self.url}/api/v1/job/{job_id}",
            json={"log_offset": None},
        )
        return response.json()


_client: FlatManagerClient | None = None


def get_flat_manager_client() -> FlatManagerClient:
    global _client
    if _client is None:
        from app.config import settings

        _client = FlatManagerClient(
            url=settings.flat_manager_url,
            token=settings.flat_manager_token,
        )
    return _client
