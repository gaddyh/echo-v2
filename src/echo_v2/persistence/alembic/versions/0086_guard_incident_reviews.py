"""Operator incident reviews on the Guard Overview.

Revision ID: 0086_guard_incident_reviews
Revises: 0085_waha_session_failures
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0086_guard_incident_reviews"
down_revision = "0085_waha_session_failures"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "guard_incident_reviews",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "incident_id",
            sa.Text(),
            sa.ForeignKey("alerted_incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("assessment_id", sa.Text(), nullable=False),
        sa.Column(
            "reviewer_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("guard_type", sa.Text(), nullable=False),
        sa.Column("verdict", sa.Text(), nullable=False),
        sa.Column(
            "ground_truth",
            postgresql.JSONB(),
            nullable=False,
        ),
        sa.Column(
            "corrections",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("feedback_text", sa.Text(), nullable=True),
        sa.Column(
            "conversation_snapshot",
            postgresql.JSONB(),
            nullable=False,
        ),
        sa.Column("analyzer_model", sa.Text(), nullable=True),
        sa.Column("analyzer_version", sa.Text(), nullable=True),
        sa.Column("prompt_version", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="guard_incident_reviews_pkey"),
        sa.CheckConstraint(
            "guard_type IN ('security', 'exposure', 'newsletter')",
            name="guard_incident_reviews_guard_type_check",
        ),
        sa.CheckConstraint(
            "verdict IN ('correct_alert', 'false_positive', "
            "'correct_alert_needs_improvement')",
            name="guard_incident_reviews_verdict_check",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(ground_truth) = 'object' "
            "AND jsonb_typeof(corrections) = 'object' "
            "AND jsonb_typeof(conversation_snapshot) = 'object'",
            name="guard_incident_reviews_payload_check",
        ),
    )
    op.create_index(
        "ix_guard_incident_reviews_incident_assessment_created",
        "guard_incident_reviews",
        ["incident_id", "assessment_id", "created_at"],
    )
    op.create_index(
        "ix_guard_incident_reviews_reviewer_created",
        "guard_incident_reviews",
        ["reviewer_user_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_guard_incident_reviews_reviewer_created",
        table_name="guard_incident_reviews",
    )
    op.drop_index(
        "ix_guard_incident_reviews_incident_assessment_created",
        table_name="guard_incident_reviews",
    )
    op.drop_table("guard_incident_reviews")
