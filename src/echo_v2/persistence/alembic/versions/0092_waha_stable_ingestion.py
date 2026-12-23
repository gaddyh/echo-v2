"""WAHA stable-pseudonymized ingestion — pseudonymization Phase 2C.

Revision ID: 0092_waha_stable_ingestion
Revises: 0091_guard_external_entities

Two additive changes, both inert in legacy operation
(``GUARD_IDENTITY_MODE=legacy`` — nothing writes them):

- ``waha_event_inbox.content_sha256`` (nullable) — the SHA-256 digest of
  the SANITIZED payload string stored in ``data`` by the stable-mode
  ingestion path. It is deliberately distinct from ``sha256`` (the
  agent's transport digest of the ORIGINAL raw envelope, preserved
  verbatim for exact-triple ACK verification and revision detection):
  a content-integrity fingerprint must never be confused with the
  transport digest, and vice versa. NULL on every legacy row.
- ``waha_ingestion_failures`` — the durable, sanitized terminal-failure
  record for stable-mode batches that could not be pseudonymized
  (``review_required`` / ``unresolved`` detector outcomes, invalid
  sender identities). Keyed by the exact transported triple
  ``(session, message_id, sha256)`` so an agent redelivery of the same
  payload is recognized without any model call; carries ONLY sanitized
  failure codes, attempt counters and retry scheduling — never raw
  envelopes, message text, names, JIDs, LIDs or phone numbers. Rows are
  the operator-visible record that messages were held (never silently
  dropped) and the recovery point: deleting a row (or resetting its
  attempts) re-enables delivery attempts for that payload.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0092_waha_stable_ingestion"
down_revision = "0091_guard_external_entities"
branch_labels = None
depends_on = None

_TABLE = "waha_ingestion_failures"


def upgrade() -> None:
    op.add_column(
        "waha_event_inbox",
        sa.Column("content_sha256", sa.Text(), nullable=True),
    )
    op.create_table(
        _TABLE,
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("session", sa.Text(), nullable=False),
        sa.Column("message_id", sa.Text(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("failure_code", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "terminal",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("batch_id", sa.Text(), nullable=False),
        sa.Column(
            "next_retry_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
        ),
        sa.Column(
            "first_failed_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "last_failed_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id", name="waha_ingestion_failures_pkey"),
        sa.UniqueConstraint(
            "session",
            "message_id",
            "sha256",
            name="uq_waha_ingestion_failures_triple",
        ),
        sa.CheckConstraint(
            "attempts >= 1",
            name="ck_waha_ingestion_failures_attempts",
        ),
        sa.CheckConstraint(
            "failure_code <> ''",
            name="ck_waha_ingestion_failures_code",
        ),
    )
    op.create_index(
        "ix_waha_ingestion_failures_retry",
        _TABLE,
        ["terminal", "next_retry_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_waha_ingestion_failures_retry", table_name=_TABLE)
    op.drop_table(_TABLE)
    op.drop_column("waha_event_inbox", "content_sha256")
