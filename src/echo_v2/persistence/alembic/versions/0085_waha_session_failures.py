"""WAHA session failure classification: failure record table + history.

Revision ID: 0085_waha_session_failures
Revises: 0084_waha_chat_metadata

One row per observed WhatsApp session failure with the original
diagnostic information the worker agent preserved from the WAHA
``session.status`` webhook (whatsmeow event name, reason code, ban
expiry, server message) plus the canonical failure category Echo
classified it into (SELF_RECOVERABLE / UPGRADE_REQUIRED /
REPAIR_REQUIRED / OTHER_FAILURE). ``recovered_at`` is NULL while the
failure is active and is stamped when WORKING is observed — successful
pairing is what clears the active failure. ``resolution`` distinguishes
actual recoveries (``recovered`` — a WORKING was observed) from
superseded records (``superseded`` — a newer failure replaced an open
one); only WORKING establishes recovery. ``notify_disconnected`` freezes
the parent-notification policy decided when the event was classified, so
later reconciliations without diagnostics can never override it.

``waha_sessions.last_working_at`` is durable connection history: the
timestamp of the last applied WORKING transition, never cleared by later
non-WORKING states. It replaces any "current status == connected" test
for whether a session has ever connected — an established session going
WORKING → STARTING → FAILED is still established. Backfilled for every
session with durable evidence of having been live: currently-connected
rows, plus any session with ``waha_event_inbox`` rows (the inbox is the
durable per-session delivery record — messages only flow while a
session is connected, so its presence proves a past WORKING even for
sessions that happen to be FAILED/STOPPED/connecting at deployment
time). Onboarding sessions without inbox rows stay NULL (never
connected) — the correct policy for them.

SELF_RECOVERABLE interruptions (EOF, connection reset, stream 503,
keepalive timeouts) never produce a FAILED status — whatsmeow
auto-reconnects through them — so they never appear here; they surface
as ``waha_sessions`` connecting-state downtime in the Operations
Center instead.

``event_type`` uses ``''`` (not NULL) for unknown causes so the
composite primary key stays idempotent under agent event redelivery
(FAILED without a reason — QR timeout, start errors, pre-0.7 agents).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0085_waha_session_failures"
down_revision = "0084_waha_chat_metadata"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "waha_session_failures",
        sa.Column("session_name", sa.Text(), primary_key=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column(
            "event_type",
            sa.Text(),
            primary_key=True,
            server_default="",
        ),
        sa.Column("worker_id", sa.Text(), nullable=False),
        sa.Column("error_code", sa.Integer(), nullable=True),
        sa.Column("expire_seconds", sa.BigInteger(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column(
            "notify_disconnected",
            sa.Boolean(),
            nullable=False,
        ),
        sa.Column(
            "recovered_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column("resolution", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["session_name"],
            ["waha_sessions.session_name"],
            name="fk_waha_session_failures_session",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "category IN ("
            "'self_recoverable','upgrade_required','repair_required',"
            "'other_failure'"
            ")",
            name="ck_waha_session_failures_category",
        ),
        sa.CheckConstraint(
            "resolution IN ('recovered', 'superseded')",
            name="ck_waha_session_failures_resolution",
        ),
    )
    op.create_index(
        "ix_waha_session_failures_category",
        "waha_session_failures",
        ["category", "recovered_at"],
    )
    op.create_index(
        "ix_waha_session_failures_worker",
        "waha_session_failures",
        ["worker_id"],
    )
    op.add_column(
        "waha_sessions",
        sa.Column(
            "last_working_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    # Durable connection history: currently-connected sessions, plus any
    # session with inbox rows (messages only flow while connected — the
    # inbox proves a past WORKING even for sessions that are FAILED /
    # STOPPED / connecting at deployment time). Onboarding sessions
    # without inbox rows stay NULL (never connected).
    op.execute(
        "UPDATE waha_sessions s SET last_working_at = s.last_status_at"
        " WHERE s.last_status_at IS NOT NULL"
        " AND (s.status = 'connected'"
        "      OR EXISTS (SELECT 1 FROM waha_event_inbox i"
        "                 WHERE i.session = s.session_name))"
    )


def downgrade() -> None:
    op.drop_column("waha_sessions", "last_working_at")
    op.drop_index("ix_waha_session_failures_worker", table_name="waha_session_failures")
    op.drop_index(
        "ix_waha_session_failures_category", table_name="waha_session_failures"
    )
    op.drop_table("waha_session_failures")
