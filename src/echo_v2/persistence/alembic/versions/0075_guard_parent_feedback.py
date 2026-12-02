"""Guard parent usefulness feedback (Phase 1).

Two tables:

* ``guard_parent_feedback`` — the single effective rating per
  ``(notification_action_id, guardian_user_id)`` pair. The notification
  action ID is the durable scheduled-action UUID of the Guard notification
  that carried the feedback buttons. The assessment ID is a nullable raw
  UUID correlation (no FK) so analysis cleanup is never blocked.
* ``guard_parent_feedback_events`` — append-only, one row per distinct
  inbound WhatsApp message ID (the idempotency boundary for duplicate
  webhook deliveries).

Parent feedback is a *perceived usefulness* signal. It is deliberately kept
separate from WaitingForMe feedback, operator review feedback
(``guard_analysis_feedback``) and judge evaluations.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0075_guard_parent_feedback"
down_revision = "0074_guard_judge_review_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "guard_parent_feedback",
        sa.Column(
            "notification_action_id", postgresql.UUID(as_uuid=False), nullable=False
        ),
        sa.Column(
            "guardian_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "child_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("guard_type", sa.Text(), nullable=False),
        sa.Column("assessment_id", postgresql.UUID(as_uuid=False), nullable=True),
        sa.Column("rating", sa.Text(), nullable=False),
        sa.Column("inbound_message_id", sa.Text(), nullable=False),
        sa.Column("provider_timestamp", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "thank_you_scheduled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint(
            "notification_action_id",
            "guardian_user_id",
            name="guard_parent_feedback_pkey",
        ),
        sa.CheckConstraint(
            "rating IN ('helpful', 'not_helpful')",
            name="guard_parent_feedback_rating_check",
        ),
        sa.CheckConstraint(
            "guard_type IN ('security', 'exposure')",
            name="guard_parent_feedback_guard_type_check",
        ),
    )
    op.create_index(
        "ix_guard_parent_feedback_guardian_created",
        "guard_parent_feedback",
        ["guardian_user_id", "created_at"],
    )
    op.create_index(
        "ix_guard_parent_feedback_child_created",
        "guard_parent_feedback",
        ["child_user_id", "created_at"],
    )

    op.create_table(
        "guard_parent_feedback_events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "notification_action_id", postgresql.UUID(as_uuid=False), nullable=False
        ),
        sa.Column(
            "guardian_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "child_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("guard_type", sa.Text(), nullable=False),
        sa.Column("rating", sa.Text(), nullable=False),
        sa.Column("inbound_message_id", sa.Text(), nullable=False, unique=True),
        sa.Column("provider_timestamp", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "persisted_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id", name="guard_parent_feedback_events_pkey"),
        sa.CheckConstraint(
            "rating IN ('helpful', 'not_helpful')",
            name="guard_parent_feedback_events_rating_check",
        ),
        sa.CheckConstraint(
            "guard_type IN ('security', 'exposure')",
            name="guard_parent_feedback_events_guard_type_check",
        ),
    )
    op.create_index(
        "ix_guard_parent_feedback_events_action",
        "guard_parent_feedback_events",
        ["notification_action_id"],
    )
    op.create_index(
        "ix_guard_parent_feedback_events_guardian_persisted",
        "guard_parent_feedback_events",
        ["guardian_user_id", "persisted_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_guard_parent_feedback_events_guardian_persisted",
        table_name="guard_parent_feedback_events",
    )
    op.drop_index(
        "ix_guard_parent_feedback_events_action",
        table_name="guard_parent_feedback_events",
    )
    op.drop_table("guard_parent_feedback_events")
    op.drop_index(
        "ix_guard_parent_feedback_child_created",
        table_name="guard_parent_feedback",
    )
    op.drop_index(
        "ix_guard_parent_feedback_guardian_created",
        table_name="guard_parent_feedback",
    )
    op.drop_table("guard_parent_feedback")
