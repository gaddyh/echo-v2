"""messages.edited_at — the WhatsApp edit timestamp of the last applied edit.

Revision ID: 0099_messages_edited_at
Revises: 0098_waha_upgrade_checks

Bot MESSAGE_EDIT application (the @bot namespace support): the column is
the monotonic ordering guard for edit application — an edit only
overwrites the persisted text when it is the same-or-newer edit of the
target message (``edited_at IS NULL OR edited_at <= :edited_at``), so an
out-of-order or duplicate redelivery of an older edit can never
regress a newer edit's final text. Nullable and additive: pre-existing
rows keep NULL (never edited).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0099_messages_edited_at"
down_revision = "0098_waha_upgrade_checks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("messages", "edited_at")
