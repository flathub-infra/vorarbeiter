"""add pipeline status_changed_at

Revision ID: 69c5c3e23ca9
Revises: 0d02c3ef33e9
Create Date: 2026-12-02 18:20:02.276683

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "69c5c3e23ca9"
down_revision: str | None = "0d02c3ef33e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "pipeline",
        sa.Column("status_changed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("pipeline", "status_changed_at")
