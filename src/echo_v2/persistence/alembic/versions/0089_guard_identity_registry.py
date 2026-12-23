"""Participant identity registry — pseudonymization Phase 2A.

Revision ID: 0089_guard_identity_registry
Revises: 0088_cognitive_candidates

One row per allocated participant label in one (monitored child,
chat) registry scope. The table stores ONLY privacy-preserving
fingerprints: the scope and participant identities are
domain-separated HMAC-SHA256 digests (never original phone numbers,
JIDs, LIDs, names or any reversible mapping), and the label obeys the
P identifier contract (``P[1-9][0-9]{0,3}``, the Cognitive Analyzer
participant-identifier shape). Two unique constraints make the
allocation invariants database-enforced: one fingerprint maps to
exactly one label per scope, and one label is used by exactly one
fingerprint per scope.

The registry is additive and standalone — nothing in the running
application reads or writes it until Phase 2C wires it into ingestion
(``GUARD_IDENTITY_MODE=legacy`` remains the default). Rows cascade
with the monitored child's account deletion, matching the messages
lifecycle. Labels are never rotated and never recycled; a downgrade
drops the registry (labels are re-derivable only by replaying the
same allocations, which is why downgrades are a destructive,
deliberate operation).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0089_guard_identity_registry"
down_revision = "0088_cognitive_candidates"
branch_labels = None
depends_on = None

_TABLE = "guard_participant_identities"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "monitored_child_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("scope_hash", sa.Text(), nullable=False),
        sa.Column("participant_hash", sa.Text(), nullable=False),
        sa.Column("participant_label", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="guard_participant_identities_pkey"),
        sa.UniqueConstraint(
            "scope_hash",
            "participant_hash",
            name="guard_participant_identities_scope_participant_key",
        ),
        sa.UniqueConstraint(
            "scope_hash",
            "participant_label",
            name="guard_participant_identities_scope_label_key",
        ),
        sa.CheckConstraint(
            "participant_label ~ '^P[1-9][0-9]{0,3}$'",
            name="guard_participant_identities_label_check",
        ),
        sa.CheckConstraint(
            "scope_hash ~ '^[0-9a-f]{64}$' AND participant_hash ~ '^[0-9a-f]{64}$'",
            name="guard_participant_identities_fingerprint_check",
        ),
    )
    op.create_index(
        "ix_guard_participant_identities_child",
        _TABLE,
        ["monitored_child_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_guard_participant_identities_child",
        table_name=_TABLE,
    )
    op.drop_table(_TABLE)
