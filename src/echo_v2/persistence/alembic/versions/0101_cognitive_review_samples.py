"""Extend the shared representative review frame to cognitive situations.

Existing binary rows and labels remain byte-for-byte unchanged.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0101_cognitive_review_samples"
down_revision = "0100_enrichment_source_revision"
branch_labels = None
depends_on = None

_TABLE = "guard_review_samples"
_EVENTS = "guard_judge_review_events"
_EVENT_NAME = "guard_judge_review_events_payload_check"


def _event_constraint(cognitive: bool) -> str:
    labels = "'true', 'false', 'insufficient_information'"
    if cognitive:
        labels += ", 'alert', 'no_alert', 'review'"
    return (
        "(event_type = 'snapshot_viewed' AND human_verdict IS NULL) OR "
        "(event_type = 'human_review' AND human_verdict IS NOT NULL AND human_verdict IN "
        "('analyzer_correct', 'judge_correct', 'both_incorrect', 'insufficient_information') "
        "AND sample_id IS NULL) OR "
        "(event_type = 'representative_review' AND human_verdict IS NOT NULL AND "
        f"human_verdict IN ({labels}) AND sample_id IS NOT NULL AND evaluation_id IS NULL)"
    )


def _constraints(cognitive: bool) -> None:
    guards = "'security', 'exposure', 'newsletter'" + (
        ", 'cognitive'" if cognitive else ""
    )
    name = "guard_review_samples_guard_type_check"
    op.drop_constraint(name, _TABLE, type_="check")
    op.create_check_constraint(name, _TABLE, f"guard_type IN ({guards})")
    for column in ("analyzer_decision", "judge_decision", "human_label"):
        name = f"guard_review_samples_{'label' if column == 'human_label' else column}_check"
        binary = "'true', 'false'"
        ternary = "'alert', 'no_alert', 'review'"
        if column == "human_label":
            binary += ", 'insufficient_information'"
            ternary += ", 'insufficient_information'"
        check = f"{column} IS NULL OR {column} IN ({binary})"
        if cognitive:
            check = (
                f"{column} IS NULL OR (guard_type = 'cognitive' AND {column} IN ({ternary})) "
                f"OR (guard_type <> 'cognitive' AND {column} IN ({binary}))"
            )
        op.drop_constraint(name, _TABLE, type_="check")
        op.create_check_constraint(name, _TABLE, check)
    op.drop_constraint(_EVENT_NAME, _EVENTS, type_="check")
    op.create_check_constraint(_EVENT_NAME, _EVENTS, _event_constraint(cognitive))


def upgrade() -> None:
    op.add_column(
        _TABLE, sa.Column("situation_key", sa.Text(), nullable=False, server_default="")
    )
    _constraints(True)
    op.create_check_constraint(
        "guard_review_samples_situation_key_check",
        _TABLE,
        "(guard_type = 'cognitive' AND situation_key <> '') OR "
        "(guard_type <> 'cognitive' AND situation_key = '')",
    )
    op.create_index(
        "ix_guard_review_samples_population",
        _TABLE,
        ["guard_type", "assessment_id", "situation_key", "evaluation_created_at"],
    )


def downgrade() -> None:
    # Restoring the binary constraints must never silently delete a human label.
    if (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM guard_review_samples WHERE guard_type = 'cognitive')"
            )
        )
        .scalar()
    ):
        raise RuntimeError(
            "Cognitive samples exist; downgrade would invalidate retained review history"
        )
    op.drop_index("ix_guard_review_samples_population", table_name=_TABLE)
    op.drop_constraint(
        "guard_review_samples_situation_key_check", _TABLE, type_="check"
    )
    _constraints(False)
    op.drop_column(_TABLE, "situation_key")
