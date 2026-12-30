"""Persist HEVC verification, recovery and backfill progress."""

import sqlalchemy as sa
from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "hevc_archives",
        sa.Column(
            "recording_id",
            sa.Integer(),
            sa.ForeignKey("recordings.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("source_fingerprint", sa.String(128), nullable=False),
        sa.Column("source_bytes", sa.BigInteger(), nullable=False),
        sa.Column("output_bytes", sa.BigInteger()),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("detail", sa.String(96)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
    )
    op.create_index("ix_hevc_archives_state", "hevc_archives", ["state"])


def downgrade() -> None:
    op.drop_table("hevc_archives")
