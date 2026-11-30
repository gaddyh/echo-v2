"""Add time-window indexes for Guard Judge Operations Center aggregates.

Revision ID: 0073_guard_judge_reporting_indexes
Revises: 0072_guard_judge_evaluations
"""

from __future__ import annotations

from alembic import op

revision = "0073_guard_judge_reporting_indexes"
down_revision = "0072_guard_judge_evaluations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_guard_judge_evaluations_created_at",
        "guard_judge_evaluations",
        ["created_at"],
    )
    op.create_index(
        "ix_guard_judge_evaluations_budget_date",
        "guard_judge_evaluations",
        ["budget_date"],
    )
    op.create_index(
        "ix_guard_simple_assessments_created_at",
        "guard_simple_assessments",
        ["created_at"],
    )
    op.create_index(
        "ix_guard_exposure_assessments_created_at",
        "guard_exposure_assessments",
        ["created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_guard_judge_evaluations_budget_date",
        table_name="guard_judge_evaluations",
    )
    op.drop_index(
        "ix_guard_exposure_assessments_created_at",
        table_name="guard_exposure_assessments",
    )
    op.drop_index(
        "ix_guard_simple_assessments_created_at",
        table_name="guard_simple_assessments",
    )
    op.drop_index(
        "ix_guard_judge_evaluations_created_at",
        table_name="guard_judge_evaluations",
    )
