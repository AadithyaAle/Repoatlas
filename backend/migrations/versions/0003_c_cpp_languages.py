"""add c and cpp to the language enum

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-20 00:00:00+00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ADD VALUE cannot run inside a transaction block on older Postgres; autocommit is safe here.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE language ADD VALUE IF NOT EXISTS 'c'")
        op.execute("ALTER TYPE language ADD VALUE IF NOT EXISTS 'cpp'")


def downgrade() -> None:
    # Postgres cannot drop enum values; rows using them would have to be deleted first.
    pass
