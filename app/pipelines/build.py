import hashlib
import secrets
import uuid
from datetime import UTC, datetime
from typing import Any, Literal, cast

import httpx2 as httpx
import sentry_sdk
import structlog
from pydantic import BaseModel
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import Pipeline, PipelineStatus, PipelineTrigger
from app.services import github_actions_service
from app.services.build_diagnosis import enqueue_diagnosis
from app.services.github_actions import GitHubActionsService
from app.services.github_notifier import GitHubNotifier
from app.services.task_queue import defer
from app.utils.flat_manager import (
    FlatManagerClient,
    get_flat_manager_client,
    get_flat_manager_repo,
)
from app.utils.github import (
    get_github_client,
    normalize_git_oid,
    update_commit_status,
    validate_pipeline_commit_params,
)
from app.utils.github_oidc import is_token_for_run

logger = structlog.get_logger(__name__)

UPLOAD_TOKEN_DURATION = 4 * 60 * 60


class CallbackData(BaseModel):
    status: str | None = None
    log_url: str | None = None
    app_id: str | None = None
    verified_sha: str | None = None
    end_of_life: str | None = None
    end_of_life_rebase: str | None = None
    build_pipeline_id: str | None = None
    status_code: str | None = None
    timestamp: str | None = None
    result_url: str | None = None
    message: str | None = None
    cost: float | None = None


app_build_types = {
    "io.github.ungoogled_software.ungoogled_chromium": "large",
    "org.chromium.Chromium": "large",
    "com.adamcake.Bolt": "large",
    "org.libreoffice.LibreOffice": "large",
    "org.freecad.FreeCAD": "large",
    "org.freedesktop.LinuxAudio.Plugins.ChowDSP-Plugins": "large",
    "org.paraview.ParaView": "large",
    "com.bambulab.BambuStudio": "large",
    "org.gnome.Fractal": "large",
    "com.pot_app.pot": "large",
    "org.mamedev.MAME": "large",
    "org.catacombing.kumo": "large",
    "io.qt.qtwebengine.BaseApp": "large",
    "com.collaboraoffice.Office": "large",
    "org.freedesktop.Sdk.Extension.llvm22": "large",
    "org.kicad.KiCad": "large",
    "fi.csc.Elmer": "large",
}

FAST_BUILD_P90_THRESHOLD_MINUTES = 20.0
FAST_BUILD_MIN_BUILDS = 3
FAST_BUILD_LOOKBACK_DAYS = 90
SPOT_BUILD_TYPES = ("medium", "large")
PR_BUILD_DEBOUNCE_SECONDS = 300
AutoRetryOutcome = Literal["started", "queued", "failed", "superseded", "duplicate"]
BUILD_FINISHED_TASK = "app.tasks.build_finished"
REPROCHECK_RETRY_TASK = "app.tasks.retry_reprocheck"
START_PENDING_TASK = "app.tasks.start_pending_builds"
START_DEBOUNCED_TASK = "app.tasks.start_debounced_build"
BUILD_FINISHED_NOTIFIED_KEY = "build_finished_notified"


async def get_app_p90_build_time(db: AsyncSession, app_id: str) -> float | None:
    query = text("""
        SELECT PERCENTILE_CONT(0.9) WITHIN GROUP (
            ORDER BY EXTRACT(EPOCH FROM (finished_at - started_at))/60
        ) as p90_min
        FROM pipeline
        WHERE app_id = :app_id
          AND status IN ('published', 'succeeded', 'committed', 'publishing')
          AND finished_at IS NOT NULL
          AND started_at IS NOT NULL
          AND (params->>'build_type' IS NULL OR params->>'build_type' != 'large')
          AND (params->>'workflow_id' IS NULL OR params->>'workflow_id' != 'reprocheck.yml')
          AND started_at > NOW() - INTERVAL '1 day' * :lookback_days
        HAVING COUNT(*) >= :min_builds
    """)
    result = await db.execute(
        query,
        {
            "app_id": app_id,
            "min_builds": FAST_BUILD_MIN_BUILDS,
            "lookback_days": FAST_BUILD_LOOKBACK_DAYS,
        },
    )
    row = result.first()
    if row is None or row[0] is None:
        return None
    return float(row[0])


async def determine_build_type(db: AsyncSession, app_id: str) -> str:
    if app_id in app_build_types:
        return app_build_types[app_id]

    p90 = await get_app_p90_build_time(db, app_id)
    if p90 is None or p90 <= FAST_BUILD_P90_THRESHOLD_MINUTES:
        return "default"

    return "medium"


async def defer_start_pending(db: AsyncSession | None = None) -> None:
    if db is None:
        async with get_db() as own:
            await defer_start_pending(own)
        return
    await defer(db, START_PENDING_TASK, lock="start-pending")


async def advisory_xact_lock(db: AsyncSession, name: str) -> None:
    if db.get_bind().dialect.name == "sqlite":
        return
    key = int.from_bytes(hashlib.sha256(name.encode()).digest()[:8], "big", signed=True)
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def _is_already_committed(response: httpx.Response) -> bool:
    if response.status_code != 400:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return (
        isinstance(body, dict)
        and body.get("error-type") == "wrong-repo-state"
        and body.get("current-state") in ("committing", "ready")
    )


async def _validate_and_prepare_callback(
    validator_class: type,
    callback_data: dict[str, Any],
    pipeline_id: uuid.UUID,
    db: AsyncSession,
) -> tuple[Pipeline, CallbackData, str]:
    validator = validator_class()
    parsed_data = validator.validate_and_parse(callback_data)
    assert parsed_data.status is not None

    pipeline = await db.get(Pipeline, pipeline_id)
    if not pipeline:
        raise ValueError(f"Pipeline {pipeline_id} not found")

    if pipeline.status in [
        PipelineStatus.SUCCEEDED,
        PipelineStatus.FAILED,
        PipelineStatus.COMMITTED,
        PipelineStatus.PUBLISHING,
        PipelineStatus.PUBLISHED,
        PipelineStatus.CANCELLED,
        PipelineStatus.SUPERSEDED,
        PipelineStatus.EXPIRED,
    ]:
        raise ValueError("Pipeline status already finalized")

    status_value = parsed_data.status.lower()
    if status_value not in ["success", "failure", "cancelled"]:
        raise ValueError("status must be 'success', 'failure', or 'cancelled'")

    return pipeline, parsed_data, status_value


async def cancel_pipeline(
    pipeline_id: uuid.UUID,
    build_id: int | None,
    provider_data: dict[str, Any] | None,
    flat_manager: FlatManagerClient,
    github_actions: GitHubActionsService | None = None,
) -> None:
    if build_id:
        try:
            await flat_manager.purge(build_id)
            logger.info(
                "Purged build for cancelled pipeline",
                build_id=build_id,
                pipeline_id=str(pipeline_id),
            )
        except Exception as e:
            logger.exception(
                "Failed to purge build for cancelled pipeline",
                build_id=build_id,
                pipeline_id=str(pipeline_id),
                error=str(e),
            )

    provider_data_dict = provider_data or {}
    run_id = provider_data_dict.get("run_id")
    if run_id and github_actions:
        try:
            await github_actions.cancel(str(pipeline_id), provider_data_dict)
            logger.info(
                "Cancelled GitHub Actions run for cancelled pipeline",
                run_id=run_id,
                pipeline_id=str(pipeline_id),
            )
        except Exception as e:
            logger.exception(
                "Failed to cancel GitHub Actions run",
                run_id=run_id,
                pipeline_id=str(pipeline_id),
                error=str(e),
            )


class BuildPipeline:
    def __init__(self):
        self.provider = github_actions_service
        self.flat_manager = get_flat_manager_client()

    @staticmethod
    def is_spot_build_type(build_type: str | None) -> bool:
        return build_type in SPOT_BUILD_TYPES

    @staticmethod
    async def fetch_and_store_job_id(
        pipeline: Pipeline,
        flat_manager: FlatManagerClient,
        job_type: Literal["commit", "publish"],
        github_notifier: GitHubNotifier | None = None,
        db=None,
    ) -> bool:
        if not pipeline.build_id:
            return False

        job_id_field = f"{job_type}_job_id"
        status_message = (
            "Committing build..." if job_type == "commit" else "Publishing build..."
        )

        try:
            build_info = await flat_manager.get_build_info(pipeline.build_id)
            build_data = build_info.get("build", {})
            job_id = build_data.get(job_id_field)

            if job_id and not getattr(pipeline, job_id_field):
                setattr(pipeline, job_id_field, job_id)
                logger.info(
                    f"Stored {job_type} job ID",
                    **{job_id_field: job_id, "pipeline_id": str(pipeline.id)},
                )

                if db:
                    await db.commit()

                if github_notifier and pipeline.flat_manager_repo in ["stable", "beta"]:
                    await github_notifier.notify_flat_manager_job_status(
                        pipeline, job_type, job_id, "pending", status_message
                    )

                if (
                    github_notifier
                    and pipeline.params.get("pr_number")
                    and job_type == "commit"
                ):
                    await github_notifier.notify_build_status(
                        pipeline,
                        "committing",
                        log_url=f"{settings.flat_manager_url}/status/{job_id}",
                    )

                return True
        except Exception as e:
            logger.exception(
                f"Failed to fetch {job_type} job ID",
                pipeline_id=str(pipeline.id),
                error=str(e),
            )

        return False

    async def create_pipeline(
        self,
        app_id: str,
        params: dict[str, Any],
        actor: str | None = None,
    ) -> Pipeline:
        validated_params = validate_pipeline_commit_params(params)
        async with get_db() as db:
            pipeline = Pipeline(
                app_id=app_id,
                params=validated_params,
                actor=actor,
                provider_data={},
            )
            db.add(pipeline)
            await db.flush()
            start_after = validated_params.get("start_after")
            if start_after is not None and start_after > datetime.now(UTC).timestamp():
                await defer(
                    db,
                    START_DEBOUNCED_TASK,
                    lock=f"debounce:{pipeline.id}",
                    schedule_at=datetime.fromtimestamp(start_after, UTC),
                    pipeline_id=str(pipeline.id),
                )
            await db.commit()
            return pipeline

    async def _prepare_pipeline_metadata(
        self,
        db: AsyncSession,
        pipeline: Pipeline,
    ) -> tuple[str, str]:
        params = dict(pipeline.params or {})
        stored_build_type = params.get("build_type")
        if stored_build_type is None:
            build_type = await determine_build_type(db, pipeline.app_id)
            params["build_type"] = build_type
        else:
            build_type = str(stored_build_type)

        pipeline.params = params

        flat_manager_repo = pipeline.flat_manager_repo
        if flat_manager_repo is None:
            flat_manager_repo = get_flat_manager_repo(params.get("ref"))
            pipeline.flat_manager_repo = flat_manager_repo

        return build_type, flat_manager_repo

    async def prepare_pipeline_for_start(
        self,
        pipeline_id: uuid.UUID,
    ) -> Pipeline:
        async with get_db() as db:
            pipeline = await db.get(Pipeline, pipeline_id)
            if not pipeline:
                raise ValueError(f"Pipeline {pipeline_id} not found")

            await self._prepare_pipeline_metadata(db, pipeline)
            await db.commit()
            return pipeline

    async def _count_running_spot_builds(self, db: AsyncSession) -> int:
        result = await db.execute(
            select(func.count())
            .select_from(Pipeline)
            .where(
                Pipeline.status == PipelineStatus.RUNNING,
                Pipeline.params["build_type"].as_string().in_(SPOT_BUILD_TYPES),
            )
        )
        return int(result.scalar() or 0)

    async def _can_start_test_spot_build(self, db: AsyncSession) -> bool:
        if settings.max_concurrent_builds == 0:
            return True

        running_spot_builds = await self._count_running_spot_builds(db)
        return running_spot_builds < settings.max_concurrent_builds

    @staticmethod
    def _is_debouncing(pipeline: Pipeline) -> bool:
        start_after = (pipeline.params or {}).get("start_after")
        return start_after is not None and start_after > datetime.now(UTC).timestamp()

    @staticmethod
    def _request_order(pipeline: Pipeline) -> tuple[float, uuid.UUID]:
        start_after = (pipeline.params or {}).get("start_after")
        if start_after is not None:
            return start_after - PR_BUILD_DEBOUNCE_SECONDS, pipeline.id
        created_at = pipeline.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        return created_at.timestamp(), pipeline.id

    async def cancel_pending_pr_builds(self, git_repo: str, pr_number: int) -> None:
        async with get_db() as db:
            result = await db.execute(
                select(Pipeline)
                .where(
                    Pipeline.status == PipelineStatus.PENDING,
                    Pipeline.triggered_by == PipelineTrigger.WEBHOOK,
                    Pipeline.params["repo"].as_string() == git_repo,
                    Pipeline.params["ref"].as_string() == f"refs/pull/{pr_number}/head",
                    Pipeline.params["action"]
                    .as_string()
                    .in_(("opened", "synchronize", "reopened", "ready_for_review")),
                )
                .order_by(Pipeline.id)
                .with_for_update()
            )
            for pipeline in result.scalars():
                pipeline.status = PipelineStatus.CANCELLED
                pipeline.finished_at = datetime.now(tz=UTC)
            await db.commit()

    async def supersede_conflicting_test_pipelines(
        self, pipeline_id: uuid.UUID
    ) -> None:
        async with get_db() as db:
            pipeline = await db.get(Pipeline, pipeline_id)
            if not pipeline:
                raise ValueError(f"Pipeline {pipeline_id} not found")

            if pipeline.flat_manager_repo != "test":
                return

            ref = (pipeline.params or {}).get("ref")
            if not ref:
                return

            result = await db.execute(
                select(Pipeline)
                .where(
                    Pipeline.app_id == pipeline.app_id,
                    Pipeline.params["ref"].as_string() == ref,
                    (Pipeline.id == pipeline_id)
                    | Pipeline.status.in_(
                        [PipelineStatus.RUNNING, PipelineStatus.PENDING]
                    ),
                )
                .order_by(Pipeline.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            locked = list(result.scalars())
            pipeline = next((row for row in locked if row.id == pipeline_id), None)
            if not pipeline:
                raise ValueError(f"Pipeline {pipeline_id} not found")
            if pipeline.status != PipelineStatus.PENDING:
                return

            if (pipeline.params or {}).get("start_after") is not None:
                newer = [
                    row
                    for row in locked
                    if row.id != pipeline_id
                    and (row.params or {}).get("start_after") is not None
                    and row.status in (PipelineStatus.RUNNING, PipelineStatus.PENDING)
                    and self._request_order(row) > self._request_order(pipeline)
                ]
                if newer:
                    pipeline.status = PipelineStatus.SUPERSEDED
                    await db.commit()
                    return

            conflicting = [row for row in locked if row.id != pipeline_id]
            interrupted = [
                row
                for row in conflicting
                if row.status == PipelineStatus.RUNNING
                and (row.params or {}).get("pr_number")
            ]
            await self._supersede_conflicting_pipelines(
                db=db,
                pipeline=pipeline,
                flat_manager_repo="test",
                conflicting=conflicting,
            )
            await db.commit()

        for row in interrupted:
            try:
                await GitHubNotifier().handle_build_superseded(row)
            except Exception:
                logger.exception(
                    "Failed to report superseded build", pipeline_id=str(row.id)
                )

    async def should_queue_test_build(self, pipeline_id: uuid.UUID) -> bool:
        """Check if a test spot build should be queued instead of started immediately.

        Returns True if the build should be queued (not started immediately).
        Returns False for non-test builds or non-spot test builds.
        """
        async with get_db() as db:
            pipeline = await db.get(Pipeline, pipeline_id)
            if not pipeline:
                raise ValueError(f"Pipeline {pipeline_id} not found")

            if pipeline.flat_manager_repo != "test":
                return False

            if self._is_debouncing(pipeline):
                return True

            if not self.is_spot_build_type((pipeline.params or {}).get("build_type")):
                return False

            return not await self._can_start_test_spot_build(db)

    async def _supersede_conflicting_pipelines(
        self,
        db: AsyncSession,
        pipeline: Pipeline,
        flat_manager_repo: str,
        conflicting: list[Pipeline] | None = None,
    ) -> None:
        if conflicting is None:
            query = select(Pipeline).where(
                Pipeline.app_id == pipeline.app_id,
                Pipeline.status.in_([PipelineStatus.RUNNING, PipelineStatus.PENDING]),
                Pipeline.id != pipeline.id,
                Pipeline.created_at < pipeline.created_at,
                Pipeline.params["ref"].as_string()
                == (pipeline.params or {}).get("ref"),
            )

            if flat_manager_repo not in ["stable", "beta"]:
                return
            query = query.where(Pipeline.flat_manager_repo == flat_manager_repo)
            result = await db.execute(query)
            conflicting = list(result.scalars().all())
        for old_pipeline in conflicting:
            old_pipeline.status = PipelineStatus.SUPERSEDED
            logger.info(
                "Superseded conflicting pipeline at start time",
                superseded_pipeline_id=str(old_pipeline.id),
                new_pipeline_id=str(pipeline.id),
                app_id=pipeline.app_id,
                flat_manager_repo=flat_manager_repo,
            )
            await cancel_pipeline(
                old_pipeline.id,
                old_pipeline.build_id,
                old_pipeline.provider_data,
                self.flat_manager,
                github_actions=GitHubActionsService(),
            )

    async def start_pipeline(
        self,
        pipeline_id: uuid.UUID,
    ) -> Pipeline:
        async with get_db() as db:
            pipeline = await db.get(Pipeline, pipeline_id)
            if not pipeline:
                raise ValueError(f"Pipeline {pipeline_id} not found")
            repo = pipeline.flat_manager_repo or get_flat_manager_repo(
                (pipeline.params or {}).get("ref")
            )
            if repo in ["stable", "beta"]:
                await advisory_xact_lock(db, f"start-pipeline:{pipeline.app_id}:{repo}")
            await db.refresh(pipeline, with_for_update=True)

            if pipeline.status != PipelineStatus.PENDING:
                raise ValueError(f"Pipeline {pipeline_id} is not in PENDING state")

            if self._is_debouncing(pipeline):
                raise ValueError(
                    f"Pipeline {pipeline_id} is waiting for the PR build debounce"
                )

            params = dict(pipeline.params or {})
            stored_build_type = params.get("build_type")
            flat_manager_repo = pipeline.flat_manager_repo
            if stored_build_type is None or flat_manager_repo is None:
                build_type, flat_manager_repo = await self._prepare_pipeline_metadata(
                    db, pipeline
                )
            else:
                build_type = str(stored_build_type)
            if (
                flat_manager_repo == "test"
                and self.is_spot_build_type(build_type)
                and settings.max_concurrent_builds > 0
            ):
                await advisory_xact_lock(db, "spot-capacity")
                if not await self._can_start_test_spot_build(db):
                    return pipeline

            pipeline.status = PipelineStatus.RUNNING
            pipeline.started_at = datetime.now(tz=UTC)

            if flat_manager_repo in ["stable", "beta"]:
                await self._supersede_conflicting_pipelines(
                    db, pipeline, flat_manager_repo
                )

            workflow_id = pipeline.params.get("workflow_id", "build.yml")

            requires_flat_manager = workflow_id != "reprocheck.yml"

            build_log_url = f"{settings.base_url}/api/pipelines/{pipeline.id}/log_url"

            upload_token = None
            if requires_flat_manager:
                try:
                    build_data = await self.flat_manager.create_build(
                        repo=flat_manager_repo,
                        build_log_url=build_log_url,
                        app_id=None
                        if pipeline.app_id == "flathub"
                        else pipeline.app_id,
                    )

                    build_id = build_data.get("id")
                    if build_id is None:
                        raise ValueError(
                            "Failed to get build ID from flat-manager response"
                        )

                    pipeline.build_id = build_id

                    if pipeline.app_id != "flathub":
                        upload_token = await self.flat_manager.create_token_subset(
                            build_id=build_id, app_id=pipeline.app_id
                        )
                except Exception as e:
                    logger.exception(
                        "Failed to create build in flat-manager",
                        pipeline_id=str(pipeline.id),
                        error=str(e),
                    )
                    raise ValueError(f"Failed to create build in flat-manager: {e!s}")

            inputs = {
                "app_id": pipeline.app_id,
                "git_ref": pipeline.params.get("ref", "master"),
                "callback_url": f"{settings.base_url}/api/pipelines/{pipeline.id}/callback",
                "callback_token": pipeline.callback_token,
                "build_type": build_type,
                "spot": "true" if pipeline.params.get("use_spot", True) else "false",
                "pr_target_branch": pipeline.params.get("pr_target_branch", "master"),
            }

            if workflow_id == "build.yml" and (
                (pipeline.params or {}).get("repo") == "flathub/flathub"
                and (pipeline.params or {}).get("pr_number") is not None
            ):
                inputs["expected_submission_sha"] = pipeline.params.get("sha", "")

            if requires_flat_manager:
                assert pipeline.build_id is not None
                inputs.update(
                    {
                        "build_url": self.flat_manager.get_build_url(pipeline.build_id),
                        "flat_manager_repo": flat_manager_repo,
                    }
                )
                if upload_token:
                    inputs["flat_manager_token"] = upload_token

            if workflow_id == "reprocheck.yml":
                build_pipeline_id = pipeline.params.get("build_pipeline_id")
                if build_pipeline_id:
                    inputs["build_pipeline_id"] = build_pipeline_id

            job_data = {
                "app_id": pipeline.app_id,
                "job_type": "build",
                "params": {
                    "owner": "flathub-infra",
                    "repo": "vorarbeiter",
                    "workflow_id": workflow_id,
                    "ref": "main",
                    "inputs": inputs,
                },
            }

            provider_result = await self.provider.dispatch(
                str(pipeline.id), str(pipeline.id), job_data
            )

            pipeline.provider_data = provider_result

            await db.commit()
            return pipeline

    async def start_pending_builds(self) -> list[uuid.UUID]:
        now = datetime.now(UTC).timestamp()
        query = (
            select(Pipeline.id, Pipeline.params["build_type"].as_string())
            .where(
                Pipeline.status == PipelineStatus.PENDING,
                Pipeline.flat_manager_repo == "test",
                (
                    Pipeline.params["build_type"].as_string().in_(SPOT_BUILD_TYPES)
                    | Pipeline.params["start_after"].as_float().isnot(None)
                ),
                (
                    Pipeline.params["start_after"].as_float().is_(None)
                    | (Pipeline.params["start_after"].as_float() <= now)
                ),
            )
            .order_by(Pipeline.created_at, Pipeline.id)
        )
        async with get_db() as db:
            remaining_capacity = None
            if settings.max_concurrent_builds > 0:
                remaining_capacity = max(
                    settings.max_concurrent_builds
                    - await self._count_running_spot_builds(db),
                    0,
                )
            rows = (await db.execute(query)).all()

        started_pipeline_ids: list[uuid.UUID] = []
        for pending_pipeline_id, build_type in rows:
            is_spot = self.is_spot_build_type(build_type)
            if is_spot and remaining_capacity == 0:
                continue
            try:
                started_pipeline = await self.start_pipeline(pending_pipeline_id)
                if started_pipeline.status != PipelineStatus.RUNNING:
                    continue
                started_pipeline_ids.append(started_pipeline.id)
                if is_spot and remaining_capacity is not None:
                    remaining_capacity -= 1
            except ValueError:
                logger.info(
                    "Skipping pending pipeline that is no longer startable",
                    pipeline_id=str(pending_pipeline_id),
                )
            except Exception as e:
                logger.exception(
                    "Failed to start queued pipeline",
                    error=str(e),
                    pipeline_id=str(pending_pipeline_id),
                )

        return started_pipeline_ids

    async def start_debounced_build(self, pipeline_id: uuid.UUID) -> None:
        async with get_db() as db:
            pipeline = await db.get(Pipeline, pipeline_id, with_for_update=True)
            if pipeline is None or pipeline.status != PipelineStatus.PENDING:
                return
            start_after = (pipeline.params or {}).get("start_after")
            if start_after is not None and start_after > datetime.now(UTC).timestamp():
                await defer(
                    db,
                    START_DEBOUNCED_TASK,
                    lock=f"debounce:{pipeline_id}",
                    schedule_at=datetime.fromtimestamp(start_after, UTC),
                    pipeline_id=str(pipeline_id),
                )
                return
            await defer_start_pending(db)

    async def handle_metadata_callback(
        self,
        pipeline_id: uuid.UUID,
        callback_data: dict[str, Any],
    ) -> tuple[Pipeline, dict[str, Any]]:
        from app.services.callback import MetadataCallbackValidator

        validator = MetadataCallbackValidator()
        parsed_data = validator.validate_and_parse(callback_data)

        async with get_db() as db:
            pipeline = await db.get(Pipeline, pipeline_id)
            if not pipeline:
                raise ValueError(f"Pipeline {pipeline_id} not found")

            updates: dict[str, Any] = {}

            if pipeline.app_id == "flathub" and parsed_data.app_id:
                pipeline.app_id = parsed_data.app_id
                updates["app_id"] = pipeline.app_id
            if parsed_data.verified_sha:
                expected_sha = (pipeline.params or {}).get("sha")
                if parsed_data.verified_sha != expected_sha:
                    raise ValueError(
                        "Verified checkout SHA does not match the pipeline submission SHA"
                    )
                params = dict(pipeline.params or {})
                params["verified_sha"] = parsed_data.verified_sha
                pipeline.params = params
                updates["verified_sha"] = parsed_data.verified_sha

            if parsed_data.end_of_life:
                pipeline.end_of_life = parsed_data.end_of_life
                updates["end_of_life"] = pipeline.end_of_life

            if parsed_data.end_of_life_rebase:
                pipeline.end_of_life_rebase = parsed_data.end_of_life_rebase
                updates["end_of_life_rebase"] = pipeline.end_of_life_rebase

            if (
                parsed_data.app_id
                and (pipeline.params or {}).get("repo") == "flathub/flathub"
            ):
                if parsed_data.app_id != pipeline.app_id:
                    raise ValueError("App ID does not match the pipeline app ID")
                assert pipeline.build_id is not None
                updates[
                    "flat_manager_token"
                ] = await self.flat_manager.create_token_subset(
                    build_id=pipeline.build_id, app_id=pipeline.app_id
                )

            await db.commit()
            return pipeline, updates

    async def handle_log_url_callback(
        self,
        pipeline_id: uuid.UUID,
        callback_data: dict[str, Any],
    ) -> tuple[Pipeline, dict[str, Any]]:
        from app.services.callback import LogUrlCallbackValidator

        validator = LogUrlCallbackValidator()
        parsed_data = validator.validate_and_parse(callback_data)
        assert parsed_data.log_url is not None

        async with get_db() as db:
            pipeline = await db.get(Pipeline, pipeline_id)
            if not pipeline:
                raise ValueError(f"Pipeline {pipeline_id} not found")

            if pipeline.log_url:
                raise ValueError("Log URL already set")

            updates: dict[str, Any] = {}
            pipeline.log_url = parsed_data.log_url
            updates["log_url"] = pipeline.log_url

            provider_data = dict(pipeline.provider_data or {})

            try:
                run_id = parsed_data.log_url.rstrip("/").split("/")[-1]
                provider_data.setdefault("run_id", run_id)
                pipeline.provider_data = provider_data
            except (IndexError, AttributeError):
                logger.warning(
                    "Failed to extract run_id from log_url",
                    log_url=parsed_data.log_url,
                    pipeline_id=str(pipeline_id),
                )

            await db.commit()

            if pipeline.status == PipelineStatus.CANCELLED:
                run_id = provider_data.get("run_id")
                if run_id:
                    try:
                        github_actions = GitHubActionsService()
                        await github_actions.cancel(str(pipeline.id), provider_data)
                        logger.info(
                            "Cancelled GitHub Actions run for already-cancelled pipeline",
                            run_id=run_id,
                            pipeline_id=str(pipeline_id),
                        )
                    except Exception as e:
                        logger.exception(
                            "Failed to cancel GitHub Actions run for cancelled pipeline",
                            run_id=run_id,
                            pipeline_id=str(pipeline_id),
                            error=str(e),
                        )
                return pipeline, updates

            github_notifier = GitHubNotifier()
            await github_notifier.handle_build_started(pipeline, parsed_data.log_url)

            return pipeline, updates

    async def _detect_infrastructure_cancellation(
        self, pipeline: Pipeline, status_value: str
    ) -> bool:
        if status_value not in ["failure", "cancelled"]:
            return False
        try:
            return await GitHubActionsService().check_run_was_cancelled(
                pipeline.provider_data
            )
        except Exception as e:
            logger.exception(
                "Failed to check if build was cancelled",
                pipeline_id=str(pipeline.id),
                error=str(e),
            )
            return False

    async def _should_auto_retry(self, pipeline: Pipeline) -> bool:
        params = pipeline.params or {}
        if params.get("repo") == "flathub/flathub":
            return False
        if not params.get("pr_number"):
            return False
        if params.get("workflow_id", "build.yml") != "build.yml":
            return False
        if settings.ff_disable_test_builds:
            return False
        if not await self._pr_accepts_retry(pipeline):
            return False
        return not await self._has_active_or_newer_pipeline(pipeline)

    async def _pr_accepts_retry(self, pipeline: Pipeline) -> bool:
        params = pipeline.params or {}
        repo = params.get("repo")
        try:
            response = await get_github_client().request(
                "get",
                f"https://api.github.com/repos/{repo}/pulls/{params.get('pr_number')}",
                context={"repo": repo, "pr_number": params.get("pr_number")},
            )
            if response is None:
                return False
            data = response.json()
            if not isinstance(data, dict):
                return False
            head = data.get("head") or {}
            return (
                data.get("state") == "open"
                and not data.get("draft")
                and normalize_git_oid(head.get("sha")) == params.get("sha")
            )
        except Exception:
            logger.exception(
                "Failed to fetch pull request for auto-retry",
                pipeline_id=str(pipeline.id),
            )
            return False

    async def _has_active_or_newer_pipeline(self, pipeline: Pipeline) -> bool:
        params = pipeline.params or {}
        async with get_db() as db:
            newer = await db.scalar(
                select(Pipeline.id)
                .where(
                    Pipeline.params["repo"].as_string() == params.get("repo"),
                    Pipeline.params["ref"].as_string() == params.get("ref"),
                    or_(
                        Pipeline.created_at > pipeline.created_at,
                        Pipeline.status.in_(
                            [PipelineStatus.PENDING, PipelineStatus.RUNNING]
                        ),
                    ),
                )
                .limit(1)
            )
        return newer is not None

    @staticmethod
    async def _find_auto_retry(pipeline_id: uuid.UUID) -> Pipeline | None:
        async with get_db() as db:
            return await db.scalar(
                select(Pipeline)
                .where(Pipeline.params["auto_retry_of"].as_string() == str(pipeline_id))
                .order_by(Pipeline.created_at.desc())
                .limit(1)
            )

    async def _retry_on_demand(self, pipeline: Pipeline) -> AutoRetryOutcome:
        existing = await self._find_auto_retry(pipeline.id)
        if existing is not None and existing.status != PipelineStatus.PENDING:
            return "duplicate"
        params = {
            key: value
            for key, value in (pipeline.params or {}).items()
            if key
            not in (
                "infra_cancelled",
                "verified_sha",
                "reprocheck_result",
                "auto_retry_of",
            )
        }
        params.update(
            {
                "auto_retried": True,
                "use_spot": False,
                "auto_retry_of": str(pipeline.id),
            }
        )
        if existing is not None:
            retry_pipeline = existing
        else:
            try:
                retry_pipeline = await self.create_pipeline(
                    app_id=pipeline.app_id, params=params, actor=pipeline.actor
                )
            except Exception as e:
                logger.exception(
                    "Failed to create auto-retry pipeline",
                    pipeline_id=str(pipeline.id),
                    error=str(e),
                )
                return "failed"
        outcome: AutoRetryOutcome = "started"
        try:
            if params.get("workflow_id", "build.yml") == "build.yml":
                retry_pipeline = await self.prepare_pipeline_for_start(
                    retry_pipeline.id
                )
                if retry_pipeline.status != PipelineStatus.PENDING:
                    return "superseded"
                await self.supersede_conflicting_test_pipelines(retry_pipeline.id)
                retry_pipeline = await self.prepare_pipeline_for_start(
                    retry_pipeline.id
                )
                if retry_pipeline.status != PipelineStatus.PENDING:
                    return "superseded"
                if await self.should_queue_test_build(retry_pipeline.id):
                    await self._set_retry_enqueued_status(retry_pipeline)
                    outcome = "queued"
            if outcome == "started":
                await self.start_pipeline(pipeline_id=retry_pipeline.id)
        except Exception as e:
            status = await self._cancel_retry(retry_pipeline.id)
            if status == PipelineStatus.RUNNING:
                return "started"
            if status != PipelineStatus.PENDING:
                return "superseded"
            logger.exception(
                "Failed to start auto-retry pipeline",
                pipeline_id=str(pipeline.id),
                retry_pipeline_id=str(retry_pipeline.id),
                error=str(e),
            )
            return "failed"
        logger.info(
            "Auto-retrying cancelled build",
            original_pipeline_id=str(pipeline.id),
            retry_pipeline_id=str(retry_pipeline.id),
            flat_manager_repo=pipeline.flat_manager_repo,
            outcome=outcome,
        )
        return outcome

    @staticmethod
    async def _cancel_retry(pipeline_id: uuid.UUID) -> PipelineStatus:
        async with get_db() as db:
            pipeline = await db.get(Pipeline, pipeline_id, with_for_update=True)
            assert pipeline is not None
            status = pipeline.status
            if status == PipelineStatus.PENDING:
                pipeline.status = PipelineStatus.CANCELLED
                pipeline.finished_at = datetime.now(tz=UTC)
                await db.commit()
            return status

    @staticmethod
    async def _set_retry_enqueued_status(pipeline: Pipeline) -> None:
        params = pipeline.params or {}
        sha = params.get("sha")
        git_repo = params.get("repo")
        if not sha or not git_repo:
            return
        try:
            await update_commit_status(
                sha=sha,
                state="pending",
                git_repo=git_repo,
                description="Build enqueued",
                target_url=f"{settings.base_url}/api/pipelines/{pipeline.id}",
            )
        except Exception as e:
            logger.exception(
                "Failed to set commit status for enqueued auto-retry",
                pipeline_id=str(pipeline.id),
                error=str(e),
            )

    async def handle_status_callback(
        self,
        pipeline_id: uuid.UUID,
        callback_data: dict[str, Any],
    ) -> tuple[Pipeline, dict[str, Any]]:
        from app.services.callback import StatusCallbackValidator

        async with get_db() as db:
            pipeline, _parsed_data, status_value = await _validate_and_prepare_callback(
                StatusCallbackValidator, callback_data, pipeline_id, db
            )

            infrastructure_cancellation = (
                await self._detect_infrastructure_cancellation(pipeline, status_value)
            )

            match status_value:
                case "success":
                    status = PipelineStatus.SUCCEEDED
                case "failure":
                    if infrastructure_cancellation:
                        logger.info(
                            "Build reclassified from failed to cancelled",
                            pipeline_id=str(pipeline_id),
                        )
                        status = PipelineStatus.CANCELLED
                        status_value = "cancelled"
                    else:
                        status = PipelineStatus.FAILED
                case "cancelled":
                    status = PipelineStatus.CANCELLED

            finished_at = datetime.now(tz=UTC)
            claimed = cast(
                CursorResult[Any],
                await db.execute(
                    update(Pipeline)
                    .where(
                        Pipeline.id == pipeline_id,
                        Pipeline.status.in_(
                            [PipelineStatus.PENDING, PipelineStatus.RUNNING]
                        ),
                    )
                    .values(status=status, finished_at=finished_at)
                    .execution_options(synchronize_session=False)
                ),
            )
            if claimed.rowcount == 0:
                raise ValueError("Pipeline status already finalized")
            pipeline.status = status
            pipeline.finished_at = finished_at

            if pipeline.params.get("workflow_id") != "reprocheck.yml" and (
                pipeline.status == PipelineStatus.FAILED or infrastructure_cancellation
            ):
                await enqueue_diagnosis(db, pipeline)

            if infrastructure_cancellation and pipeline.flat_manager_repo == "test":
                pipeline.params = {**pipeline.params, "infra_cancelled": True}

            await defer(
                db,
                BUILD_FINISHED_TASK,
                lock=f"build-finished:{pipeline_id}",
                pipeline_id=str(pipeline_id),
                status_value=status_value,
                infrastructure_cancellation=infrastructure_cancellation,
            )
            await db.commit()
            return pipeline, {"pipeline_status": status_value}

    async def finish_build(
        self,
        pipeline_id: uuid.UUID,
        status_value: str,
        infrastructure_cancellation: bool,
    ) -> None:
        async with get_db() as db:
            pipeline = await db.get(Pipeline, pipeline_id)
            if not pipeline:
                raise ValueError(f"Pipeline {pipeline_id} not found")
            await db.commit()

            auto_retry: AutoRetryOutcome | None = None
            if infrastructure_cancellation and not pipeline.params.get("auto_retried"):
                if pipeline.flat_manager_repo in ["stable", "beta"]:
                    outcome = await self._retry_on_demand(pipeline)
                    if outcome in ("started", "queued", "duplicate"):
                        await defer_start_pending()
                        return
                elif (
                    pipeline.flat_manager_repo == "test"
                    and await self._should_auto_retry(pipeline)
                ):
                    auto_retry = await self._retry_on_demand(pipeline)
                    if auto_retry == "duplicate":
                        await defer_start_pending()
                        return
            if (
                status_value == "success"
                and pipeline.params.get("workflow_id", "build.yml") == "build.yml"
            ):
                flat_manager = None
                if pipeline.params.get("pr_number"):
                    flat_manager = get_flat_manager_client()
                github_notifier = GitHubNotifier(flat_manager_client=flat_manager)
                await self._notify_build_completion(
                    db,
                    pipeline,
                    github_notifier,
                    status_value,
                    flat_manager_client=flat_manager,
                )
                if pipeline.build_id:
                    try:
                        if not flat_manager:
                            flat_manager = get_flat_manager_client()
                        try:
                            await flat_manager.commit(
                                pipeline.build_id,
                                end_of_life=pipeline.end_of_life,
                                end_of_life_rebase=pipeline.end_of_life_rebase,
                            )
                            logger.info(
                                "Committed build",
                                build_id=pipeline.build_id,
                                pipeline_id=str(pipeline_id),
                            )
                        except httpx.HTTPStatusError as e:
                            if not _is_already_committed(e.response):
                                raise
                            logger.info(
                                "Build was already committed",
                                build_id=pipeline.build_id,
                                pipeline_id=str(pipeline_id),
                            )

                        await BuildPipeline.fetch_and_store_job_id(
                            pipeline, flat_manager, "commit", github_notifier, db
                        )
                    except httpx.HTTPStatusError as e:
                        logger.error(
                            "Failed to commit build",
                            build_id=pipeline.build_id,
                            pipeline_id=str(pipeline_id),
                            status_code=e.response.status_code,
                            response_text=e.response.text,
                        )
                    except Exception as e:
                        logger.exception(
                            "Unexpected error while committing build",
                            build_id=pipeline.build_id,
                            pipeline_id=str(pipeline_id),
                            error=str(e),
                        )
                else:
                    logger.warning(
                        "Pipeline succeeded but has no build_id, skipping commit",
                        pipeline_id=str(pipeline_id),
                    )
            elif pipeline.params.get("workflow_id", "build.yml") == "build.yml":
                await self._notify_build_completion(
                    db,
                    pipeline,
                    GitHubNotifier(),
                    status_value,
                    flat_manager_client=None,
                    auto_retry=auto_retry,
                )

            await defer_start_pending()

    @staticmethod
    async def _notify_build_completion(
        db: AsyncSession,
        pipeline: Pipeline,
        github_notifier: GitHubNotifier,
        status_value: str,
        **kwargs: Any,
    ) -> None:
        if (pipeline.provider_data or {}).get(BUILD_FINISHED_NOTIFIED_KEY):
            return
        await github_notifier.handle_build_completion(pipeline, status_value, **kwargs)
        await db.refresh(pipeline, ["provider_data"], with_for_update=True)
        pipeline.provider_data = {
            **(pipeline.provider_data or {}),
            BUILD_FINISHED_NOTIFIED_KEY: True,
        }
        await db.commit()

    async def handle_reprocheck_callback(
        self,
        pipeline_id: uuid.UUID,
        callback_data: dict[str, Any],
        retry_failed: bool = False,
    ) -> tuple[Pipeline, dict[str, Any]]:
        from app.services.callback import ReprocheckCallbackValidator

        async with get_db() as db:
            if retry_failed:
                pipeline = await db.get(Pipeline, pipeline_id)
                if not pipeline:
                    raise ValueError(f"Pipeline {pipeline_id} not found")
                parsed_data = ReprocheckCallbackValidator().validate_and_parse(
                    callback_data
                )
                status_value = "cancelled"
            else:
                (
                    pipeline,
                    parsed_data,
                    status_value,
                ) = await _validate_and_prepare_callback(
                    ReprocheckCallbackValidator, callback_data, pipeline_id, db
                )

                if await self._detect_infrastructure_cancellation(
                    pipeline, status_value
                ):
                    status_value = "cancelled"
                    if not pipeline.params.get("auto_retried"):
                        pipeline.status = PipelineStatus.CANCELLED
                        pipeline.finished_at = datetime.now(tz=UTC)
                        await defer(
                            db,
                            REPROCHECK_RETRY_TASK,
                            lock=f"build-finished:{pipeline_id}",
                            pipeline_id=str(pipeline_id),
                            callback_data=callback_data,
                        )
                        await db.commit()
                        return pipeline, {"pipeline_status": status_value}

            reprocheck_result = {}
            if parsed_data.status_code is not None:
                reprocheck_result["status_code"] = parsed_data.status_code
            if parsed_data.timestamp is not None:
                reprocheck_result["timestamp"] = parsed_data.timestamp
            if parsed_data.result_url is not None:
                reprocheck_result["result_url"] = parsed_data.result_url
            if parsed_data.message is not None:
                reprocheck_result["message"] = parsed_data.message

            if reprocheck_result:
                pipeline.params = {
                    **pipeline.params,
                    "reprocheck_result": reprocheck_result,
                }

            updates: dict[str, Any] = {}

            match status_value:
                case "success":
                    pipeline.status = PipelineStatus.SUCCEEDED
                    pipeline.finished_at = datetime.now(tz=UTC)
                case "failure":
                    pipeline.status = PipelineStatus.FAILED
                    pipeline.finished_at = datetime.now(tz=UTC)
                case "cancelled":
                    pipeline.status = PipelineStatus.CANCELLED
                    pipeline.finished_at = datetime.now(tz=UTC)

            await db.flush()

            build_pipeline_id_value = getattr(parsed_data, "build_pipeline_id", None)
            workflow_id = (pipeline.params or {}).get("workflow_id")
            has_build_id = bool(build_pipeline_id_value)

            logger.info(
                "Processing reprocheck callback",
                pipeline_id=str(pipeline_id),
                workflow_id=workflow_id,
                build_pipeline_id=build_pipeline_id_value,
            )

            if workflow_id != "reprocheck.yml":
                logger.info(
                    "Skipping reprocheck callback for non-repro pipeline",
                    pipeline_id=str(pipeline_id),
                    workflow_id=workflow_id,
                )
            elif not has_build_id:
                logger.warning(
                    "Reprocheck callback missing build_pipeline_id",
                    pipeline_id=str(pipeline_id),
                )
            else:
                try:
                    build_pipeline_id = uuid.UUID(build_pipeline_id_value)
                    # Don't load the object into this session to avoid stale overwrites
                    check_stmt = text(
                        "SELECT id, repro_pipeline_id FROM pipeline WHERE id = :build_id"
                    )
                    result = await db.execute(
                        check_stmt,
                        {"build_id": str(build_pipeline_id)},
                    )
                    row = result.first()

                    if row:
                        original_repro_id = row[1]
                        if original_repro_id:
                            logger.info(
                                "Skipping repro_pipeline_id update - already set",
                                build_pipeline_id=str(build_pipeline_id),
                                existing_repro_pipeline_id=str(original_repro_id),
                            )
                        else:
                            # Separate session to avoid main transaction overwriting the update
                            async with get_db() as update_db:
                                stmt = text(
                                    "UPDATE pipeline SET repro_pipeline_id = :repro_id WHERE id = :build_id"
                                )
                                await update_db.execute(
                                    stmt,
                                    {
                                        "repro_id": str(pipeline.id),
                                        "build_id": str(build_pipeline_id),
                                    },
                                )
                                await update_db.commit()

                            logger.info(
                                "Updated original pipeline with reprocheck pipeline ID",
                                original_pipeline_id=str(build_pipeline_id),
                                reprocheck_pipeline_id=str(pipeline.id),
                            )
                    else:
                        logger.warning(
                            "Original pipeline not found",
                            build_pipeline_id=str(build_pipeline_id),
                            reprocheck_pipeline_id=str(pipeline.id),
                        )
                except (ValueError, TypeError) as e:
                    logger.error(
                        "Invalid build_pipeline_id in reprocheck callback",
                        build_pipeline_id=build_pipeline_id_value,
                        error=str(e),
                    )
                    try:
                        sentry_sdk.capture_exception(
                            e,
                            contexts={
                                "reprocheck": {
                                    "build_pipeline_id": build_pipeline_id_value,
                                    "reprocheck_pipeline_id": str(pipeline.id),
                                }
                            },
                        )
                    except Exception:
                        logger.exception(
                            "Failed to report invalid reprocheck pipeline ID"
                        )
                except Exception as e:
                    logger.exception(
                        "Failed to update original pipeline with reprocheck ID",
                        build_pipeline_id=build_pipeline_id_value,
                        reprocheck_pipeline_id=str(pipeline.id),
                        error=str(e),
                    )
                    try:
                        sentry_sdk.capture_exception(
                            e,
                            contexts={
                                "reprocheck": {
                                    "build_pipeline_id": build_pipeline_id_value,
                                    "reprocheck_pipeline_id": str(pipeline.id),
                                }
                            },
                        )
                    except Exception:
                        logger.exception("Failed to report reprocheck pipeline ID")

            if settings.ff_reprocheck_issues:
                try:
                    from app.services.reprocheck_notification import (
                        ReprocheckNotificationService,
                    )

                    notification_service = ReprocheckNotificationService()
                    await notification_service.handle_reprocheck_result(db, pipeline)
                except Exception as e:
                    logger.exception(
                        "Failed to process reprocheck notification",
                        pipeline_id=str(pipeline.id),
                        error=str(e),
                    )

            updates["pipeline_status"] = status_value
            await defer_start_pending(db)
            await db.commit()
            return pipeline, updates

    async def retry_reprocheck(
        self, pipeline_id: uuid.UUID, callback_data: dict[str, Any]
    ) -> None:
        async with get_db() as db:
            pipeline = await db.get(Pipeline, pipeline_id)
            if not pipeline:
                raise ValueError(f"Pipeline {pipeline_id} not found")
            await db.commit()
        if await self._retry_on_demand(pipeline) in ("started", "queued", "duplicate"):
            await defer_start_pending()
            return
        await self.handle_reprocheck_callback(
            pipeline_id, callback_data, retry_failed=True
        )

    async def handle_cost_callback(
        self,
        pipeline_id: uuid.UUID,
        callback_data: dict[str, Any],
    ) -> tuple[Pipeline, dict[str, Any]]:
        from app.services.callback import CostCallbackValidator

        validator = CostCallbackValidator()
        parsed_data = validator.validate_and_parse(callback_data)
        assert parsed_data.cost is not None

        async with get_db() as db:
            pipeline = await db.get(Pipeline, pipeline_id)
            if not pipeline:
                raise ValueError(f"Pipeline {pipeline_id} not found")

            pipeline.total_cost = (pipeline.total_cost or 0) + parsed_data.cost

            await db.commit()

            updates: dict[str, Any] = {"total_cost": pipeline.total_cost}
            return pipeline, updates

    async def verify_callback_token(
        self, pipeline_id: uuid.UUID, token: str
    ) -> Pipeline:
        async with get_db() as db:
            pipeline = await db.get(Pipeline, pipeline_id)
            if not pipeline:
                raise ValueError(f"Pipeline {pipeline_id} not found")

        audience = f"{settings.base_url}/api/pipelines/{pipeline_id}/callback"
        if not secrets.compare_digest(
            token, pipeline.callback_token
        ) and not await is_token_for_run(token, audience, pipeline.provider_data or {}):
            raise ValueError("Invalid callback token")

        return pipeline

    async def create_upload_token(self, pipeline_id: uuid.UUID) -> str:
        async with get_db() as db:
            pipeline = await db.get(Pipeline, pipeline_id)

        if (
            pipeline is None
            or pipeline.status != PipelineStatus.RUNNING
            or pipeline.build_id is None
            or pipeline.app_id == "flathub"
        ):
            raise ValueError("Pipeline is not accepting uploads")

        return await self.flat_manager.create_token_subset(
            build_id=pipeline.build_id,
            app_id=pipeline.app_id,
            duration=UPLOAD_TOKEN_DURATION,
        )

    async def handle_publication(self, pipeline: Pipeline) -> None:
        """Handle all post-publication actions for a pipeline."""
        if pipeline.flat_manager_repo == "stable" and not pipeline.repro_pipeline_id:
            await self._dispatch_reprocheck_workflow(pipeline)

    async def _dispatch_reprocheck_workflow(self, pipeline: Pipeline) -> None:
        """Dispatch reprocheck workflow for a published stable build."""
        try:
            reprocheck_params = {
                "build_pipeline_id": str(pipeline.id),
                "owner": "flathub-infra",
                "repo": "vorarbeiter",
                "workflow_id": "reprocheck.yml",
                "ref": "main",
            }

            reprocheck_pipeline = await self.create_pipeline(
                app_id=pipeline.app_id,
                params=reprocheck_params,
            )
            pipeline.repro_pipeline_id = reprocheck_pipeline.id

            reprocheck_pipeline = await self.start_pipeline(reprocheck_pipeline.id)

            logger.info(
                "Reprocheck workflow dispatched after update-repo completion",
                pipeline_id=str(pipeline.id),
                reprocheck_pipeline_id=str(reprocheck_pipeline.id),
                update_repo_job_id=pipeline.update_repo_job_id,
            )

        except Exception as e:
            logger.exception(
                "Failed to dispatch reprocheck workflow",
                pipeline_id=str(pipeline.id),
                update_repo_job_id=pipeline.update_repo_job_id,
                error=str(e),
            )
