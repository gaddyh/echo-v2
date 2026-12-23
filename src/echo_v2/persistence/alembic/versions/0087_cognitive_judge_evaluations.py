"""Cognitive Judge evaluations — situation-level jobs on the judge outbox.

Revision ID: 0087_cognitive_judge_evaluations
Revises: 0086_guard_incident_reviews
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0087_cognitive_judge_evaluations"
down_revision = "0086_guard_incident_reviews"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "guard_judge_evaluations",
        sa.Column("situation_key", sa.Text(), nullable=True),
    )
    # One judge job per situation: cognitive jobs key on (child, guard
    # type, assessment, prompt version, situation); legacy rows keep the
    # exact 4-column dedup semantics (NULL situation_key coalesces to '').
    op.drop_constraint(
        "guard_judge_evaluations_assessment_key",
        "guard_judge_evaluations",
        type_="unique",
    )
    op.create_index(
        "guard_judge_evaluations_assessment_key",
        "guard_judge_evaluations",
        [
            "child_user_id",
            "guard_type",
            "assessment_id",
            "judge_prompt_version",
            sa.text("COALESCE(situation_key, '')"),
        ],
        unique=True,
    )
    op.drop_constraint(
        "guard_judge_evaluations_guard_type_check",
        "guard_judge_evaluations",
        type_="check",
    )
    op.create_check_constraint(
        "guard_judge_evaluations_guard_type_check",
        "guard_judge_evaluations",
        "guard_type IN ('security', 'exposure', 'newsletter', 'cognitive')",
    )


def downgrade() -> None:
    op.drop_constraint(
        "guard_judge_evaluations_guard_type_check",
        "guard_judge_evaluations",
        type_="check",
    )
    op.create_check_constraint(
        "guard_judge_evaluations_guard_type_check",
        "guard_judge_evaluations",
        "guard_type IN ('security', 'exposure', 'newsletter')",
    )
    op.drop_index(
        "guard_judge_evaluations_assessment_key",
        table_name="guard_judge_evaluations",
    )
    op.create_unique_constraint(
        "guard_judge_evaluations_assessment_key",
        "guard_judge_evaluations",
        ["child_user_id", "guard_type", "assessment_id", "judge_prompt_version"],
    )
    op.drop_column("guard_judge_evaluations", "situation_key")
