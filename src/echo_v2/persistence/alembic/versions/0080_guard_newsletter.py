"""Add Newsletter Guard assessments and widen guard-type checks.

Revision ID: 0080_guard_newsletter
Revises: 0079_guard_message_processed

Adds the ``guard_newsletter_assessments`` table for the third Guard
analyzer (one-way ``@newsletter`` channel content screening — content
incidents, no child-role/identity columns) and widens the constrained
``guard_type``/``alert_type`` value sets to admit ``'newsletter'`` so
newsletter assessments can participate in the shared judge outbox,
representative review sampling, parent feedback, and the Incident
Tracker. Every change is additive: a new table with CASCADE foreign keys
and CHECK-constraint value widenings (drop + re-add, no data rewrite);
existing rows are untouched and the running pre-migration app version
remains fully compatible.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0080_guard_newsletter"
down_revision = "0079_guard_message_processed"
branch_labels = None
depends_on = None

_GUARD_TYPE_CHECKS = (
    "guard_judge_evaluations",
    "guard_review_samples",
    "guard_parent_feedback",
    "guard_parent_feedback_events",
    "guard_parent_feedback_review_jobs",
)


def upgrade() -> None:
    op.create_table(
        "guard_newsletter_assessments",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("child_user_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("connection_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("chat_id", sa.Text(), nullable=False),
        sa.Column("chat_type", sa.Text(), nullable=False),
        sa.Column("chat_name", sa.Text(), server_default="", nullable=False),
        sa.Column("timezone", sa.Text(), nullable=False),
        sa.Column("window_start", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("window_end", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("parent_should_know", sa.Boolean(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("evidence_message_ids", postgresql.JSONB(), nullable=False),
        sa.Column("input_message_ids", postgresql.JSONB(), nullable=False),
        sa.Column("input_content_hash", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("prompt_version", sa.Text(), nullable=False),
        sa.Column("analyzer_version", sa.Text(), nullable=False),
        sa.Column(
            "truncated", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column(
            "omitted_message_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("diagnostics", postgresql.JSONB(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("first_detected_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("last_evidence_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="guard_newsletter_assessments_pkey"),
        sa.ForeignKeyConstraint(["child_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["connection_id"], ["whatsapp_connections.id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "chat_type IN ('channel')",
            name="guard_newsletter_assessments_chat_type_check",
        ),
    )
    op.create_index(
        "ix_guard_newsletter_assessments_child_chat_created",
        "guard_newsletter_assessments",
        ["child_user_id", "chat_id", "created_at"],
    )
    op.create_index(
        "ix_guard_newsletter_assessments_created_at",
        "guard_newsletter_assessments",
        ["created_at"],
    )
    for table in _GUARD_TYPE_CHECKS:
        op.drop_constraint(f"{table}_guard_type_check", table, type_="check")
        op.create_check_constraint(
            f"{table}_guard_type_check",
            table,
            "guard_type IN ('security', 'exposure', 'newsletter')",
        )
    op.drop_constraint(
        "alerted_incidents_alert_type_check", "alerted_incidents", type_="check"
    )
    op.create_check_constraint(
        "alerted_incidents_alert_type_check",
        "alerted_incidents",
        "alert_type IN ('security', 'exposure', 'newsletter')",
    )


def downgrade() -> None:
    op.drop_constraint(
        "alerted_incidents_alert_type_check", "alerted_incidents", type_="check"
    )
    op.create_check_constraint(
        "alerted_incidents_alert_type_check",
        "alerted_incidents",
        "alert_type IN ('security', 'exposure')",
    )
    for table in _GUARD_TYPE_CHECKS:
        op.drop_constraint(f"{table}_guard_type_check", table, type_="check")
        op.create_check_constraint(
            f"{table}_guard_type_check",
            table,
            "guard_type IN ('security', 'exposure')",
        )
    op.drop_index(
        "ix_guard_newsletter_assessments_created_at",
        table_name="guard_newsletter_assessments",
    )
    op.drop_index(
        "ix_guard_newsletter_assessments_child_chat_created",
        table_name="guard_newsletter_assessments",
    )
    op.drop_table("guard_newsletter_assessments")
