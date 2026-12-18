"""WAHA chat metadata sync: new command action + sync stamp.

Revision ID: 0084_waha_chat_metadata
Revises: 0083_representative_auxiliary

Group (``@g.us``) and newsletter (``@newsletter``) names are
mutable display metadata resolved through the existing agent command
queue: Echo enqueues ``get_chat_metadata`` for a session, the per-VM
agent fetches ``GET /api/{s}/channels`` + ``GET /api/{s}/groups`` from
its local WAHA and reports the names in the ``command_result`` event.
Names land in the existing ``chats.chat_name`` /
``guard_chat_states.chat_name`` columns (replace-on-differ) — no new
tables, no new workers, the WhatsApp chat ID stays the identity.

``waha_sessions.chat_metadata_synced_at`` records the last successful
complete sync per session (NULL = never); the sweep loop uses it for
the 24 h refresh cadence and to skip disconnected sessions. The
``waha_commands.action`` CHECK constraint gains ``get_chat_metadata``
(additive — the existing four actions stay valid).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0084_waha_chat_metadata"
down_revision = "0083_representative_auxiliary"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(
        "ck_waha_commands_action",
        "waha_commands",
        type_="check",
    )
    op.create_check_constraint(
        "ck_waha_commands_action",
        "waha_commands",
        "action IN ('create_and_start', 'start', 'get_qr', 'get_status',"
        " 'get_chat_metadata')",
    )
    op.add_column(
        "waha_sessions",
        sa.Column(
            "chat_metadata_synced_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("waha_sessions", "chat_metadata_synced_at")
    op.drop_constraint(
        "ck_waha_commands_action",
        "waha_commands",
        type_="check",
    )
    # Commands of the removed action have no meaning on the old code:
    # drop them so the constraint can be restored.
    op.execute("DELETE FROM waha_commands WHERE action = 'get_chat_metadata'")
    op.create_check_constraint(
        "ck_waha_commands_action",
        "waha_commands",
        "action IN ('create_and_start', 'start', 'get_qr', 'get_status')",
    )
