"""Add `bucketing_key` to `composite_trigger_child_firing`

Revision ID: c4a2b3d5e6f7
Revises: 80b8c25269b8
Create Date: 2027-01-03 00:00:00.000000

Lets composite triggers group child firings by a resolved `for_each` key instead of
by timing alone.  Existing firings default to an empty key, preserving the prior
behaviour where all firings for a child share a single group.
"""

import sqlalchemy as sa
from alembic import op

import prefect.server.utilities.database

# revision identifiers, used by Alembic.
revision = "c4a2b3d5e6f7"
down_revision = "80b8c25269b8"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table(
        "composite_trigger_child_firing", schema=None
    ) as batch_op:
        batch_op.add_column(
            sa.Column(
                "bucketing_key",
                prefect.server.utilities.database.JSON(astext_type=sa.Text()),
                server_default="[]",
                nullable=False,
            )
        )
        batch_op.drop_index("uq_composite_trigger_child_firing__a_id__pt_id__ct__id")
        batch_op.create_index(
            "uq_composite_trigger_child_firing__a_id__pt_id__ct_id__bk",
            [
                "automation_id",
                "parent_trigger_id",
                "child_trigger_id",
                "bucketing_key",
            ],
            unique=True,
        )


def downgrade():
    # If multiple `bucketing_key` rows exist for the same child trigger, keep only the
    # most recent firing per `(automation_id, parent_trigger_id, child_trigger_id)`
    # before restoring the narrower unique index.
    op.execute(
        sa.text(
            """
            DELETE FROM composite_trigger_child_firing
            WHERE id IN (
                SELECT id FROM (
                    SELECT
                        id,
                        ROW_NUMBER() OVER (
                            PARTITION BY automation_id, parent_trigger_id, child_trigger_id
                            ORDER BY child_fired_at DESC, updated DESC, id DESC
                        ) AS rn
                    FROM composite_trigger_child_firing
                ) ranked
                WHERE rn > 1
            )
            """
        )
    )
    with op.batch_alter_table(
        "composite_trigger_child_firing", schema=None
    ) as batch_op:
        batch_op.drop_index("uq_composite_trigger_child_firing__a_id__pt_id__ct_id__bk")
        batch_op.create_index(
            "uq_composite_trigger_child_firing__a_id__pt_id__ct__id",
            ["automation_id", "parent_trigger_id", "child_trigger_id"],
            unique=True,
        )
        batch_op.drop_column("bucketing_key")
