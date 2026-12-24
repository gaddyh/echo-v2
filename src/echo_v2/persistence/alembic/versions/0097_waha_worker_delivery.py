"""WAHA worker delivery telemetry: agent 1.1 heartbeat health dimensions.

Revision ID: 0097_waha_worker_delivery
Revises: 0096_newsletter_v2_posts

Agent 1.1 splits the heartbeat into three INDEPENDENT health dimensions
(contract: upcloud-waha-lab ``exp/ECHO_API.md``): the worker dimension
keeps the legacy ``health`` field (process + local WAHA API + session
storage — never Echo batch POST outcomes), and the new ``delivery``
object carries fleet + per-session message-delivery metrics (pending,
parked, oldest pending age, last successful delivery, consecutive
failed cycles, failure classes, per-session records).

This migration adds the backward-compatible ``delivery`` JSONB snapshot
and ``delivery_observed_at`` to ``waha_workers`` — mirroring the
``resources`` pattern (migration 0067). Old agents (pre-1.1) never send
the object: the columns stay NULL and every delivery metric renders as
explicitly unknown, never healthy and never zero. The upsert clears the
columns when a heartbeat stops carrying the object, so a downgraded
agent can never leave stale delivery data behind.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0097_waha_worker_delivery"
down_revision = "0096_newsletter_v2_posts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "waha_workers",
        sa.Column(
            "delivery",
            sa.dialects.postgresql.JSONB(),
            nullable=True,
        ),
    )
    op.add_column(
        "waha_workers",
        sa.Column("delivery_observed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("waha_workers", "delivery_observed_at")
    op.drop_column("waha_workers", "delivery")
