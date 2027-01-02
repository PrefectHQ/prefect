"""Add slots_reset_at and unleased_slots to concurrency limits.

Revision ID: 4c1e9a7d52b3
Revises: 80b8c25269b8
Create Date: 2026-12-22 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

from prefect.server.utilities.database import Timestamp

revision = "4c1e9a7d52b3"
down_revision = "80b8c25269b8"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "concurrency_limit_v2",
        sa.Column("slots_reset_at", Timestamp(timezone=True), nullable=True),
    )
    op.add_column(
        "concurrency_limit_v2",
        sa.Column("unleased_slots", sa.Integer(), server_default="0", nullable=False),
    )


def downgrade():
    with op.batch_alter_table("concurrency_limit_v2") as batch_op:
        batch_op.drop_column("unleased_slots")
        batch_op.drop_column("slots_reset_at")
