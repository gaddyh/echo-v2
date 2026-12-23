"""Participant identity registry — HMAC key verification.

Revision ID: 0090_guard_identity_key_checks
Revises: 0089_guard_identity_registry

A single-row table pinning the domain-separated verification
fingerprint of ``GUARD_IDENTITY_HMAC_SECRET`` (an HMAC over a fixed
domain tag — never the secret, never reversible to it). The registry's
first-ever allocation establishes the row; every later allocation —
from any process, worker or restarted instance — verifies against it
and refuses when the secret changed, so an accidental
``GUARD_IDENTITY_HMAC_SECRET`` change can never silently fork the
identity namespace (a different secret computes different
scope/participant fingerprints, so every label would start over).

Additive and standalone like the registry itself: nothing reads or
writes the table until Phase 2C wires ingestion. A deliberate secret
rotation is an operator procedure that includes updating this row —
never automatic.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0090_guard_identity_key_checks"
down_revision = "0089_guard_identity_registry"
branch_labels = None
depends_on = None

_TABLE = "guard_identity_key_checks"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("key_fingerprint", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="guard_identity_key_checks_pkey"),
        sa.CheckConstraint(
            "id = 1",
            name="guard_identity_key_checks_singleton_check",
        ),
        sa.CheckConstraint(
            "key_fingerprint ~ '^[0-9a-f]{64}$'",
            name="guard_identity_key_checks_fingerprint_check",
        ),
    )


def downgrade() -> None:
    # Dropping the verification row re-arms first-allocation
    # initialization; no participant mapping exists in this table.
    op.drop_table(_TABLE)
