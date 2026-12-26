"""message_enrichments.source_edited_at — revision-aware enrichment.

Review finding (2026-12-26): editing a media caption or replacing a URL
did not invalidate the cached enrichment — the analyzer could receive
the ORIGINAL content (the completed enrichment text) and incorrectly
checkpoint the edited message as analyzed. The enrichment is now
revision-aware: each row records the message's ``edited_at`` at
production time (``source_edited_at``; NULL = produced from a
never-edited message), and a completed/terminal row is only used when
its recorded revision matches the message's CURRENT ``edited_at`` — a
row produced from a different revision is stale, never a cache hit, and
re-claimable (fresh attempts). This also fences the in-flight race: a
producer that read pre-edit content completes with the pre-edit
revision and can never satisfy the post-edit comparison. Nullable and
additive: pre-existing rows keep NULL (produced from never-edited
messages, which is what they are).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0100_enrichment_source_revision"
down_revision = "0099_messages_edited_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "message_enrichments",
        sa.Column("source_edited_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("message_enrichments", "source_edited_at")
