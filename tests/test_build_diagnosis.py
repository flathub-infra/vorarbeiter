import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from procrastinate.testing import InMemoryConnector
from pydantic_ai.exceptions import ModelRateLimitError
from pydantic_ai.models.decision import ChoiceAnswer, DecisionResponse
from pydantic_ai.models.test import TestModel
from sqlalchemy import select

from app.config import settings
from app.main import app as main_app
from app.models import (
    BuildDiagnosis,
    BuildDiagnosisStatus,
    BuildFailureIssue,
    Pipeline,
    PipelineStatus,
)
from app.pipelines.build import BuildPipeline
from app.queue import app as queue_app
from app.services import build_diagnosis
from app.services.build_diagnosis import (
    Deps,
    Diagnosis,
    JobLog,
    RepoFileTooLarge,
    RunNotCompleted,
    comment_body,
    diagnose,
    fetch_repo_file,
    included_paths,
    parse_log,
    post_comment,
    read_file,
    resolve_issues,
)


@pytest.fixture
def connector(db_session_maker):
    @asynccontextmanager
    async def get_test_db(*, use_replica: bool = False):
        async with db_session_maker() as db:
            yield db
            await db.commit()

    connector = InMemoryConnector()
    with (
        patch("app.pipelines.build.get_db", get_test_db),
        patch("app.services.build_diagnosis.get_db", get_test_db),
        patch.multiple(
            settings,
            llm_url="https://llm.example/v1",
            llm_api_key="test",
            llm_model="llm",
            decisions_url="https://decisions.example/v1",
            decisions_api_key="test",
            decisions_model="mammoth-1",
        ),
        patch(
            "app.pipelines.build.GitHubNotifier.handle_build_completion",
            AsyncMock(),
        ),
        queue_app.replace_connector(connector),
    ):
        yield connector


async def failure_callback(
    db_session_maker,
    infrastructure_cancellation: bool = False,
    params: dict | None = None,
) -> uuid.UUID:
    pipeline_id = uuid.uuid4()
    async with db_session_maker() as db:
        db.add(
            Pipeline(
                id=pipeline_id,
                app_id="org.test.App",
                status=PipelineStatus.RUNNING,
                params=params or {"repo": "flathub/org.test.App"},
                provider_data={},
                callback_token="token",
            )
        )
        await db.commit()
    build = BuildPipeline()
    build.start_pending_builds = AsyncMock(return_value=[])
    with patch(
        "app.services.github_actions.GitHubActionsService.check_run_was_cancelled",
        AsyncMock(return_value=infrastructure_cancellation),
    ):
        await build.handle_status_callback(pipeline_id, {"status": "failure"})
    return pipeline_id


def diagnosis_jobs(connector):
    return [
        job
        for job in connector.jobs.values()
        if job["task_name"] == "app.tasks.diagnose_build"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("infrastructure_cancellation", "status"),
    [(False, PipelineStatus.FAILED), (True, PipelineStatus.CANCELLED)],
)
async def test_failure_defers_one_job(
    db_session_maker, connector, infrastructure_cancellation, status
):
    pipeline_id = await failure_callback(db_session_maker, infrastructure_cancellation)

    jobs = diagnosis_jobs(connector)
    assert [(j["task_name"], j["queue_name"]) for j in jobs] == [
        ("app.tasks.diagnose_build", "build-diagnosis")
    ]
    (finished,) = (
        j
        for j in connector.jobs.values()
        if j["task_name"] == "app.tasks.build_finished"
    )
    assert finished["queue_name"] == "builds"
    assert finished["lock"] == f"build-finished:{pipeline_id}"
    assert finished["queueing_lock"] == f"build-finished:{pipeline_id}"
    assert finished["args"] == {
        "pipeline_id": str(pipeline_id),
        "status_value": "cancelled" if infrastructure_cancellation else "failure",
        "infrastructure_cancellation": infrastructure_cancellation,
    }
    assert jobs[0]["args"] == {"pipeline_id": str(pipeline_id)}
    async with db_session_maker() as db:
        assert await db.get(BuildDiagnosis, pipeline_id) is not None
        pipeline = await db.get(Pipeline, pipeline_id)
    assert pipeline is not None
    assert pipeline.status == status


@pytest.mark.asyncio
async def test_repeated_callback_defers_none(db_session_maker, connector):
    pipeline_id = await failure_callback(db_session_maker)
    build = BuildPipeline()
    build.start_pending_builds = AsyncMock(return_value=[])

    with (
        patch(
            "app.services.github_actions.GitHubActionsService.check_run_was_cancelled",
            AsyncMock(return_value=False),
        ),
        pytest.raises(ValueError, match="Pipeline status already finalized"),
    ):
        await build.handle_status_callback(pipeline_id, {"status": "failure"})

    assert len(diagnosis_jobs(connector)) == 1
    async with db_session_maker() as db:
        rows = (await db.execute(select(BuildDiagnosis))).scalars().all()
        pipeline = await db.get(Pipeline, pipeline_id)
    assert len(rows) == 1
    assert pipeline is not None
    assert pipeline.status == PipelineStatus.FAILED


@pytest.mark.asyncio
async def test_submission_pull_request_defers_one_job(db_session_maker, connector):
    pipeline_id = await failure_callback(
        db_session_maker,
        params={"repo": "flathub/flathub", "pr_number": "42"},
    )

    jobs = diagnosis_jobs(connector)
    assert [(j["task_name"], j["queue_name"]) for j in jobs] == [
        ("app.tasks.diagnose_build", "build-diagnosis")
    ]
    assert jobs[0]["args"] == {"pipeline_id": str(pipeline_id)}
    async with db_session_maker() as db:
        assert await db.get(BuildDiagnosis, pipeline_id) is not None
        pipeline = await db.get(Pipeline, pipeline_id)
    assert pipeline is not None
    assert pipeline.status == PipelineStatus.FAILED


@pytest.mark.asyncio
async def test_reprocheck_failure_defers_none(db_session_maker, connector):
    pipeline_id = await failure_callback(
        db_session_maker,
        params={
            "build_pipeline_id": str(uuid.uuid4()),
            "owner": "flathub-infra",
            "repo": "vorarbeiter",
            "workflow_id": "reprocheck.yml",
            "ref": "main",
        },
    )

    assert diagnosis_jobs(connector) == []
    async with db_session_maker() as db:
        assert await db.get(BuildDiagnosis, pipeline_id) is None


async def pending_row(db_session_maker) -> uuid.UUID:
    pipeline_id = uuid.uuid4()
    async with db_session_maker() as db:
        db.add(
            Pipeline(
                id=pipeline_id,
                app_id="org.test.App",
                status=PipelineStatus.FAILED,
                params={"repo": "flathub/org.test.App", "sha": "a" * 40},
                provider_data={
                    "owner": "flathub-infra",
                    "repo": "vorarbeiter",
                    "run_id": "1",
                },
                callback_token="token",
            )
        )
        db.add(BuildDiagnosis(pipeline_id=pipeline_id))
        await db.commit()
    return pipeline_id


async def get_row(db_session_maker, pipeline_id: uuid.UUID) -> BuildDiagnosis:
    async with db_session_maker() as db:
        row = await db.get(BuildDiagnosis, pipeline_id)
    assert row is not None
    return row


LOG = "\n".join(
    f"2026-11-15T19:00:{i:02d}.0000000Z line {i}" for i in range(1, 41)
).encode()


@contextmanager
def mock_github(run_status: str = "completed", annotations: tuple[str, ...] = ()):
    async def download(self, owner, repo, job_id, dest, max_bytes):
        dest.write_bytes(LOG)
        return len(LOG)

    with (
        patch.multiple(
            "app.services.build_diagnosis.GitHubActionsService",
            get_workflow_run_details=AsyncMock(return_value={"status": run_status}),
            get_workflow_run_jobs=AsyncMock(
                return_value=[
                    {
                        "id": 7,
                        "name": "build-x86_64",
                        "conclusion": "failure",
                        "steps": [
                            {
                                "name": "Build",
                                "conclusion": "failure",
                                "started_at": "2026-11-15T19:00:10Z",
                                "completed_at": "2026-11-15T19:00:30Z",
                            }
                        ],
                    }
                ]
            ),
            download_job_log=download,
        ),
        patch(
            "app.services.build_diagnosis.get_check_run_annotations",
            AsyncMock(return_value=[{"message": m} for m in annotations]),
        ),
        patch(
            "app.services.build_diagnosis.fetch_flathub_json",
            AsyncMock(return_value={}),
        ),
    ):
        yield


@pytest.mark.asyncio
async def test_opted_out_app_skips_models(db_session_maker, connector):
    pipeline_id = await pending_row(db_session_maker)
    run = AsyncMock()

    with (
        mock_github(),
        patch(
            "app.services.build_diagnosis.fetch_flathub_json",
            AsyncMock(return_value={"disable-llm-diagnosis": True}),
        ),
        patch.object(build_diagnosis.agent, "run", run),
    ):
        await diagnose(pipeline_id, attempts=0, rate_limit_retries=0)

    row = await get_row(db_session_maker, pipeline_id)
    assert row.status == BuildDiagnosisStatus.SKIPPED
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_unreadable_flathub_json_skips_models(db_session_maker, connector):
    pipeline_id = await pending_row(db_session_maker)
    run = AsyncMock()

    with (
        mock_github(),
        patch(
            "app.services.build_diagnosis.fetch_flathub_json",
            AsyncMock(return_value=None),
        ),
        patch.object(build_diagnosis.agent, "run", run),
        pytest.raises(build_diagnosis.TransientError),
    ):
        await diagnose(pipeline_id, attempts=0, rate_limit_retries=0)

    row = await get_row(db_session_maker, pipeline_id)
    assert row.status == BuildDiagnosisStatus.PENDING
    run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("annotations", "summary"),
    [
        (
            (
                "Process completed with exit code 137.",
                "AWS interrupted the EC2 Spot instance running this job.",
            ),
            build_diagnosis.SPOT_SUMMARY,
        ),
        (
            ("The job was not acquired by Runner of type hosted even after multiple",),
            build_diagnosis.GITHUB_CANCELLED_SUMMARY,
        ),
    ],
)
async def test_cancelled_run_is_reported_without_models(
    db_session_maker, connector, annotations, summary
):
    pipeline_id = await pending_row(db_session_maker)
    async with db_session_maker() as db:
        pipeline = await db.get(Pipeline, pipeline_id)
        assert pipeline is not None
        pipeline.params = {
            **pipeline.params,
            "pr_number": "5",
            "ref": "refs/pull/5/head",
        }
        await db.commit()
    run = AsyncMock()
    ensure = AsyncMock(return_value=True)

    with (
        mock_github(annotations=annotations),
        patch.object(build_diagnosis.agent, "run", run),
        patch("app.services.build_diagnosis.ensure_pr_comment", ensure),
    ):
        await diagnose(pipeline_id, attempts=0, rate_limit_retries=0)

    row = await get_row(db_session_maker, pipeline_id)
    assert row.status == BuildDiagnosisStatus.COMPLETED
    assert row.result == {
        "issues": [{"category": "cancelled", "summary": summary, "evidence": []}]
    }
    run.assert_not_awaited()
    body = ensure.await_args_list[0].args[3]
    assert summary in body
    assert row.comment_posted_at is not None


@pytest.mark.asyncio
async def test_incomplete_run_retries_then_fails(db_session_maker, connector):
    pipeline_id = await pending_row(db_session_maker)

    with mock_github(run_status="in_progress"):
        with pytest.raises(RunNotCompleted):
            await diagnose(pipeline_id, attempts=0, rate_limit_retries=0)
        assert (
            await get_row(db_session_maker, pipeline_id)
        ).status == BuildDiagnosisStatus.PENDING

        await diagnose(
            pipeline_id,
            attempts=build_diagnosis.MAX_ATTEMPTS - 1,
            rate_limit_retries=0,
        )

    row = await get_row(db_session_maker, pipeline_id)
    assert row.status == BuildDiagnosisStatus.FAILED
    assert row.error is not None and row.error.startswith("gave up after 3 attempts")


@pytest.mark.asyncio
async def test_job_restarted_after_last_attempt_fails_without_work(
    db_session_maker, connector
):
    pipeline_id = await pending_row(db_session_maker)
    load_jobs = AsyncMock()

    with patch("app.services.build_diagnosis.load_jobs", load_jobs):
        await diagnose(
            pipeline_id, attempts=build_diagnosis.MAX_ATTEMPTS, rate_limit_retries=0
        )

    load_jobs.assert_not_awaited()
    row = await get_row(db_session_maker, pipeline_id)
    assert row.status == BuildDiagnosisStatus.FAILED


@pytest.mark.asyncio
async def test_unexpected_exception_marks_failed(db_session_maker, connector):
    pipeline_id = await pending_row(db_session_maker)

    with patch(
        "app.services.build_diagnosis.load_jobs",
        AsyncMock(side_effect=KeyError("steps")),
    ):
        await diagnose(pipeline_id, attempts=0, rate_limit_retries=0)

    row = await get_row(db_session_maker, pipeline_id)
    assert row.status == BuildDiagnosisStatus.FAILED
    assert row.error == "KeyError('steps')"


@pytest.mark.asyncio
async def test_rate_limit_reschedules_without_using_attempts(
    db_session_maker, connector
):
    pipeline_id = await pending_row(db_session_maker)
    error = ModelRateLimitError("model", "429", retry_after=600)

    with (
        mock_github(),
        patch.object(build_diagnosis.agent, "run", AsyncMock(side_effect=error)),
    ):
        await diagnose(
            pipeline_id,
            attempts=build_diagnosis.MAX_ATTEMPTS - 1,
            rate_limit_retries=0,
        )
        jobs = list(connector.jobs.values())
        assert [j["args"] for j in jobs] == [
            {"pipeline_id": str(pipeline_id), "rate_limit_retries": 1}
        ]
        assert (
            await get_row(db_session_maker, pipeline_id)
        ).status == BuildDiagnosisStatus.PENDING

        await diagnose(
            pipeline_id,
            attempts=0,
            rate_limit_retries=build_diagnosis.RATE_LIMIT_RETRIES,
        )

    assert len(connector.jobs) == 1
    row = await get_row(db_session_maker, pipeline_id)
    assert row.status == BuildDiagnosisStatus.FAILED


@pytest.mark.asyncio
async def test_diagnosis_stores_resolved_evidence(db_session_maker, connector):
    pipeline_id = await pending_row(db_session_maker)
    output = {
        "issues": [
            {
                "summary": "The wyrmsun patch did not apply.",
                "evidence": [{"job": 1, "start_line": 20, "end_line": 21}],
            }
        ]
    }

    decision = DecisionResponse(
        answers={
            "category": ChoiceAnswer(
                choice="compile-error",
                confidence=0.9,
                probabilities={"compile-error": 0.95, "unknown": 0.05},
            )
        },
        model_name="mammoth-1",
    )
    decide = AsyncMock(return_value=decision)

    with (
        mock_github(),
        build_diagnosis.agent.override(
            model=TestModel(call_tools=[], custom_output_args=output)
        ),
        patch.object(build_diagnosis.SystemOneModel, "decide", decide),
    ):
        await diagnose(pipeline_id, attempts=0, rate_limit_retries=0)

    row = await get_row(db_session_maker, pipeline_id)
    assert row.status == BuildDiagnosisStatus.COMPLETED
    assert row.result is not None
    issue = row.result["issues"][0]
    assert issue["evidence"][0]["text"] == (
        "2026-11-15T19:00:20.0000000Z line 20\n2026-11-15T19:00:21.0000000Z line 21"
    )
    assert issue["category"] == "compile-error"
    request = decide.await_args_list[0].args[0]
    assert request.state == {
        "diagnosis": "The wyrmsun patch did not apply.",
        "evidence": [issue["evidence"][0]["text"]],
    }


@pytest.mark.asyncio
async def test_empty_diagnosis_is_retried(db_session_maker, connector):
    pipeline_id = await pending_row(db_session_maker)
    issue = {
        "summary": "The wyrmsun patch did not apply.",
        "evidence": [
            {
                "job": 1,
                "job_name": "build-x86_64",
                "start_line": 20,
                "end_line": 21,
                "text": "line 20\nline 21",
            }
        ],
    }
    run_llm = AsyncMock(
        side_effect=[
            {"result": {"issues": []}},
            {
                "result": {"issues": [issue]},
                "model": "llm",
                "input_tokens": 1,
                "output_tokens": 1,
            },
        ]
    )
    decision = DecisionResponse(
        answers={
            "category": ChoiceAnswer(
                choice="compile-error",
                confidence=0.9,
                probabilities={"compile-error": 0.95, "unknown": 0.05},
            )
        },
        model_name="mammoth-1",
    )
    with (
        mock_github(),
        patch.object(build_diagnosis, "run_llm", run_llm),
        patch.object(
            build_diagnosis.SystemOneModel, "decide", AsyncMock(return_value=decision)
        ),
    ):
        await diagnose(pipeline_id, attempts=0, rate_limit_retries=0)

    row = await get_row(db_session_maker, pipeline_id)
    assert row.status == BuildDiagnosisStatus.COMPLETED
    assert row.result is not None
    assert row.result["issues"][0]["category"] == "compile-error"
    assert run_llm.await_count == 2


@pytest.mark.asyncio
async def test_empty_diagnosis_fails_after_retry(db_session_maker, connector):
    pipeline_id = await pending_row(db_session_maker)
    run_llm = AsyncMock(return_value={"result": {"issues": []}})

    with mock_github(), patch.object(build_diagnosis, "run_llm", run_llm):
        await diagnose(pipeline_id, attempts=0, rate_limit_retries=0)

    row = await get_row(db_session_maker, pipeline_id)
    assert row.status == BuildDiagnosisStatus.FAILED
    assert row.error is not None
    assert "returned no issues twice" in row.error
    assert run_llm.await_count == 2


@pytest.mark.asyncio
async def test_decisions_rate_limit_keeps_llm_result(db_session_maker, connector):
    pipeline_id = await pending_row(db_session_maker)
    output = {
        "issues": [
            {
                "summary": "The wyrmsun patch did not apply.",
                "evidence": [{"job": 1, "start_line": 20, "end_line": 21}],
            }
        ]
    }
    decision = DecisionResponse(
        answers={
            "category": ChoiceAnswer(
                choice="compile-error",
                confidence=0.9,
                probabilities={"compile-error": 0.95, "unknown": 0.05},
            )
        },
        model_name="mammoth-1",
    )
    decide = AsyncMock(
        side_effect=[ModelRateLimitError("mammoth-1", "429", retry_after=60), decision]
    )
    run = AsyncMock(wraps=build_diagnosis.agent.run)

    with (
        mock_github(),
        build_diagnosis.agent.override(
            model=TestModel(call_tools=[], custom_output_args=output)
        ),
        patch.object(build_diagnosis.agent, "run", run),
        patch.object(build_diagnosis.SystemOneModel, "decide", decide),
    ):
        await diagnose(pipeline_id, attempts=0, rate_limit_retries=0)
        row = await get_row(db_session_maker, pipeline_id)
        assert row.status == BuildDiagnosisStatus.PENDING
        assert row.result is not None
        assert "category" not in row.result["issues"][0]

        await diagnose(pipeline_id, attempts=0, rate_limit_retries=1)

    row = await get_row(db_session_maker, pipeline_id)
    assert row.status == BuildDiagnosisStatus.COMPLETED
    assert row.result is not None
    assert row.result["issues"][0]["category"] == "compile-error"
    assert run.await_count == 1
    assert decide.await_count == 2


def test_out_of_range_citation_drops_issue():
    log = JobLog(
        name="build", lines=["a"] * 100, failed_steps=["Build"], start=1, end=100
    )
    diagnosis = Diagnosis.model_validate(
        {
            "issues": [
                {
                    "summary": "past the end",
                    "evidence": [{"job": 1, "start_line": 99, "end_line": 101}],
                },
                {
                    "summary": "too long",
                    "evidence": [
                        {"job": 1, "start_line": 1, "end_line": 1},
                        {"job": 1, "start_line": 1, "end_line": 16},
                    ],
                },
                {
                    "summary": "unknown job",
                    "evidence": [{"job": 2, "start_line": 1, "end_line": 1}],
                },
            ]
        }
    )
    valid = Diagnosis.model_validate(
        {
            "issues": [
                {
                    "summary": "valid",
                    "evidence": [{"job": 1, "start_line": 1, "end_line": 15}],
                },
            ]
        }
    )

    assert resolve_issues(diagnosis, [log]) == []
    assert [i["summary"] for i in resolve_issues(valid, [log])] == ["valid"]


def step(number, name, conclusion="success", start="00", end="00"):
    return {
        "number": number,
        "name": name,
        "conclusion": conclusion,
        "started_at": f"2026-11-15T19:00:{start}Z",
        "completed_at": f"2026-11-15T19:00:{end}Z",
    }


def test_step_window_without_own_header():
    raw = (
        b"2026-11-15T19:00:00.1Z setting up\n"
        b"2026-11-15T19:00:00.2Z ##[error]runner image missing\n"
        b"2026-11-15T19:00:03.0Z ##[group]Run echo next\n"
        b"2026-11-15T19:00:03.1Z next\n"
    )
    steps = [
        step(1, "Set up job", "failure", end="01"),
        step(2, "Next", start="03", end="03"),
    ]

    log = parse_log(raw, "build", steps)

    assert (log.start, log.end) == (1, 2)


def test_step_window_in_same_second_as_previous_step():
    raw = (
        b"2026-11-15T19:00:05.1Z ##[group]Run echo first\n"
        b"2026-11-15T19:00:05.2Z first\n"
        b"2026-11-15T19:00:05.3Z ##[group]Run make\n"
        b"2026-11-15T19:00:05.4Z error: boom\n"
        b"2026-11-15T19:00:05.5Z ##[error]Process completed with exit code 2.\n"
    )
    steps = [
        step(1, "Set up job"),
        step(2, "First", start="05", end="05"),
        step(3, "Build", "failure", start="05", end="05"),
        step(4, "Complete job"),
    ]

    log = parse_log(raw, "build", steps)

    assert (log.start, log.end) == (3, 5)


def test_included_paths_follow_manifest_and_stay_in_repo():
    manifest = {
        "modules": [
            "shared-modules/libfoo.json",
            {
                "name": "app",
                "sources": [
                    "generated-sources.json",
                    {"type": "patch", "path": "patches/fix.patch"},
                    {"type": "patch", "paths": ["../../etc/passwd", "/etc/shadow"]},
                    {"type": "git", "url": "https://example.com/app.git"},
                ],
                "modules": [{"name": "dep", "sources": ["dep/sources.json"]}],
            },
        ]
    }

    assert included_paths(manifest, "") == {
        "shared-modules/libfoo.json",
        "generated-sources.json",
        "patches/fix.patch",
        "dep/sources.json",
    }
    assert included_paths({"sources": ["../x.json", "y.json"]}, "mod") == {
        "x.json",
        "mod/y.json",
    }
    recursive = {"modules": []}
    recursive["modules"].append(recursive)
    assert included_paths(recursive, "") == set()


@pytest.mark.asyncio
async def test_read_file_refuses_files_the_manifest_does_not_include():
    deps = Deps(
        jobs=[], repo="flathub/org.test.App", sha="a" * 40, app_id="org.test.App"
    )
    deps.manifest = "id: org.test.App"
    deps.included = {"sources.json"}
    fetch = AsyncMock(return_value="[]")

    with patch("app.services.build_diagnosis.fetch_repo_file", fetch):
        result = await read_file(SimpleNamespace(deps=deps), "../secrets.txt")

    assert "is not included by the manifest" in result
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_fetch_repo_file_follows_submodule_at_pinned_commit():
    missing = SimpleNamespace(status_code=404, content=b"", text="")
    submodule = SimpleNamespace(
        status_code=200,
        json=lambda: {
            "type": "submodule",
            "sha": "b" * 40,
            "submodule_git_url": "https://github.com/flathub/shared-modules.git",
        },
    )
    content = SimpleNamespace(status_code=200, content=b"{}", text="{}")
    client = SimpleNamespace(
        request=AsyncMock(side_effect=[missing, missing, submodule, content])
    )

    with patch("app.services.build_diagnosis.get_github_client", return_value=client):
        result = await fetch_repo_file(
            "flathub/org.test.App", "a" * 40, "shared-modules/foo/foo.json"
        )

    assert result == "{}"
    url = client.request.await_args_list[-1].args[1]
    assert "/repos/flathub/shared-modules/contents/foo/foo.json?" in url
    assert f"ref={'b' * 40}" in url


@pytest.mark.asyncio
async def test_fetch_repo_file_quotes_path_without_losing_revision():
    response = SimpleNamespace(status_code=200, content=b"{}", text="{}")
    client = SimpleNamespace(request=AsyncMock(return_value=response))

    with patch("app.services.build_diagnosis.get_github_client", return_value=client):
        result = await fetch_repo_file(
            "flathub/org.test.App", "a" * 40, "org.test.App#.json"
        )

    assert result == "{}"
    url = client.request.await_args.args[1]
    assert "/contents/org.test.App%23.json?" in url
    assert f"ref={'a' * 40}" in url


@pytest.mark.asyncio
async def test_fetch_repo_file_rejects_truncation():
    response = SimpleNamespace(status_code=200, content=b"four", text="four")
    client = SimpleNamespace(request=AsyncMock(return_value=response))

    with (
        patch("app.services.build_diagnosis.get_github_client", return_value=client),
        patch("app.services.build_diagnosis.MAX_FILE_BYTES", 3),
        pytest.raises(RepoFileTooLarge, match="exceeds 3 bytes"),
    ):
        await fetch_repo_file("flathub/org.test.App", "a" * 40, "large.json")


ISSUE = {
    "summary": "See https://example.com @flathub/admins **now** in gst_plugins_bad (foo)",
    "category": "compile-error",
    "evidence": [
        {
            "job_name": "build-x86_64",
            "start_line": 20,
            "end_line": 21,
            "text": "2026-11-15T19:00:20.0000000Z ```\n2026-11-15T19:00:21.0000000Z boom",
        }
    ],
}


def test_comment_ends_with_marker_and_strips_markup():
    pipeline_id = uuid.uuid4()

    body = comment_body(pipeline_id, [ISSUE])

    assert body.endswith(f"<!-- vorarbeiter:build-diagnosis:{pipeline_id} -->")
    assert "See flathub/admins now in gst_plugins_bad (foo)" in body
    assert "````\n```\nboom\n````" in body


def test_comment_suggests_mirror_urls_for_source_download():
    body = comment_body(uuid.uuid4(), [{**ISSUE, "category": "source-download"}])

    assert "mirror-urls" in body
    assert "mirror-urls" not in comment_body(uuid.uuid4(), [ISSUE])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("category", "newer", "posted"),
    [
        ("compile-error", False, True),
        ("unknown", False, False),
        ("linter", True, False),
    ],
)
async def test_comment_gates(db_session_maker, connector, category, newer, posted):
    pipeline_id = await pending_row(db_session_maker)
    async with db_session_maker() as db:
        pipeline = await db.get(Pipeline, pipeline_id)
        assert pipeline is not None
        pipeline.params = {
            **pipeline.params,
            "pr_number": "5",
            "ref": "refs/pull/5/head",
        }
        if newer:
            db.add(
                Pipeline(
                    app_id="org.test.App",
                    status=PipelineStatus.PENDING,
                    params=pipeline.params,
                    created_at=pipeline.created_at + timedelta(minutes=1),
                    callback_token="token2",
                )
            )
        await db.commit()
    ensure = AsyncMock(return_value=True)

    with (
        patch("app.services.build_diagnosis.ensure_pr_comment", ensure),
    ):
        await post_comment(pipeline, [{**ISSUE, "category": category}])

    assert ensure.await_count == int(posted)
    if posted:
        assert ensure.await_args_list[0].args[0:2] == ("flathub/org.test.App", 5)
    row = await get_row(db_session_maker, pipeline_id)
    assert (row.comment_posted_at is not None) == posted


async def stable_failure_issue(db_session_maker, issue_number: int = 346) -> Pipeline:
    pipeline_id = await pending_row(db_session_maker)
    async with db_session_maker() as db:
        pipeline = await db.get(Pipeline, pipeline_id)
        assert pipeline is not None
        pipeline.flat_manager_repo = "stable"
        db.add(
            BuildFailureIssue(
                app_id=pipeline.app_id,
                flat_manager_repo="stable",
                git_repo="flathub/org.test.App",
                issue_number=issue_number,
            )
        )
        await db.commit()
    return pipeline


@pytest.mark.asyncio
@pytest.mark.parametrize(("issue_state", "posted"), [("open", True), ("closed", False)])
async def test_comment_follows_stable_build_issue(
    db_session_maker, issue_state, posted
):
    pipeline = await stable_failure_issue(db_session_maker)
    ensure = AsyncMock(return_value=True)

    with (
        patch("app.services.build_diagnosis.ensure_pr_comment", ensure),
        patch(
            "app.services.build_diagnosis.get_github_issue",
            AsyncMock(return_value={"state": issue_state}),
        ),
    ):
        await post_comment(pipeline, [ISSUE])

    assert ensure.await_count == int(posted)
    if posted:
        assert ensure.await_args_list[0].args[0:2] == ("flathub/org.test.App", 346)


@pytest.mark.asyncio
async def test_diagnosis_endpoint(db_session_maker):
    pipeline_id = await pending_row(db_session_maker)

    @asynccontextmanager
    async def get_test_db(*, use_replica: bool = False):
        async with db_session_maker() as db:
            yield db

    with patch("app.routes.pipelines.get_db", get_test_db):
        client = TestClient(main_app)
        found = client.get(f"/api/pipelines/{pipeline_id}/diagnosis")
        missing = client.get(f"/api/pipelines/{uuid.uuid4()}/diagnosis")

    assert found.status_code == 200
    assert found.json()["status"] == "pending"
    assert missing.status_code == 404
