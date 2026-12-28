"""Preserve GLIDE's returned Bernoulli probabilities without rounding.

Existing five-decimal sampling probabilities retain their numeric values.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0102_glide_probability_precision"
down_revision = "0101_cognitive_review_samples"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "guard_review_samples",
        "inclusion_probability",
        existing_type=sa.Numeric(6, 5),
        type_=sa.Numeric(50, 40),
        existing_nullable=True,
    )


def downgrade() -> None:
    # Never silently rewrite a frozen propensity to fewer decimal places.
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM guard_review_samples
            WHERE inclusion_probability <> round(inclusion_probability, 5)
          ) THEN
            RAISE EXCEPTION 'GLIDE propensities cannot be rounded for downgrade';
          END IF;
        END
        $$;
        """
    )
    op.alter_column(
        "guard_review_samples",
        "inclusion_probability",
        existing_type=sa.Numeric(50, 40),
        type_=sa.Numeric(6, 5),
        existing_nullable=True,
    )
