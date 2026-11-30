"""Count and rank the Vehicles page from one partial index.

``/api/vehicles`` counted every visible sighting and then sorted all of them to return one
page, reading each of the 1.2 M ``tracked_objects`` rows twice per request: 11-25 s on a
cold page cache and about a second warm on the live library. This index carries
everything those two statements filter and sort on, so neither reads a table row except
for the page it returns.

Revision ID: 0036
Revises: 0035
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None

_PREDICATE = "crop_path IS NOT NULL"


def upgrade() -> None:
    op.create_index(
        "ix_tracks_vehicle_list",
        "tracked_objects",
        ["recording_id", "class_label", "first_seen_at"],
        sqlite_where=sa.text(_PREDICATE),
        postgresql_where=sa.text(_PREDICATE),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_tracks_vehicle_list", table_name="tracked_objects", if_exists=True)
