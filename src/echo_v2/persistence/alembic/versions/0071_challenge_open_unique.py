"""Enforce at most one OPEN consent challenge per enrollment.

Revision ID: 0071_challenge_open_unique
Revises: 0070_guardian_consent_challenges

A concurrent supersede-then-insert race in ``create_challenge`` could
leave two OPEN challenges for the same enrollment (two transactions each
see no other open row before inserting). This partial unique index makes
the invariant a database constraint: at most one row per ``enrollment_id``
with ``status = 'open'``. The repository serializes on the index (a
losing insert blocks until the winner commits, then retries once and
supersedes it), so concurrent presentations converge on a single open
challenge per enrollment.

Rollback note: downgrading drops this index only. Do NOT downgrade the
consent audit tables (0070/0069) in production without legal review —
they are consent records; export them first.
"""

from __future__ import annotations

from alembic import op

revision = "0071_challenge_open_unique"
down_revision = "0070_guardian_consent_challenges"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE UNIQUE INDEX uq_guardian_consent_challenges_open_enrollment "
        "ON guardian_consent_challenges (enrollment_id) "
        "WHERE status = 'open'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_guardian_consent_challenges_open_enrollment")
