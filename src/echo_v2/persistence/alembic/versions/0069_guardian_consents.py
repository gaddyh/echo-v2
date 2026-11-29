"""Add guardian_consents — auditable parental consent for Guard enrollment.

Revision ID: 0069_guardian_consents
Revises: 0068_waha_account_identity

Stores one append-only row per accepted parental authorization, specific
to a single guardian-child enrollment: when consent was provided (UTC),
which privacy policy version was accepted (plus its SHA-256, so archived
policy versions can reconstruct the exact document), which authorization
message was presented (version + full snapshot), and which inbound
WhatsApp message (``provider_event_id``) constituted acceptance.

``provider_event_id`` has a partial unique index so provider webhook
redeliveries of the same button click cannot create duplicate records.
Existing enrollments authorized before this table are preserved as-is
(``guardian_child_links.guardian_authorized_at`` remains the gate); no
consent records are fabricated retroactively — re-consent for those
enrollments is handled by a separate migration decision.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0069_guardian_consents"
down_revision = "0068_waha_account_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "guardian_consents",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "guardian_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "child_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("consented_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("privacy_policy_version", sa.Text(), nullable=False),
        sa.Column("privacy_policy_sha256", sa.Text(), nullable=False),
        sa.Column("consent_message_version", sa.Text(), nullable=False),
        sa.Column("consent_message_snapshot", sa.Text(), nullable=False),
        sa.Column("provider_event_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_guardian_consents_pair",
        "guardian_consents",
        ["guardian_user_id", "child_user_id"],
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_guardian_consents_provider_event_id "
        "ON guardian_consents (provider_event_id) "
        "WHERE provider_event_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_guardian_consents_provider_event_id")
    op.drop_index("ix_guardian_consents_pair", table_name="guardian_consents")
    op.drop_table("guardian_consents")
