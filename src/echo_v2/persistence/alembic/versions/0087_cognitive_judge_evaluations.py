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
    # NOT NULL with '' server default: every legacy row backfills to the
    # empty situation key, so the assessment-level dedup semantics of the
    # binary guards are preserved exactly.
    op.add_column(
        "guard_judge_evaluations",
        sa.Column("situation_key", sa.Text(), nullable=False, server_default=""),
    )
    # Replace the 4-column unique constraint with a 5-column unique
    # constraint under the SAME name: the deployed worker enqueues with
    # ON CONFLICT ON CONSTRAINT guard_judge_evaluations_assessment_key,
    # and a same-named constraint (not an expression index) keeps that
    # arbiter valid for old workers throughout a rolling deploy. Old
    # workers never set situation_key ('' default); new workers pass a
    # per-situation key for Cognitive Judge jobs.
    op.drop_constraint(
        "guard_judge_evaluations_assessment_key",
        "guard_judge_evaluations",
        type_="unique",
    )
    op.create_unique_constraint(
        "guard_judge_evaluations_assessment_key",
        "guard_judge_evaluations",
        [
            "child_user_id",
            "guard_type",
            "assessment_id",
            "judge_prompt_version",
            "situation_key",
        ],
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
    op.drop_constraint(
        "guard_judge_evaluations_assessment_key",
        "guard_judge_evaluations",
        type_="unique",
    )
    op.create_unique_constraint(
        "guard_judge_evaluations_assessment_key",
        "guard_judge_evaluations",
        ["child_user_id", "guard_type", "assessment_id", "judge_prompt_version"],
    )
    op.drop_column("guard_judge_evaluations", "situation_key")
