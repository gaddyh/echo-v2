"""Cognitive regression candidates — the decisions table admits 'cognitive'.

Revision ID: 0088_cognitive_candidates
Revises: 0087_cognitive_judge_evaluations

Cognitive feedback (situation-level Cognitive Judge human reviews and
operator incident reviews of Cognitive assessments) enters the ONE
shared regression-candidate lifecycle as ``guard_type='cognitive'``
candidates — the three-valued situation decision plus the
human-confirmed stage expectations, never reduced to the binary
Security/Exposure labels. This migration only widens the
``guard_type`` CHECK of ``guard_regression_candidate_decisions`` so
approve/reject dispositions can be recorded for cognitive candidates;
no data is backfilled and no existing row changes meaning.
"""

from __future__ import annotations

from alembic import op

revision = "0088_cognitive_candidates"
down_revision = "0087_cognitive_judge_evaluations"
branch_labels = None
depends_on = None

_TABLE = "guard_regression_candidate_decisions"
_CONSTRAINT = "guard_regression_candidate_decisions_guard_type_check"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(
        _CONSTRAINT,
        _TABLE,
        "guard_type IN ('security', 'exposure', 'newsletter', 'cognitive')",
    )


def downgrade() -> None:
    # Cognitive dispositions cannot exist under the restored constraint —
    # they are removed explicitly (candidate snapshots are re-derivable
    # from the live review events while those survive retention).
    op.execute(
        "DELETE FROM guard_regression_candidate_decisions "
        "WHERE guard_type = 'cognitive'"
    )
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(
        _CONSTRAINT,
        _TABLE,
        "guard_type IN ('security', 'exposure', 'newsletter')",
    )
