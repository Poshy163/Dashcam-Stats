"""Fence progress and results by the specific claim that produced them."""

import sqlalchemy as sa
from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("processing_jobs", sa.Column("attempt_id", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("processing_jobs", "attempt_id")
