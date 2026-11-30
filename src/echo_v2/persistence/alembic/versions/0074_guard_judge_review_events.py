"""Audit sensitive Guard judge snapshot access and human review.

Revision ID: 0074_guard_judge_review_events
Revises: 0073_guard_judge_report_idx
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0074_guard_judge_review_events"
down_revision = "0073_guard_judge_report_idx"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "guard_judge_review_events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "evaluation_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("guard_judge_evaluations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "reviewer_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("human_verdict", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="guard_judge_review_events_pkey"),
        sa.CheckConstraint(
            "(event_type = 'snapshot_viewed' AND human_verdict IS NULL) OR "
            "(event_type = 'human_review' AND human_verdict IS NOT NULL AND human_verdict IN "
            "('analyzer_correct', 'judge_correct', 'both_incorrect', "
            "'insufficient_information'))",
            name="guard_judge_review_events_payload_check",
        ),
    )
    op.create_index(
        "ix_guard_judge_review_events_eval_type_created",
        "guard_judge_review_events",
        ["evaluation_id", "event_type", "created_at"],
    )
    op.create_index(
        "ix_guard_judge_review_events_reviewer_created",
        "guard_judge_review_events",
        ["reviewer_user_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_guard_judge_review_events_reviewer_created",
        table_name="guard_judge_review_events",
    )
    op.drop_index(
        "ix_guard_judge_review_events_eval_type_created",
        table_name="guard_judge_review_events",
    )
    op.drop_table("guard_judge_review_events")
