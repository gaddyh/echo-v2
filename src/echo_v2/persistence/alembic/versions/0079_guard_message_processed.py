"""Per-message Guard processing state for bounded incremental batches.

Revision ID: 0079_guard_message_processed
Revises: 0078_guard_review_samples

Adds ``messages.guard_processed_at`` — the durable per-message processing
checkpoint for the Guard Baseline B analysis pipeline — plus a partial index
over unprocessed messages. Existing rows are backfilled as processed at
migration time: pre-migration processed-ness is unknowable (the old pipeline
tracked only a per-chat activity version), and treating the entire message
history as an unprocessed multi-day backlog would re-analyze weeks of old
conversations after deploy. Messages pending at deploy are skipped once
(accepted one-time transition tradeoff); messages ingested after the
migration start out pending normally.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0079_guard_message_processed"
down_revision = "0078_guard_review_samples"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column("guard_processed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute("UPDATE messages SET guard_processed_at = NOW()")
    op.create_index(
        "ix_messages_guard_pending",
        "messages",
        ["user_id", "chat_id", "timestamp"],
        postgresql_where=sa.text("guard_processed_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_messages_guard_pending", table_name="messages")
    op.drop_column("messages", "guard_processed_at")
