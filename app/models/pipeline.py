import secrets
import uuid
from datetime import UTC, datetime
from enum import Enum
from typing import Any

import sqlalchemy
from sqlalchemy import JSON, String, Text, func
from sqlalchemy.orm import NO_VALUE, Mapped, mapped_column

from app.models.base import Base


class PipelineStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PUBLISHED = "published"
    SUCCEEDED = "succeeded"
    COMMITTED = "committed"
    PUBLISHING = "publishing"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"


class PipelineTrigger(Enum):
    WEBHOOK = "webhook"
    MANUAL = "manual"


class Pipeline(Base):
    __tablename__ = "pipeline"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, index=True
    )
    status: Mapped[PipelineStatus] = mapped_column(
        index=True,
        default=PipelineStatus.PENDING,
        type_=sqlalchemy.Enum(
            PipelineStatus, values_callable=lambda x: [e.value for e in x]
        ),
    )
    app_id: Mapped[str] = mapped_column(String(255), index=True)
    params: Mapped[dict[str, Any]] = mapped_column(JSON)
    flat_manager_repo: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    triggered_by: Mapped[PipelineTrigger] = mapped_column(
        index=True,
        default=PipelineTrigger.WEBHOOK,
        type_=sqlalchemy.Enum(
            PipelineTrigger, values_callable=lambda x: [e.value for e in x]
        ),
    )

    provider_data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    created_at: Mapped[datetime] = mapped_column(default=func.now(), index=True)
    started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(nullable=True)
    status_changed_at: Mapped[datetime | None] = mapped_column(nullable=True)

    actor: Mapped[str | None] = mapped_column(String(255), nullable=True)

    log_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    build_id: Mapped[int | None] = mapped_column(nullable=True)
    commit_job_id: Mapped[int | None] = mapped_column(nullable=True, index=True)
    publish_job_id: Mapped[int | None] = mapped_column(nullable=True, index=True)
    update_repo_job_id: Mapped[int | None] = mapped_column(nullable=True, index=True)
    failure_issue_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    repro_pipeline_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    callback_token: Mapped[str] = mapped_column(
        String(32), default=lambda: secrets.token_hex(16)
    )
    end_of_life: Mapped[str | None] = mapped_column(String, nullable=True)
    end_of_life_rebase: Mapped[str | None] = mapped_column(String, nullable=True)
    total_cost: Mapped[float | None] = mapped_column(nullable=True)
    review_required: Mapped[bool] = mapped_column(
        default=False, server_default=sqlalchemy.false()
    )

    def __repr__(self):
        return f"<Pipeline(id={self.id}, status='{self.status.name}', app_id='{self.app_id}')>"


@sqlalchemy.event.listens_for(Pipeline.status, "set")
def _record_status_change(
    target: Pipeline, value: PipelineStatus, oldvalue: Any, initiator: Any
) -> None:
    if oldvalue is not NO_VALUE and value != oldvalue:
        target.status_changed_at = datetime.now(UTC)
