"""Durable review jobs for negative Guard parent feedback.

One row per distinct accepted ``not_helpful`` feedback click (unique
``inbound_message_id`` — the duplicate-webhook-delivery idempotency
boundary). The delivery worker claims jobs under a lease, recovers the
original assessment context, and uploads a sanitized review to the
dedicated LangSmith annotation queue. Modeled on the Guard judge outbox
(``0072_guard_judge_evaluations``) — claim/retry/lease semantics are
intentionally identical.

Revision ID: 0076_guard_feedback_review_jobs
Revises: 0075_guard_parent_feedback
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0076_guard_feedback_review_jobs"
down_revision = "0075_guard_parent_feedback"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "guard_parent_feedback_review_jobs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("inbound_message_id", sa.Text(), nullable=False),
        sa.Column(
            "notification_action_id", postgresql.UUID(as_uuid=False), nullable=False
        ),
        sa.Column(
            "guardian_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "child_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("guard_type", sa.Text(), nullable=False),
        sa.Column("assessment_id", postgresql.UUID(as_uuid=False), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "queue_attempt_count", sa.Integer(), server_default="0", nullable=False
        ),
        sa.Column(
            "next_attempt_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("lease_expires_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("lease_token", postgresql.UUID(as_uuid=False), nullable=True),
        sa.Column("langsmith_run_id", sa.Text(), nullable=True),
        sa.Column("queue_id", sa.Text(), nullable=True),
        sa.Column("skip_reason", sa.Text(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="guard_parent_feedback_review_jobs_pkey"),
        sa.UniqueConstraint(
            "inbound_message_id",
            name="guard_parent_feedback_review_jobs_inbound_key",
        ),
        sa.CheckConstraint(
            "guard_type IN ('security', 'exposure')",
            name="guard_parent_feedback_review_jobs_guard_type_check",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'queue_pending', 'completed', "
            "'failed', 'skipped', 'expired')",
            name="guard_parent_feedback_review_jobs_status_check",
        ),
    )
    op.create_index(
        "ix_guard_parent_feedback_review_jobs_due",
        "guard_parent_feedback_review_jobs",
        ["status", "next_attempt_at"],
    )
    op.create_index(
        "ix_guard_parent_feedback_review_jobs_created",
        "guard_parent_feedback_review_jobs",
        ["status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_guard_parent_feedback_review_jobs_created",
        table_name="guard_parent_feedback_review_jobs",
    )
    op.drop_index(
        "ix_guard_parent_feedback_review_jobs_due",
        table_name="guard_parent_feedback_review_jobs",
    )
    op.drop_table("guard_parent_feedback_review_jobs")
