"""Add retrospective evaluation publishing state and its short-lived outbox.

Revision ID: 0075_eval_publications
Revises: 0074_guard_judge_review_events
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0075_langsmith_evaluation_publications"
down_revision = "0074_guard_judge_review_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "guard_judge_evaluations",
        sa.Column("evaluation_run_id", sa.Text(), nullable=True),
    )
    op.add_column(
        "guard_judge_evaluations",
        sa.Column("evaluation_run_start_time", sa.Text(), nullable=True),
    )
    op.create_table(
        "evaluation_publications",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("case_key", sa.Text(), nullable=False),
        sa.Column("case_type", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column(
            "queue_ids",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "queued_queue_ids",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("revision", sa.Integer(), server_default="1", nullable=False),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "next_attempt_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("lease_expires_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("lease_token", postgresql.UUID(as_uuid=False), nullable=True),
        sa.Column("run_id", sa.Text(), nullable=True),
        sa.Column("run_start_time", sa.Text(), nullable=True),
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
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="evaluation_publications_pkey"),
        sa.UniqueConstraint("case_key", name="evaluation_publications_case_key"),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'expired')",
            name="evaluation_publications_status_check",
        ),
    )
    op.create_index(
        "ix_evaluation_publications_due",
        "evaluation_publications",
        ["status", "next_attempt_at", "lease_expires_at"],
    )
    op.create_index(
        "ix_evaluation_publications_expiry",
        "evaluation_publications",
        ["expires_at"],
    )
    op.create_index(
        "ix_evaluation_publications_terminal_cleanup",
        "evaluation_publications",
        ["status", "updated_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_evaluation_publications_terminal_cleanup",
        table_name="evaluation_publications",
    )
    op.drop_index(
        "ix_evaluation_publications_expiry", table_name="evaluation_publications"
    )
    op.drop_index(
        "ix_evaluation_publications_due", table_name="evaluation_publications"
    )
    op.drop_table("evaluation_publications")
    op.drop_column("guard_judge_evaluations", "evaluation_run_start_time")
    op.drop_column("guard_judge_evaluations", "evaluation_run_id")
