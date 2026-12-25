"""Hourly WAHA compatibility observations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0098_waha_upgrade_checks"
down_revision = "0097_waha_worker_delivery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "waha_upgrade_checks",
        sa.Column("checked_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("active_failures", sa.Integer(), nullable=False),
        sa.Column("new_failures", sa.Integer(), nullable=False),
        sa.Column("observation", JSONB(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("waha_upgrade_checks")
