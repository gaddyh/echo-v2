"""Sender alias keys — pseudonymization Phase 2C review fixes.

Revision ID: 0094_sender_alias_keys
Revises: 0093_unified_identity_keys

Persist sender-name mappings and support one name associated with
several participants:

- ``key_kind`` gains the ``'alias'`` value: the HMAC of a sender's
  normalized WhatsApp push name, persisted whenever that sender
  receives or reuses a P identifier (an alias of THEIR identity —
  never a plaintext name, never a merge of distinct identities).
- The ``(scope_hash, participant_hash)`` UNIQUE constraint is replaced
  by two partial unique indexes: sender keys stay one-per-scope
  (``WHERE key_kind = 'sender'``), while name/alias keys may map the
  SAME name hash to SEVERAL labels (``(scope_hash, participant_hash,
  participant_label) WHERE key_kind IN ('name', 'alias')``) — two
  participants sharing a name never overwrite each other's
  association; a mention of the shared name becomes an explicit
  alternative-identity token (``P1/P3``), never a merge and never a
  new identity for the ambiguity.

Additive and backward-compatible: every existing row is a sender key;
legacy operation never writes these columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0094_sender_alias_keys"
down_revision = "0093_unified_identity_keys"
branch_labels = None
depends_on = None

_TABLE = "guard_participant_identities"


def upgrade() -> None:
    op.drop_constraint(
        "guard_participant_identities_key_kind_check",
        _TABLE,
        type_="check",
    )
    op.create_check_constraint(
        "guard_participant_identities_key_kind_check",
        _TABLE,
        "key_kind IN ('sender', 'name', 'alias')",
    )
    op.drop_constraint(
        "guard_participant_identities_scope_participant_key",
        _TABLE,
        type_="unique",
    )
    op.create_index(
        "uq_guard_participant_identities_sender_key",
        _TABLE,
        ["scope_hash", "participant_hash"],
        unique=True,
        postgresql_where=sa.text("key_kind = 'sender'"),
    )
    op.create_index(
        "uq_guard_participant_identities_name_key",
        _TABLE,
        ["scope_hash", "participant_hash", "participant_label"],
        unique=True,
        postgresql_where=sa.text("key_kind IN ('name', 'alias')"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_guard_participant_identities_name_key",
        table_name=_TABLE,
    )
    op.drop_index(
        "uq_guard_participant_identities_sender_key",
        table_name=_TABLE,
    )
    # One name-key row per (scope, hash): keep the smallest label so the
    # original unique constraint can be restored.
    op.execute(
        "DELETE FROM guard_participant_identities a"
        " USING guard_participant_identities b"
        " WHERE a.key_kind IN ('name', 'alias')"
        " AND b.key_kind IN ('name', 'alias')"
        " AND a.scope_hash = b.scope_hash"
        " AND a.participant_hash = b.participant_hash"
        " AND a.ctid > b.ctid"
    )
    op.execute(
        "DELETE FROM guard_participant_identities a"
        " WHERE a.key_kind IN ('name', 'alias')"
        " AND EXISTS ("
        "   SELECT 1 FROM guard_participant_identities b"
        "    WHERE b.key_kind IN ('name', 'alias')"
        "      AND b.scope_hash = a.scope_hash"
        "      AND b.participant_hash = a.participant_hash"
        "      AND b.participant_label < a.participant_label)"
    )
    op.create_unique_constraint(
        "guard_participant_identities_scope_participant_key",
        _TABLE,
        ["scope_hash", "participant_hash"],
    )
    op.drop_constraint(
        "guard_participant_identities_key_kind_check",
        _TABLE,
        type_="check",
    )
    op.create_check_constraint(
        "guard_participant_identities_key_kind_check",
        _TABLE,
        "key_kind IN ('sender', 'name')",
    )
