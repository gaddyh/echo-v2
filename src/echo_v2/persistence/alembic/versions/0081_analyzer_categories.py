"""Add supplementary harm-category columns to Security/Newsletter and incidents.

Revision ID: 0081_analyzer_categories
Revises: 0080_guard_newsletter

Adds a nullable ``category`` column to ``guard_simple_assessments``,
``guard_newsletter_assessments`` and ``alerted_incidents`` (exposure
precedent: ``guard_exposure_assessments.category``). The category is
supplementary telemetry for the primary harm type of a positive
assessment — it never participates in incident matching, deduplication
or notification decisions. Every change is additive and nullable:
historical rows stay valid and unclassified (NULL), nothing is
backfilled, and the running pre-migration app version remains fully
compatible. The ``alerted_incidents`` column carries the category of the
assessment that created the incident (any of the three analyzers), so
future incident-level aggregation and drill-down by analyzer
(``alert_type``), category and time period read directly from these
columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0081_analyzer_categories"
down_revision = "0080_guard_newsletter"
branch_labels = None
depends_on = None

_SECURITY_CATEGORIES = (
    "'bullying', 'violence', 'coercion', 'sexual_harm', 'unsafe_contact', "
    "'emotional_distress', 'boundary_violation', 'other'"
)
_NEWSLETTER_CATEGORIES = (
    "'sexual_content', 'self_harm', 'dangerous_challenge', 'extreme_violence', "
    "'drug_solicitation', 'gambling', 'scam', 'other'"
)
# Union of the three analyzers' category values (exposure shares
# bullying/violence/sexual_harm/coercion with Security).
_INCIDENT_CATEGORIES = (
    "'bullying', 'violence', 'coercion', 'sexual_harm', 'unsafe_contact', "
    "'emotional_distress', 'boundary_violation', 'sexual_content', 'self_harm', "
    "'dangerous_challenge', 'extreme_violence', 'drug_solicitation', 'gambling', "
    "'scam', 'other'"
)


def upgrade() -> None:
    op.add_column(
        "guard_simple_assessments",
        sa.Column("category", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "guard_simple_assessments_category_check",
        "guard_simple_assessments",
        f"category IS NULL OR category IN ({_SECURITY_CATEGORIES})",
    )
    op.add_column(
        "guard_newsletter_assessments",
        sa.Column("category", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "guard_newsletter_assessments_category_check",
        "guard_newsletter_assessments",
        f"category IS NULL OR category IN ({_NEWSLETTER_CATEGORIES})",
    )
    op.add_column("alerted_incidents", sa.Column("category", sa.Text(), nullable=True))
    op.create_check_constraint(
        "alerted_incidents_category_check",
        "alerted_incidents",
        f"category IS NULL OR category IN ({_INCIDENT_CATEGORIES})",
    )


def downgrade() -> None:
    op.drop_constraint(
        "alerted_incidents_category_check", "alerted_incidents", type_="check"
    )
    op.drop_column("alerted_incidents", "category")
    op.drop_constraint(
        "guard_newsletter_assessments_category_check",
        "guard_newsletter_assessments",
        type_="check",
    )
    op.drop_column("guard_newsletter_assessments", "category")
    op.drop_constraint(
        "guard_simple_assessments_category_check",
        "guard_simple_assessments",
        type_="check",
    )
    op.drop_column("guard_simple_assessments", "category")
