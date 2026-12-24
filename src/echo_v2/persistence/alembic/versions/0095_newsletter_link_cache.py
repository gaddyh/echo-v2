"""Newsletter V2 shared link cache — cross-child public link inspections.

Revision ID: 0095_newsletter_link_cache
Revises: 0094_sender_alias_keys

The privacy-safe shared cache for Newsletter V2 link inspections
(GuardMyTeen Newsletter V2 integration, step B). Only
eligibility-screened PUBLIC link inspections are stored here:

- keyed by ``(url_fingerprint, inspection_version)`` — the sha256 of
  the normalized URL plus the inspection version for version-based
  invalidation (a version bump makes old rows invisible, never
  re-read);
- success records expire after 7 days, failure records after 24
  hours (``expires_at`` — reads treat an expired record as a miss and
  the next inspection overwrites it);
- shared records carry NO child-specific information: no child id, no
  chat id, no message references — only the destination content an
  any parent could fetch publicly.

Additive and backward-compatible: the table is created empty and only
the Newsletter V2 link inspector writes to it
(``GUARD_NEWSLETTER_ANALYZER_V2_ENABLED``, default off).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0095_newsletter_link_cache"
down_revision = "0094_sender_alias_keys"
branch_labels = None
depends_on = None

_TABLE = "newsletter_shared_link_cache"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column(
            "id", UUID, primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column("url_fingerprint", sa.Text, nullable=False),
        sa.Column("inspection_version", sa.Text, nullable=False),
        sa.Column("success", sa.Boolean, nullable=False),
        sa.Column("content_kind", sa.Text, nullable=False, server_default="unknown"),
        sa.Column("destination_domain", sa.Text, nullable=True),
        sa.Column("resolved_url", sa.Text, nullable=True),
        sa.Column(
            "extracted",
            JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "media_evidence",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("error_code", sa.Text, nullable=True),
        sa.Column(
            "complete",
            sa.Boolean,
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "planned_images",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("fetched_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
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
            "url_fingerprint",
            "inspection_version",
            name="uq_newsletter_link_cache_fingerprint_version",
        ),
        sa.CheckConstraint(
            "content_kind IN ('webpage', 'image', 'video', 'audio', 'document', 'unknown')",
            name="newsletter_link_cache_content_kind_check",
        ),
    )
    op.create_index(
        "ix_newsletter_link_cache_expires_at",
        _TABLE,
        ["expires_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_newsletter_link_cache_expires_at", table_name=_TABLE)
    op.drop_table(_TABLE)
