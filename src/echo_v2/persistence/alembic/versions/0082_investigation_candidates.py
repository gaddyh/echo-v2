"""Investigation human ground truth and regression-candidate decisions.

Revision ID: 0082_investigation_candidates
Revises: 0081_analyzer_categories

Completes the investigation feedback loop's persistence layer:

* ``guard_judge_review_events.ground_truth`` — the explicit human ground
  truth carried by a ``human_review`` event (required by the service for
  ``both_incorrect``; authoritative over verdict-derived labels when
  present). Only ``human_review`` events may carry it, and only as a JSON
  object with a ``decision`` key. Historical events stay NULL — the service
  derives their labels from the persisted analyzer output / judge
  correction, exactly as before.
* ``guard_regression_candidate_decisions`` — approve/reject dispositions
  for investigation-derived canonical Gold regression candidates, uniquely
  keyed by (conversation fingerprint, guard type) so labels for different
  guard types never overwrite each other. Approval binds to the effective
  labeling version and snapshots the sanitized canonical case payload so
  the export can produce the proposal even after the evaluation snapshot
  ages out of retention (privacy: see the retention-matrix row added with
  this change — the row is child-account-cascaded, never anonymous).

Candidates themselves are never persisted — they are derived on read from
review events, evaluation snapshots and the canonical Gold file; only
genuinely non-derivable human decisions are.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0082_investigation_candidates"
down_revision = "0081_analyzer_categories"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "guard_judge_review_events",
        sa.Column("ground_truth", postgresql.JSONB(), nullable=True),
    )
    op.create_check_constraint(
        "guard_judge_review_events_ground_truth_check",
        "guard_judge_review_events",
        "(event_type <> 'human_review' AND ground_truth IS NULL) OR "
        "(event_type = 'human_review' AND (ground_truth IS NULL OR "
        "(jsonb_typeof(ground_truth) = 'object' AND ground_truth ? 'decision')))",
    )
    op.create_table(
        "guard_regression_candidate_decisions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("guard_type", sa.Text(), nullable=False),
        sa.Column("decision", sa.Text(), nullable=False),
        # The approved effective ground truth plus the review event id the
        # approval was derived from — a changed labeling version requires
        # re-approval before the candidate can be exported.
        sa.Column("labeling_version", postgresql.JSONB(), nullable=False),
        # The sanitized canonical case payload, snapshotted at approval
        # time only (NULL for rejections) so approved candidates survive
        # evaluation retention.
        sa.Column("candidate_case", postgresql.JSONB(), nullable=True),
        sa.Column("child_user_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("decided_by", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("decided_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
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
        sa.PrimaryKeyConstraint("id", name="guard_regression_candidate_decisions_pkey"),
        sa.ForeignKeyConstraint(
            ["child_user_id"],
            ["users.id"],
            name="fk_guard_regression_candidate_decisions_child",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["decided_by"],
            ["users.id"],
            name="fk_guard_regression_candidate_decisions_decider",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "fingerprint",
            "guard_type",
            name="guard_regression_candidate_decisions_identity_key",
        ),
        sa.CheckConstraint(
            "guard_type IN ('security', 'exposure', 'newsletter')",
            name="guard_regression_candidate_decisions_guard_type_check",
        ),
        sa.CheckConstraint(
            "decision IN ('approved', 'rejected')",
            name="guard_regression_candidate_decisions_decision_check",
        ),
        sa.CheckConstraint(
            "(decision = 'approved') = (candidate_case IS NOT NULL)",
            name="guard_regression_candidate_decisions_case_state_check",
        ),
    )
    op.create_index(
        "ix_guard_regression_candidate_decisions_decision_decided",
        "guard_regression_candidate_decisions",
        ["decision", "decided_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_guard_regression_candidate_decisions_decision_decided",
        table_name="guard_regression_candidate_decisions",
    )
    op.drop_table("guard_regression_candidate_decisions")
    op.drop_constraint(
        "guard_judge_review_events_ground_truth_check",
        "guard_judge_review_events",
    )
    op.drop_column("guard_judge_review_events", "ground_truth")
