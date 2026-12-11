"""Stratified human review sampling for Guard production quality.

Revision ID: 0078_guard_review_samples
Revises: 0077_ai_usage_cache_group

Creates ``guard_review_samples`` — the stratified sampling frame with
frozen one-time selection decisions and the latest human-label
projection — and extends ``guard_judge_review_events`` so representative
human labels and corrections reuse the existing review-event audit
trail (sample-keyed events survive evaluation retention; ad hoc events
keep their existing evaluation-linked CASCADE semantics).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0078_guard_review_samples"
down_revision = "0077_ai_usage_cache_group"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "guard_review_samples",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("evaluation_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("assessment_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("guard_type", sa.Text(), nullable=False),
        sa.Column("analyzer_decision", sa.Text(), nullable=True),
        sa.Column("judge_decision", sa.Text(), nullable=True),
        sa.Column("analyzer_model", sa.Text(), nullable=False),
        sa.Column("analyzer_prompt_version", sa.Text(), nullable=False),
        sa.Column("analyzer_version", sa.Text(), nullable=False),
        sa.Column("judge_model", sa.Text(), nullable=True),
        sa.Column("judge_prompt_version", sa.Text(), nullable=False),
        sa.Column("inclusion_probability", sa.Numeric(6, 5), nullable=True),
        sa.Column("sampling_policy_version", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("exclusion_reason", sa.Text(), nullable=True),
        sa.Column("human_label", sa.Text(), nullable=True),
        sa.Column("reviewer_user_id", postgresql.UUID(as_uuid=False), nullable=True),
        sa.Column(
            "reviewed_at",
            sa.TIMESTAMP(timezone=True),
            nullable=True,
        ),
        sa.Column("evaluation_created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column(
            "selection_decided_at",
            sa.TIMESTAMP(timezone=True),
            nullable=True,
        ),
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
        sa.PrimaryKeyConstraint("id", name="guard_review_samples_pkey"),
        sa.UniqueConstraint(
            "evaluation_id", name="guard_review_samples_evaluation_id_key"
        ),
        sa.CheckConstraint(
            "guard_type IN ('security', 'exposure')",
            name="guard_review_samples_guard_type_check",
        ),
        sa.CheckConstraint(
            "analyzer_decision IS NULL OR analyzer_decision IN ('true', 'false')",
            name="guard_review_samples_analyzer_decision_check",
        ),
        sa.CheckConstraint(
            "judge_decision IS NULL OR judge_decision IN ('true', 'false')",
            name="guard_review_samples_judge_decision_check",
        ),
        sa.CheckConstraint(
            "inclusion_probability IS NULL OR "
            "(inclusion_probability >= 0 AND inclusion_probability <= 1)",
            name="guard_review_samples_probability_check",
        ),
        sa.CheckConstraint(
            "status IN ('selected', 'not_selected', 'reviewed', 'expired', 'excluded')",
            name="guard_review_samples_status_check",
        ),
        sa.CheckConstraint(
            "human_label IS NULL OR "
            "human_label IN ('true', 'false', 'insufficient_information')",
            name="guard_review_samples_label_check",
        ),
        sa.CheckConstraint(
            "(status = 'excluded') = (exclusion_reason IS NOT NULL)",
            name="guard_review_samples_exclusion_state_check",
        ),
        sa.CheckConstraint(
            "status <> 'excluded' OR (inclusion_probability IS NULL "
            "AND sampling_policy_version IS NULL AND human_label IS NULL "
            "AND selection_decided_at IS NULL)",
            name="guard_review_samples_excluded_no_selection_check",
        ),
        sa.CheckConstraint(
            "status = 'excluded' OR (inclusion_probability IS NOT NULL "
            "AND sampling_policy_version IS NOT NULL "
            "AND analyzer_decision IS NOT NULL AND judge_decision IS NOT NULL "
            "AND selection_decided_at IS NOT NULL)",
            name="guard_review_samples_eligible_selection_check",
        ),
        sa.CheckConstraint(
            "status NOT IN ('selected', 'not_selected', 'expired') OR "
            "(human_label IS NULL AND reviewer_user_id IS NULL "
            "AND reviewed_at IS NULL)",
            name="guard_review_samples_unreviewed_check",
        ),
        sa.CheckConstraint(
            "(status = 'reviewed') = (human_label IS NOT NULL AND "
            "reviewer_user_id IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="guard_review_samples_reviewed_check",
        ),
    )
    op.create_index(
        "ix_guard_review_samples_status_eval_created",
        "guard_review_samples",
        ["status", "evaluation_created_at"],
    )
    op.create_index(
        "ix_guard_review_samples_guard_status",
        "guard_review_samples",
        ["guard_type", "status"],
    )
    op.create_index(
        "ix_guard_review_samples_assessment_created",
        "guard_review_samples",
        ["assessment_id", "evaluation_created_at"],
    )

    op.alter_column(
        "guard_judge_review_events",
        "evaluation_id",
        existing_type=postgresql.UUID(as_uuid=False),
        nullable=True,
    )
    op.add_column(
        "guard_judge_review_events",
        sa.Column("sample_id", postgresql.UUID(as_uuid=False), nullable=True),
    )
    op.create_foreign_key(
        "fk_guard_judge_review_events_sample",
        "guard_judge_review_events",
        "guard_review_samples",
        ["sample_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_constraint(
        "guard_judge_review_events_payload_check", "guard_judge_review_events"
    )
    op.create_check_constraint(
        "guard_judge_review_events_payload_check",
        "guard_judge_review_events",
        "(event_type = 'snapshot_viewed' AND human_verdict IS NULL) OR "
        "(event_type = 'human_review' AND human_verdict IS NOT NULL AND "
        "human_verdict IN ('analyzer_correct', 'judge_correct', "
        "'both_incorrect', 'insufficient_information') AND sample_id IS NULL) OR "
        "(event_type = 'representative_review' AND human_verdict IS NOT NULL AND "
        "human_verdict IN ('true', 'false', 'insufficient_information') AND "
        "sample_id IS NOT NULL AND evaluation_id IS NULL)",
    )
    op.create_index(
        "ix_guard_judge_review_events_sample_created",
        "guard_judge_review_events",
        ["sample_id", "created_at"],
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM guard_judge_review_events "
        "WHERE sample_id IS NOT NULL OR evaluation_id IS NULL"
    )
    op.drop_index(
        "ix_guard_judge_review_events_sample_created",
        table_name="guard_judge_review_events",
    )
    op.drop_constraint(
        "guard_judge_review_events_payload_check", "guard_judge_review_events"
    )
    op.create_check_constraint(
        "guard_judge_review_events_payload_check",
        "guard_judge_review_events",
        "(event_type = 'snapshot_viewed' AND human_verdict IS NULL) OR "
        "(event_type = 'human_review' AND human_verdict IS NOT NULL AND human_verdict IN "
        "('analyzer_correct', 'judge_correct', 'both_incorrect', "
        "'insufficient_information'))",
    )
    op.drop_constraint(
        "fk_guard_judge_review_events_sample", "guard_judge_review_events"
    )
    op.drop_column("guard_judge_review_events", "sample_id")
    op.alter_column(
        "guard_judge_review_events",
        "evaluation_id",
        existing_type=postgresql.UUID(as_uuid=False),
        nullable=False,
    )
    op.drop_index(
        "ix_guard_review_samples_assessment_created",
        table_name="guard_review_samples",
    )
    op.drop_index(
        "ix_guard_review_samples_guard_status",
        table_name="guard_review_samples",
    )
    op.drop_index(
        "ix_guard_review_samples_status_eval_created",
        table_name="guard_review_samples",
    )
    op.drop_table("guard_review_samples")
