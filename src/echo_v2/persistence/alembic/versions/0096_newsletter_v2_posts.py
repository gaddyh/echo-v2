"""Newsletter V2 per-post assessments and link records.

Revision ID: 0096_newsletter_v2_posts
Revises: 0095_newsletter_link_cache

Per-post persistence for the GuardMyTeen Newsletter V2 integration
(steps B–C). Posts are independent broadcast items — each post's
decision and retry eligibility persist independently:

- ``newsletter_post_assessments`` — one row per (child, chat, post
  message): the current notification decision (when the post has
  one), the derived evidence availability, and the operational state
  (``fully_assessed`` / ``partially_assessed`` /
  ``awaiting_evidence`` / ``terminally_unavailable`` /
  ``semantically_unresolved``). Completed states mark the message
  Guard-processed; ``awaiting_evidence`` posts stay pending for
  reevaluation when new evidence arrives (never silently completed by
  a no-alert decision, never treated as negatives).
- ``newsletter_post_links`` — one row per (child, chat, post message,
  link index): the original URL and its inspection state with bounded
  retry scheduling (attempts, ``next_retry_at``). ``link_index`` is
  the order of first appearance in the post's immutable original
  content, so per-post link references stay stable across retries,
  restarts and day boundaries.

Both tables are child-scoped (never shared across children — that is
the separate eligibility-screened shared cache). Additive and
backward-compatible: created empty; only the Newsletter V2 pipeline
(``GUARD_NEWSLETTER_ANALYZER_V2_ENABLED``, default off) writes here.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0096_newsletter_v2_posts"
down_revision = "0095_newsletter_link_cache"
branch_labels = None
depends_on = None

_POSTS = "newsletter_post_assessments"
_LINKS = "newsletter_post_links"


def upgrade() -> None:
    op.create_table(
        _POSTS,
        sa.Column(
            "id", UUID, primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column(
            "child_user_id",
            UUID,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chat_id", sa.Text, nullable=False),
        sa.Column(
            "connection_id",
            UUID,
            sa.ForeignKey("whatsapp_connections.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("message_id", sa.Text, nullable=False),
        sa.Column("post_state", sa.Text, nullable=False),
        sa.Column("parent_should_know", sa.Boolean, nullable=True),
        sa.Column(
            "harm_categories",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("severity", sa.Text, nullable=True),
        sa.Column("reasoning", sa.Text, nullable=True),
        sa.Column(
            "evidence_refs",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "evidence_message_ids",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("evidence_status", sa.Text, nullable=True),
        sa.Column(
            "missing_evidence_refs",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "retry_recommended",
            sa.Boolean,
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("next_retry_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("input_content_hash", sa.Text, nullable=True),
        sa.Column("analyzer_version", sa.Text, nullable=False, server_default=""),
        sa.Column("prompt_version", sa.Text, nullable=False, server_default=""),
        sa.Column("model", sa.Text, nullable=False, server_default=""),
        sa.Column("published_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("completed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("error_code", sa.Text, nullable=True),
        sa.Column("diagnostics", JSONB, nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "child_user_id",
            "chat_id",
            "message_id",
            name="uq_newsletter_posts_child_chat_message",
        ),
        sa.CheckConstraint(
            "post_state IN ('fully_assessed', 'partially_assessed', "
            "'awaiting_evidence', 'terminally_unavailable', "
            "'semantically_unresolved')",
            name="newsletter_posts_state_check",
        ),
        sa.CheckConstraint(
            "evidence_status IS NULL OR evidence_status IN "
            "('sufficient', 'pending', 'unavailable')",
            name="newsletter_posts_evidence_status_check",
        ),
        sa.CheckConstraint(
            "severity IS NULL OR severity IN ('none', 'low', 'moderate', 'high')",
            name="newsletter_posts_severity_check",
        ),
    )
    op.create_index(
        "ix_newsletter_posts_awaiting",
        _POSTS,
        ["child_user_id", "chat_id"],
        postgresql_where=sa.text("post_state = 'awaiting_evidence'"),
    )
    op.create_index(
        "ix_newsletter_posts_next_retry",
        _POSTS,
        ["child_user_id", "chat_id", "next_retry_at"],
    )

    op.create_table(
        _LINKS,
        sa.Column(
            "id", UUID, primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column(
            "child_user_id",
            UUID,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chat_id", sa.Text, nullable=False),
        sa.Column("message_id", sa.Text, nullable=False),
        sa.Column("link_index", sa.Integer, nullable=False),
        sa.Column("url", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("content_kind", sa.Text, nullable=False, server_default="unknown"),
        sa.Column("destination_domain", sa.Text, nullable=True),
        sa.Column("resolved_url", sa.Text, nullable=True),
        sa.Column(
            "extracted", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "media_evidence",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("error_code", sa.Text, nullable=True),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("next_retry_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "cache_hit", sa.Boolean, nullable=False, server_default=sa.text("false")
        ),
        sa.Column("fetched_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "child_user_id",
            "chat_id",
            "message_id",
            "link_index",
            name="uq_newsletter_links_child_chat_message_index",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'fetched', 'awaiting_retry', "
            "'deferred_budget', 'inaccessible')",
            name="newsletter_links_status_check",
        ),
        sa.CheckConstraint(
            "content_kind IN ('webpage', 'image', 'video', 'audio', 'document', 'unknown')",
            name="newsletter_links_content_kind_check",
        ),
    )
    op.create_index(
        "ix_newsletter_links_next_retry",
        _LINKS,
        ["child_user_id", "chat_id", "next_retry_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_newsletter_links_next_retry", table_name=_LINKS)
    op.drop_table(_LINKS)
    op.drop_index("ix_newsletter_posts_next_retry", table_name=_POSTS)
    op.drop_index("ix_newsletter_posts_awaiting", table_name=_POSTS)
    op.drop_table(_POSTS)
