"""External-entity registry — pseudonymization Phase 2B.

Revision ID: 0091_guard_external_entities
Revises: 0090_guard_identity_key_checks

Durable E-identifier state per (monitored child, chat) scope for the
standalone pseudonymization service. Two tables:

- ``guard_external_entity_states`` — one row per scope: the monotonic
  version (compare-and-swap token for staged commits), the next-entity
  counter and the identity-pseudonymization runtime version the alias
  fingerprints were computed under (a changed runtime refuses loudly
  instead of silently forking the entity namespace). The scope is
  keyed ONLY by its domain-separated HMAC fingerprint — the raw chat
  identifier never reaches storage.
- ``guard_external_entities`` — one row per allocated entity alias
  mapping: the alias fingerprint (an HMAC of a normalized name, bound
  to the scope — computed by the pinned identity-pseudonymization
  runtime; never the original name, never reversible) mapped to its
  permanent E label. One alias fingerprint maps to exactly one label
  per scope (unique constraint); several alias fingerprints of ONE
  person legitimately share a label (the runtime groups one local
  entity's names), so the label column is NOT unique — two people
  never share a label by construction instead: new labels come from
  the persisted counter under the scope lock, the version
  compare-and-swap refuses stale stagings, and conflicting alias
  re-assignments are refused before any write.

Labels are never rotated and never recycled (no daily/weekly
rotation); rows cascade with the monitored child's account deletion,
matching the messages lifecycle. Additive and standalone like Phase
2A: nothing in the running application reads or writes these tables
until Phase 2C wires ingestion.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0091_guard_external_entities"
down_revision = "0090_guard_identity_key_checks"
branch_labels = None
depends_on = None

_STATE_TABLE = "guard_external_entity_states"
_MAPPING_TABLE = "guard_external_entities"


def upgrade() -> None:
    op.create_table(
        _STATE_TABLE,
        sa.Column("scope_hash", sa.Text(), nullable=False),
        sa.Column(
            "monitored_child_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("next_entity_number", sa.Integer(), nullable=False),
        sa.Column("runtime_version", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("scope_hash", name="guard_external_entity_states_pkey"),
        sa.CheckConstraint(
            "scope_hash ~ '^[0-9a-f]{64}$'",
            name="guard_external_entity_states_scope_check",
        ),
        sa.CheckConstraint(
            "version >= 0",
            name="guard_external_entity_states_version_check",
        ),
        sa.CheckConstraint(
            "next_entity_number >= 1",
            name="guard_external_entity_states_counter_check",
        ),
    )
    op.create_index(
        "ix_guard_external_entity_states_child",
        _STATE_TABLE,
        ["monitored_child_id"],
    )
    op.create_table(
        _MAPPING_TABLE,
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
        sa.Column("alias_hash", sa.Text(), nullable=False),
        sa.Column("entity_label", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="guard_external_entities_pkey"),
        sa.UniqueConstraint(
            "scope_hash",
            "alias_hash",
            name="guard_external_entities_scope_alias_key",
        ),
        sa.CheckConstraint(
            "entity_label ~ '^E[1-9][0-9]*$'",
            name="guard_external_entities_label_check",
        ),
        sa.CheckConstraint(
            "scope_hash ~ '^[0-9a-f]{64}$' AND alias_hash ~ '^[0-9a-f]{64}$'",
            name="guard_external_entities_fingerprint_check",
        ),
    )
    op.create_index(
        "ix_guard_external_entities_child",
        _MAPPING_TABLE,
        ["monitored_child_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_guard_external_entities_child",
        table_name=_MAPPING_TABLE,
    )
    op.drop_table(_MAPPING_TABLE)
    op.drop_index(
        "ix_guard_external_entity_states_child",
        table_name=_STATE_TABLE,
    )
    op.drop_table(_STATE_TABLE)
