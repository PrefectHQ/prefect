"""Add slots_reset_at to concurrency limits.

Revision ID: b7d2f06e8a94
Revises: eabe8d83132d
Create Date: 2026-12-22 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

from prefect.server.utilities.database import Timestamp

revision = "b7d2f06e8a94"
down_revision = "eabe8d83132d"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "concurrency_limit_v2",
        sa.Column("slots_reset_at", Timestamp(timezone=True), nullable=True),
    )


def downgrade():
    op.drop_column("concurrency_limit_v2", "slots_reset_at")
