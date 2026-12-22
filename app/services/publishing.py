from datetime import UTC, datetime
from typing import Any, cast

import httpx2 as httpx
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import Pipeline, PipelineStatus
from app.services.task_queue import defer
from app.utils.flat_manager import (
    CheckStatus,
    JobResponse,
    PublishedState,
    RepoState,
    get_flat_manager_client,
)

logger = structlog.get_logger(__name__)

PUBLISH_TASK = "app.tasks.publish_pipeline"


class PublishNotReady(Exception):
    pass


async def defer_publish(db: AsyncSession, pipeline: Pipeline) -> None:
    repo = pipeline.flat_manager_repo
    if repo not in ("stable", "beta"):
        return
    await defer(
        db,
        PUBLISH_TASK,
        lock=f"publish:{pipeline.app_id}:{repo}",
        app_id=pipeline.app_id,
        flat_manager_repo=repo,
    )


class PublishResult:
    def __init__(self) -> None:
        self.published: list[str] = []
        self.superseded: list[str] = []
        self.errors: list[dict[str, str]] = []


class PublishingService:
    def __init__(self) -> None:
        self.flat_manager = get_flat_manager_client()

    async def _create_validation_failure_issue(
        self,
        pipeline: Pipeline,
        repo_state_reason: str | None,
        checks: list[dict[str, Any]] | None,
    ) -> None:
        try:
            from app.services.github_notifier import GitHubNotifier

            github_notifier = GitHubNotifier()
            await github_notifier.create_validation_failure_issue(
                pipeline, repo_state_reason, checks
            )
        except Exception as e:
            logger.exception(
                "Failed to create GitHub issue for validation failure",
                pipeline_id=str(pipeline.id),
                build_id=pipeline.build_id,
                error=str(e),
            )

    async def publish_pipeline(self, app_id: str, flat_manager_repo: str) -> None:
        async with get_db() as db:
            query = (
                select(Pipeline)
                .where(
                    Pipeline.status == PipelineStatus.COMMITTED,
                    Pipeline.app_id == app_id,
                    Pipeline.flat_manager_repo == flat_manager_repo,
                )
                .order_by(Pipeline.id)
                .with_for_update()
            )
            group = list((await db.execute(query)).scalars())
            if not group:
                return
            result = PublishResult()
            by_ref: dict[str | None, list[Pipeline]] = {}
            for pipeline in group:
                by_ref.setdefault((pipeline.params or {}).get("ref"), []).append(
                    pipeline
                )
            for pipelines in by_ref.values():
                await self._process_pipeline_group(
                    db,
                    app_id,
                    flat_manager_repo,
                    pipelines,
                    result,
                    datetime.now(tz=UTC),
                )
            waiting = [
                str(pipeline.id)
                for pipeline in group
                if pipeline.status == PipelineStatus.COMMITTED
                and not pipeline.review_required
                and str(pipeline.id) not in result.published
            ]
        if waiting:
            raise PublishNotReady(waiting)

    async def _process_pipeline_group(
        self,
        db: AsyncSession,
        app_id: str,
        flat_manager_repo: str,
        group: list[Pipeline],
        result: PublishResult,
        now: datetime,
    ) -> None:
        sorted_pipelines = sorted(
            group,
            key=lambda p: (
                p.started_at if p.started_at else datetime.min.replace(tzinfo=UTC)
            ),
            reverse=True,
        )

        candidate = sorted_pipelines[0]
        duplicates = sorted_pipelines[1:]

        await self._handle_superseded_pipelines(duplicates, result, now)
        await self._process_candidate_pipeline(
            candidate, app_id, flat_manager_repo, result, now
        )

    async def _handle_superseded_pipelines(
        self, pipelines: list[Pipeline], result: PublishResult, now: datetime
    ) -> None:
        for pipeline in pipelines:
            if pipeline.build_id:
                published_state = await self._published_state(pipeline)
                if published_state == PublishedState.PUBLISHED:
                    await self._handle_published(pipeline, result, now)
                    continue
                if published_state in (None, PublishedState.PUBLISHING):
                    logger.info(
                        "Not superseding pipeline whose publication started",
                        pipeline_id=str(pipeline.id),
                        build_id=pipeline.build_id,
                    )
                    continue
            if pipeline.status != PipelineStatus.SUPERSEDED:
                pipeline.status = PipelineStatus.SUPERSEDED
                logger.info(
                    "Marked pipeline as SUPERSEDED",
                    pipeline_id=str(pipeline.id),
                    app_id=pipeline.app_id,
                    repo=pipeline.flat_manager_repo,
                )

            if str(pipeline.id) not in result.superseded:
                result.superseded.append(str(pipeline.id))

            if pipeline.build_id:
                await self._purge_build(pipeline.build_id, str(pipeline.id))

    async def _published_state(self, pipeline: Pipeline) -> PublishedState | None:
        try:
            build_info = await self._get_build_info(pipeline)
        except (httpx.HTTPError, ValueError):
            return None
        assert build_info is not None
        build_data = build_info["build"]
        self._update_job_ids(pipeline, build_data)
        return PublishedState(build_data["published_state"])

    async def _handle_published(
        self, pipeline: Pipeline, result: PublishResult, now: datetime
    ) -> None:
        if pipeline.publish_job_id is not None:
            logger.info(
                "Pipeline published in flat-manager, waiting for publish job",
                pipeline_id=str(pipeline.id),
                publish_job_id=pipeline.publish_job_id,
            )
        elif pipeline.status != PipelineStatus.PUBLISHED:
            logger.info(
                "Pipeline already marked as published in flat-manager",
                pipeline_id=str(pipeline.id),
                build_id=pipeline.build_id,
            )
            pipeline.status = PipelineStatus.PUBLISHED
            pipeline.published_at = now
            from app.pipelines.build import BuildPipeline

            await BuildPipeline().handle_publication(pipeline)
        if str(pipeline.id) not in result.published:
            result.published.append(str(pipeline.id))

    async def _purge_build(self, build_id: int, pipeline_id: str) -> None:
        try:
            await self.flat_manager.purge(build_id)
            logger.info(
                "Purged build for superseded pipeline",
                build_id=build_id,
                pipeline_id=pipeline_id,
            )
        except httpx.HTTPStatusError as e:
            logger.error(
                "Failed to purge build for superseded pipeline",
                build_id=build_id,
                pipeline_id=pipeline_id,
                status_code=e.response.status_code,
                response_text=e.response.text,
            )
        except Exception as e:
            logger.exception(
                "Unexpected error purging build for superseded pipeline",
                build_id=build_id,
                pipeline_id=pipeline_id,
                error=str(e),
            )

    async def _process_candidate_pipeline(
        self,
        pipeline: Pipeline,
        app_id: str,
        flat_manager_repo: str,
        result: PublishResult,
        now: datetime,
    ) -> None:
        if not pipeline.build_id:
            logger.warning(
                "Candidate Pipeline has no build_id, skipping publish",
                pipeline_id=str(pipeline.id),
                app_id=app_id,
                repo=flat_manager_repo,
            )
            result.errors.append(
                {
                    "pipeline_id": str(pipeline.id),
                    "error": "No build_id available",
                }
            )
            return

        try:
            build_info = await self._get_build_info(pipeline)
            if build_info is None:
                return

            self._update_job_ids(pipeline, build_info.get("build", {}))
            await self._handle_build_state(pipeline, build_info, result, now)

        except Exception as e:
            logger.exception(
                "Unexpected error processing candidate pipeline",
                pipeline_id=str(pipeline.id),
                error=str(e),
            )
            self._handle_build_error(pipeline, e, result)

    async def _get_build_info(self, pipeline: Pipeline) -> dict[str, Any] | None:
        try:
            assert pipeline.build_id is not None
            build_info = await self.flat_manager.get_build_info(pipeline.build_id)
            build_data = build_info.get("build", {})

            if (
                build_data.get("published_state") is None
                or build_data.get("repo_state") is None
            ):
                raise ValueError("Missing state information in flat-manager response")

            return build_info

        except httpx.RequestError as e:
            logger.error(
                "Failed to get build info from flat-manager",
                build_id=pipeline.build_id,
                error=str(e),
            )
            raise
        except httpx.HTTPStatusError as e:
            logger.error(
                "Failed to get build info from flat-manager",
                build_id=pipeline.build_id,
                status_code=e.response.status_code,
                response_text=e.response.text,
            )
            raise
        except ValueError as e:
            logger.error(
                "Failed to parse build info",
                build_id=pipeline.build_id,
                error=str(e),
            )
            raise

    def _update_job_ids(self, pipeline: Pipeline, build_data: dict[str, Any]) -> None:
        commit_job_id = build_data.get("commit_job_id")
        publish_job_id = build_data.get("publish_job_id")

        if commit_job_id is not None and pipeline.commit_job_id is None:
            pipeline.commit_job_id = commit_job_id

        if publish_job_id is not None and pipeline.publish_job_id is None:
            pipeline.publish_job_id = publish_job_id

    async def _handle_build_state(
        self,
        pipeline: Pipeline,
        build_info: dict[str, Any],
        result: PublishResult,
        now: datetime,
    ) -> None:
        build_data = build_info.get("build", {})
        checks = build_info.get("checks", [])
        published_state = PublishedState(build_data["published_state"])
        repo_state = RepoState(build_data["repo_state"])
        pipeline.review_required = any(
            check.get("status") == CheckStatus.REVIEW_REQUIRED for check in checks
        )

        if published_state == PublishedState.PUBLISHED:
            await self._handle_published(pipeline, result, now)
            return

        if published_state == PublishedState.PUBLISHING:
            logger.info(
                "Pipeline is already being published, skipping",
                pipeline_id=str(pipeline.id),
                build_id=pipeline.build_id,
            )
            return

        if published_state == PublishedState.FAILED:
            logger.warning(
                "Pipeline failed to publish in flat-manager",
                pipeline_id=str(pipeline.id),
                build_id=pipeline.build_id,
                published_state_reason=build_data.get("published_state_reason"),
            )
            pipeline.finished_at = now
            if pipeline.publish_job_id is None:
                pipeline.status = PipelineStatus.FAILED
            else:
                from app.services.job_monitor import JobMonitor

                await JobMonitor()._handle_broken_flat_manager_job(
                    pipeline, "publish", pipeline.publish_job_id, cast(JobResponse, {})
                )
            result.errors.append(
                {
                    "pipeline_id": str(pipeline.id),
                    "error": "Build failed in flat-manager: published_state FAILED",
                }
            )
            return

        if repo_state == RepoState.FAILED:
            repo_state_reason = build_data.get("repo_state_reason")
            logger.warning(
                "Pipeline failed flat-manager validation",
                pipeline_id=str(pipeline.id),
                build_id=pipeline.build_id,
                repo_state_reason=repo_state_reason,
                checks=checks,
            )
            pipeline.status = PipelineStatus.FAILED
            pipeline.finished_at = now
            await self._create_validation_failure_issue(
                pipeline, repo_state_reason, checks
            )
            result.errors.append(
                {
                    "pipeline_id": str(pipeline.id),
                    "error": "Build failed in flat-manager: repo_state FAILED",
                }
            )
            return

        if repo_state in [
            RepoState.UPLOADING,
            RepoState.COMMITTING,
            RepoState.VALIDATING,
        ]:
            logger.info(
                "Pipeline is still processing in flat-manager, skipping for this run",
                pipeline_id=str(pipeline.id),
                build_id=pipeline.build_id,
                repo_state=repo_state,
            )
            return

        if repo_state == RepoState.READY:
            await self._try_publish_build(pipeline, result, now)
            return

        if repo_state in [RepoState.PURGING, RepoState.PURGED]:
            logger.warning(
                "Pipeline build was purged in flat-manager, expiring it",
                pipeline_id=str(pipeline.id),
                build_id=pipeline.build_id,
                repo_state=repo_state,
            )
            pipeline.status = PipelineStatus.EXPIRED

    async def _try_publish_build(
        self, pipeline: Pipeline, result: PublishResult, now: datetime
    ) -> None:
        assert pipeline.build_id is not None
        logger.info(
            "Attempting to publish pipeline - RepoState is Ready",
            pipeline_id=str(pipeline.id),
            build_id=pipeline.build_id,
        )
        try:
            await self.flat_manager.publish(pipeline.build_id)
            logger.info(
                "Successfully triggered publish job via flat-manager",
                build_id=pipeline.build_id,
                pipeline_id=str(pipeline.id),
            )
            result.published.append(str(pipeline.id))

            from app.pipelines.build import BuildPipeline

            if pipeline.flat_manager_repo in ["stable", "beta"]:
                from app.services.github_notifier import GitHubNotifier

                github_notifier = GitHubNotifier()
            else:
                github_notifier = None

            await BuildPipeline.fetch_and_store_job_id(
                pipeline, self.flat_manager, "publish", github_notifier
            )

        except httpx.HTTPStatusError as e:
            logger.warning(
                "Failed to publish build",
                build_id=pipeline.build_id,
                pipeline_id=str(pipeline.id),
                status_code=e.response.status_code,
                response_text=e.response.text,
            )
            result.errors.append(
                {
                    "pipeline_id": str(pipeline.id),
                    "error": f"Publish failed: HTTP {e.response.status_code} - {e.response.text}",
                }
            )
        except Exception as e:
            logger.exception(
                "Unexpected error while publishing build",
                build_id=pipeline.build_id,
                pipeline_id=str(pipeline.id),
                error=str(e),
            )
            result.errors.append(
                {
                    "pipeline_id": str(pipeline.id),
                    "error": f"Unexpected error during publish: {e!s}",
                }
            )

    def _handle_build_error(
        self, pipeline: Pipeline, error: Exception, result: PublishResult
    ) -> None:
        if isinstance(error, httpx.RequestError):
            result.errors.append(
                {
                    "pipeline_id": str(pipeline.id),
                    "error": f"flat-manager communication error: {error}",
                }
            )
        elif isinstance(error, httpx.HTTPStatusError):
            result.errors.append(
                {
                    "pipeline_id": str(pipeline.id),
                    "error": f"flat-manager API error: {error.response.status_code}",
                }
            )
        elif isinstance(error, ValueError):
            result.errors.append(
                {
                    "pipeline_id": str(pipeline.id),
                    "error": f"flat-manager response error: {error}",
                }
            )
        else:
            result.errors.append(
                {
                    "pipeline_id": str(pipeline.id),
                    "error": f"Unexpected error: {error}",
                }
            )
