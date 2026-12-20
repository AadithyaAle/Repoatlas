"""per-user repository history for "recently analyzed"

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-20 00:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "user_repositories",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("repository_id", sa.Uuid(), nullable=False),
        sa.Column("last_requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["repository_id"], ["repositories.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "repository_id"),
    )
    op.create_index(
        "ix_user_repositories_user_last",
        "user_repositories",
        ["user_id", "last_requested_at"],
    )
    # Same policy as 0002: only the backend (table owner) reads it, never the Supabase Data API.
    op.execute('ALTER TABLE "user_repositories" ENABLE ROW LEVEL SECURITY')
    # Backfill from analyses that recorded who first requested them.
    op.execute(
        """
        INSERT INTO user_repositories (user_id, repository_id, last_requested_at)
        SELECT requested_by_user_id, repository_id, max(created_at)
        FROM analyses
        WHERE requested_by_user_id IS NOT NULL
        GROUP BY requested_by_user_id, repository_id
        """
    )


def downgrade() -> None:
    op.drop_index("ix_user_repositories_user_last", table_name="user_repositories")
    op.drop_table("user_repositories")
