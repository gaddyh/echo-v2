"""Add durable outbox for asynchronous Guard judge evaluations.

Revision ID: 0072_guard_judge_evaluations
Revises: 0071_challenge_open_unique
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0072_guard_judge_evaluations"
down_revision = "0071_challenge_open_unique"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "guard_judge_evaluations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "child_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("guard_type", sa.Text(), nullable=False),
        sa.Column("assessment_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("serialized_input", sa.Text(), nullable=False),
        sa.Column("analyzer_output", postgresql.JSONB(), nullable=False),
        sa.Column("analyzer_model", sa.Text(), nullable=False),
        sa.Column("analyzer_prompt_version", sa.Text(), nullable=False),
        sa.Column("analyzer_version", sa.Text(), nullable=False),
        sa.Column("analyzer_policy", sa.Text(), nullable=False),
        sa.Column("context_hash", sa.Text(), nullable=False),
        sa.Column("judge_prompt_version", sa.Text(), nullable=False),
        sa.Column("configured_judge_model", sa.Text(), nullable=False),
        sa.Column("configured_judge_provider", sa.Text(), nullable=False),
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
        sa.Column("reserved_cost_usd", sa.Numeric(12, 6), nullable=True),
        sa.Column("budget_date", sa.Date(), nullable=True),
        sa.Column("judge_result", postgresql.JSONB(), nullable=True),
        sa.Column("judge_model", sa.Text(), nullable=True),
        sa.Column("judge_provider", sa.Text(), nullable=True),
        sa.Column("judge_run_id", sa.Text(), nullable=True),
        sa.Column("judge_run_start_time", sa.Text(), nullable=True),
        sa.Column("queue_id", sa.Text(), nullable=True),
        sa.Column("latency_ms", sa.Float(), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column("estimated_cost_usd", sa.Numeric(12, 6), nullable=True),
        sa.Column("price_version", sa.Text(), nullable=True),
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
        sa.PrimaryKeyConstraint("id", name="guard_judge_evaluations_pkey"),
        sa.UniqueConstraint(
            "child_user_id",
            "guard_type",
            "assessment_id",
            "judge_prompt_version",
            name="guard_judge_evaluations_assessment_key",
        ),
        sa.CheckConstraint(
            "guard_type IN ('security', 'exposure')",
            name="guard_judge_evaluations_guard_type_check",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'queue_pending', 'completed', 'failed', 'skipped')",
            name="guard_judge_evaluations_status_check",
        ),
    )
    op.create_index(
        "ix_guard_judge_evaluations_due",
        "guard_judge_evaluations",
        ["status", "next_attempt_at"],
    )
    op.create_index(
        "ix_guard_judge_evaluations_created",
        "guard_judge_evaluations",
        ["status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_guard_judge_evaluations_created", table_name="guard_judge_evaluations"
    )
    op.drop_index(
        "ix_guard_judge_evaluations_due", table_name="guard_judge_evaluations"
    )
    op.drop_table("guard_judge_evaluations")
