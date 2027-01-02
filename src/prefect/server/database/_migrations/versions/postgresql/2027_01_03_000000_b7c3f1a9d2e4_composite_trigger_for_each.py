"""Add `bucketing_key` to `composite_trigger_child_firing`

Revision ID: b7c3f1a9d2e4
Revises: eabe8d83132d
Create Date: 2027-01-03 00:00:00.000000

Lets composite triggers group child firings by a resolved `for_each` key instead of
by timing alone.  Existing firings default to an empty key, preserving the prior
behaviour where all firings for a child share a single group.
"""

import sqlalchemy as sa
from alembic import op

import prefect.server.utilities.database

# revision identifiers, used by Alembic.
revision = "b7c3f1a9d2e4"
down_revision = "eabe8d83132d"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "composite_trigger_child_firing",
        sa.Column(
            "bucketing_key",
            prefect.server.utilities.database.JSON(astext_type=sa.Text()),
            server_default="[]",
            nullable=False,
        ),
    )
    op.drop_index(
        "uq_composite_trigger_child_firing__a_id__pt_id__ct__id",
        table_name="composite_trigger_child_firing",
    )
    op.create_index(
        "uq_composite_trigger_child_firing__a_id__pt_id__ct_id__bk",
        "composite_trigger_child_firing",
        ["automation_id", "parent_trigger_id", "child_trigger_id", "bucketing_key"],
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
    op.drop_index(
        "uq_composite_trigger_child_firing__a_id__pt_id__ct_id__bk",
        table_name="composite_trigger_child_firing",
    )
    op.create_index(
        "uq_composite_trigger_child_firing__a_id__pt_id__ct__id",
        "composite_trigger_child_firing",
        ["automation_id", "parent_trigger_id", "child_trigger_id"],
        unique=True,
    )
    op.drop_column("composite_trigger_child_firing", "bucketing_key")
