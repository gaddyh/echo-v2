"""Immutable GLIDE evaluation cohorts and completed estimates."""

from __future__ import annotations

from alembic import op

revision = "0103_glide_studies"
down_revision = "0102_glide_probability_precision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE guard_glide_studies (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            guard_type text NOT NULL CHECK (guard_type IN ('cognitive', 'newsletter')),
            window_start timestamptz NOT NULL,
            window_end timestamptz NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            completed_at timestamptz,
            method text NOT NULL CHECK (method IN ('uniform_pilot', 'active')),
            version_key jsonb NOT NULL,
            excluded_versions integer NOT NULL DEFAULT 0,
            seed text,
            members jsonb NOT NULL,
            result jsonb,
            observations jsonb,
            baseline jsonb,
            monitor jsonb,
            CHECK (window_end > window_start),
            UNIQUE (guard_type, window_start, window_end)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX guard_glide_one_open_study
        ON guard_glide_studies (guard_type) WHERE completed_at IS NULL
    """)


def downgrade() -> None:
    op.execute("DROP TABLE guard_glide_studies")
