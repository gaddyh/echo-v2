"""Add guardian_consent_challenges — durable consent presentation binding.

Revision ID: 0070_guardian_consent_challenges
Revises: 0069_guardian_consents

Replaces the process-local challenge map with a durable,
enrollment-specific challenge row created (and persisted) when the
authorization message is presented. The unique ``challenge_token`` travels in the WhatsApp button
callback (``onboarding:authorize:<token>``) so an acceptance click binds
to the exact presentation: guardian, child, enrollment
(``guardian_child_links.id``), and the privacy policy + consent message
versions actually shown — snapshotted before the message is sent.

``authorize_with_consent`` consumes a challenge, inserts the consent
record and authorizes the guardian-child link in a single transaction
(row-locked on the challenge), so acceptance is atomic and a duplicate
provider event is only valid against the same challenge and enrollment.

``guardian_consents.challenge_token`` links each acceptance back to its
presentation (ON DELETE SET NULL keeps the audit record if a challenge row
is ever removed).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0070_guardian_consent_challenges"
down_revision = "0069_guardian_consents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "guardian_consent_challenges",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("challenge_token", sa.Text(), nullable=False, unique=True),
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
        sa.Column(
            "enrollment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("guardian_child_links.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("privacy_policy_version", sa.Text(), nullable=False),
        sa.Column("privacy_policy_sha256", sa.Text(), nullable=False),
        sa.Column("consent_message_version", sa.Text(), nullable=False),
        sa.Column("consent_message_snapshot", sa.Text(), nullable=False),
        sa.Column(
            "status", sa.Text(), nullable=False, server_default=sa.text("'open'")
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("consumed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("consumed_provider_event_id", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "status IN ('open', 'consumed', 'superseded')",
            name="guardian_consent_challenges_status_check",
        ),
    )
    op.create_index(
        "ix_guardian_consent_challenges_enrollment",
        "guardian_consent_challenges",
        ["enrollment_id"],
    )
    op.create_index(
        "ix_guardian_consent_challenges_guardian_status",
        "guardian_consent_challenges",
        ["guardian_user_id", "status"],
    )
    op.add_column(
        "guardian_consents",
        sa.Column("challenge_token", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_guardian_consents_challenge_token",
        "guardian_consents",
        ["challenge_token"],
    )
    op.create_foreign_key(
        "fk_guardian_consents_challenge_token",
        "guardian_consents",
        "guardian_consent_challenges",
        ["challenge_token"],
        ["challenge_token"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_guardian_consents_challenge_token",
        "guardian_consents",
        type_="foreignkey",
    )
    op.drop_index(
        "ix_guardian_consents_challenge_token", table_name="guardian_consents"
    )
    op.drop_column("guardian_consents", "challenge_token")
    op.drop_index(
        "ix_guardian_consent_challenges_guardian_status",
        table_name="guardian_consent_challenges",
    )
    op.drop_index(
        "ix_guardian_consent_challenges_enrollment",
        table_name="guardian_consent_challenges",
    )
    op.drop_table("guardian_consent_challenges")
