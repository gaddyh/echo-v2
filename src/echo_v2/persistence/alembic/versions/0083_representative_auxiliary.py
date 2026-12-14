"""Representative auxiliary labels on review events.

Revision ID: 0083_representative_auxiliary
Revises: 0082_investigation_candidates

Extends the existing event infrastructure (no new tables, no new
annotation workflow) so ``representative_review`` events may carry the
OPTIONAL human-validated auxiliary labels collected during the blind
representative review — Security ``category`` + ``child_role``, Exposure
``category``, Newsletter ``category`` — on the same ``ground_truth``
JSONB column ``human_review`` events already use.

The binary decision stays in ``human_verdict`` (PPI remains strictly
binary — the quality estimator never reads auxiliary labels); the
auxiliary payload is an object WITHOUT a ``decision`` key, so the
decision/auxiliary split is enforced at the database level exactly like
the human-review pairing. Field-level provenance is preserved by the
append-only event audit trail: each label event carries the auxiliary
labels submitted with it, and corrections append new events.

Historical events stay untouched (NULL payload — auxiliary labels are
optional and simply absent).
"""

from __future__ import annotations

from alembic import op

revision = "0083_representative_auxiliary"
down_revision = "0082_investigation_candidates"
branch_labels = None
depends_on = None

_GROUND_TRUTH_CHECK = (
    "(event_type NOT IN ('human_review', 'representative_review') "
    "AND ground_truth IS NULL) OR "
    "(event_type = 'human_review' AND (ground_truth IS NULL OR "
    "(jsonb_typeof(ground_truth) = 'object' AND ground_truth ? 'decision'))) OR "
    "(event_type = 'representative_review' AND (ground_truth IS NULL OR "
    "(jsonb_typeof(ground_truth) = 'object' "
    "AND NOT (ground_truth ? 'decision'))))"
)


def upgrade() -> None:
    op.drop_constraint(
        "guard_judge_review_events_ground_truth_check",
        "guard_judge_review_events",
        type_="check",
    )
    op.create_check_constraint(
        "guard_judge_review_events_ground_truth_check",
        "guard_judge_review_events",
        _GROUND_TRUTH_CHECK,
    )


def downgrade() -> None:
    # Any representative auxiliary payloads are dropped with the
    # constraint restoration (the binary labels in human_verdict are
    # untouched — the estimator never read the auxiliary payloads).
    op.execute(
        "UPDATE guard_judge_review_events SET ground_truth = NULL "
        "WHERE event_type = 'representative_review'"
    )
    op.drop_constraint(
        "guard_judge_review_events_ground_truth_check",
        "guard_judge_review_events",
        type_="check",
    )
    op.create_check_constraint(
        "guard_judge_review_events_ground_truth_check",
        "guard_judge_review_events",
        "(event_type <> 'human_review' AND ground_truth IS NULL) OR "
        "(event_type = 'human_review' AND (ground_truth IS NULL OR "
        "(jsonb_typeof(ground_truth) = 'object' AND ground_truth ? 'decision')))",
    )
