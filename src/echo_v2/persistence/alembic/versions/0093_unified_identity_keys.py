"""Unified identity keys — pseudonymization Phase 2C revision.

Revision ID: 0093_unified_identity_keys
Revises: 0092_waha_stable_ingestion

The participant identity registry becomes the ONE persistent identity
namespace per (monitored child, chat) scope: a row's key is either a
``sender`` key (the HMAC of a canonical WhatsApp sender identifier —
the Phase 2A contract, unchanged) or a ``name`` key (the pinned
runtime's entity-alias hash of a normalized name). Both kinds allocate
from the single existing advisory-locked ``P1..P9999`` sequence — there
are no independent counters, and the same P label legitimately belongs
to multiple keys of one person (a sender key linked to a person already
known by name, and the name keys of that person).

Schema changes (additive, backward-compatible):

- ``key_kind`` (``'sender'`` | ``'name'``, default ``'sender'`` — every
  pre-existing row is a sender key).
- The ``(scope_hash, participant_label)`` UNIQUE constraint is dropped
  (a label may now carry several keys); a plain index replaces it for
  label lookups. The ``(scope_hash, participant_hash)`` unique key
  remains the identity of a row, and label uniqueness within a kind is
  guaranteed by the advisory-locked allocation sequence, not by the
  constraint.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0093_unified_identity_keys"
down_revision = "0092_waha_stable_ingestion"
branch_labels = None
depends_on = None

_TABLE = "guard_participant_identities"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(
            "key_kind",
            sa.Text(),
            nullable=False,
            server_default="sender",
        ),
    )
    op.create_check_constraint(
        "guard_participant_identities_key_kind_check",
        _TABLE,
        "key_kind IN ('sender', 'name')",
    )
    op.drop_constraint(
        "guard_participant_identities_scope_label_key",
        _TABLE,
        type_="unique",
    )
    op.create_index(
        "ix_guard_participant_identities_scope_label",
        _TABLE,
        ["scope_hash", "participant_label"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_guard_participant_identities_scope_label",
        table_name=_TABLE,
    )
    # Name keys are removed before restoring one-row-per-label.
    op.execute("DELETE FROM guard_participant_identities WHERE key_kind = 'name'")
    op.create_unique_constraint(
        "guard_participant_identities_scope_label_key",
        _TABLE,
        ["scope_hash", "participant_label"],
    )
    op.drop_constraint(
        "guard_participant_identities_key_kind_check",
        _TABLE,
        type_="check",
    )
    op.drop_column(_TABLE, "key_kind")
