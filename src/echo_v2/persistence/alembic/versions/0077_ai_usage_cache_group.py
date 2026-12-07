"""Add cache_group to ai_usage_events for chat-scoped cache telemetry.

``logical_ref`` remains the per-assessment debugging/attribution key. For
call sites whose ``logical_ref`` is not chat-scoped (e.g. Guard judges,
which key by ``assessment_id``), ``cache_group`` carries a stable
chat-scoped grouping key (child + chat) used only by the Operations
Center prompt-cache elapsed-time metrics. Nullable; existing rows are
unaffected and simply fall back to ``logical_ref`` for grouping.

Revision ID: 0077_ai_usage_cache_group
Revises: 0076_guard_parent_feedback_review
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0077_ai_usage_cache_group"
down_revision = "0076_guard_feedback_review_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "ai_usage_events",
        sa.Column("cache_group", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("ai_usage_events", "cache_group")
