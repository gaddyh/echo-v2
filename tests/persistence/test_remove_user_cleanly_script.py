"""Container-backed test for scripts/remove_user_cleanly.py incident removal.

`alerted_incidents.child_user_id` has no FK to users, so the user-delete
cascade leaves incident rows orphaned. The script now removes them
explicitly (same transaction as the user delete) and detaches any
`related_incident_id` links pointing at them first — this test runs the
REAL script (dry-run preview, confirmation prompt, delete transaction and
post-deletion assertions) against a real Postgres.
"""

from __future__ import annotations

import builtins
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import text

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.remove_user_cleanly import main as remove_user_main

pytestmark = pytest.mark.asyncio

PHONE = "+972549999901"
OTHER_PHONE = "+972549999902"


async def _seed(session_factory) -> tuple[str, str]:
    """A user with chained incidents + another user's incident linked to one."""
    user_id = str(uuid.uuid4())
    other_id = str(uuid.uuid4())
    async with session_factory() as conn:
        for uid, phone in [(user_id, PHONE), (other_id, OTHER_PHONE)]:
            await conn.execute(
                text(
                    "INSERT INTO users (id, phone_number, timezone, first_name, "
                    "onboarding_status) VALUES (:id, :phone, 'Asia/Jerusalem', "
                    "'בדיקה', 'active')"
                ),
                {"id": uid, "phone": phone},
            )
        # The user's incidents: two chained via related_incident_id.
        incident_a = str(uuid.uuid4())
        incident_b = str(uuid.uuid4())
        for iid in (incident_a, incident_b):
            await conn.execute(
                text(
                    "INSERT INTO alerted_incidents (id, child_user_id, chat_id, "
                    "alert_type, summary, severity_summary, last_seen_at) "
                    "VALUES (:id, :child, 'chat@c.us', 'security', 'סיכום', "
                    "'חמור', :now)"
                ),
                {"id": iid, "child": user_id, "now": datetime.now(timezone.utc)},
            )
        await conn.execute(
            text(
                "UPDATE alerted_incidents SET related_incident_id = :parent "
                "WHERE id = :child"
            ),
            {"parent": incident_a, "child": incident_b},
        )
        # Another child's incident that REFERENCES one of the user's
        # incidents — it must survive the deletion, detached.
        other_incident = str(uuid.uuid4())
        await conn.execute(
            text(
                "INSERT INTO alerted_incidents (id, child_user_id, chat_id, "
                "alert_type, summary, severity_summary, related_incident_id, "
                "last_seen_at) VALUES (:id, :child, 'chat@c.us', 'security', "
                "'סיכום אחר', 'חמור', :parent, :now)"
            ),
            {
                "id": other_incident,
                "child": other_id,
                "parent": incident_a,
                "now": datetime.now(timezone.utc),
            },
        )
        await conn.commit()
    return user_id, other_id


async def test_remove_user_deletes_incidents_and_detaches_related_links(
    postgres_url, session_factory, clean_db, monkeypatch, capsys
) -> None:
    user_id, other_id = await _seed(session_factory)

    # Drive the REAL script: production env shape, dummy connector creds
    # (the seeded user has no connections, so the connector is never
    # called), and the script's own confirmation prompt.
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    monkeypatch.setenv("BAILEYS_CONNECTOR_TOKEN", "test-token")
    monkeypatch.setattr(
        sys, "argv", ["remove_user_cleanly.py", "--phone", PHONE, "--yes"]
    )
    monkeypatch.setattr(builtins, "input", lambda _prompt: f"DELETE {PHONE}")
    await remove_user_main()

    output = capsys.readouterr().out
    # The preview advertises the explicit incident removal (no FK).
    assert "Explicit deletions (no FK" in output
    assert "alerted_incidents.child_user_id: 2" in output
    assert "Deleted Echo user" in output

    async with session_factory() as conn:
        user = (
            await conn.execute(
                text("SELECT count(*) FROM users WHERE id = :id"), {"id": user_id}
            )
        ).scalar_one()
        incidents = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM alerted_incidents WHERE child_user_id = :id"
                ),
                {"id": user_id},
            )
        ).scalar_one()
        survivors = (
            await conn.execute(
                text(
                    "SELECT related_incident_id FROM alerted_incidents "
                    "WHERE child_user_id = :id"
                ),
                {"id": other_id},
            )
        ).scalar_one()
    assert user == 0
    assert incidents == 0
    # The other child's incident survived, with the link detached.
    assert survivors is None


async def test_remove_user_dry_run_deletes_nothing(
    postgres_url, session_factory, clean_db, monkeypatch, capsys
) -> None:
    user_id, _other_id = await _seed(session_factory)

    monkeypatch.setenv("DATABASE_URL", postgres_url)
    monkeypatch.setattr(sys, "argv", ["remove_user_cleanly.py", "--phone", PHONE])
    await remove_user_main()

    output = capsys.readouterr().out
    assert "Dry run only" in output
    assert "Explicit deletions (no FK" in output
    async with session_factory() as conn:
        user = (
            await conn.execute(
                text("SELECT count(*) FROM users WHERE id = :id"), {"id": user_id}
            )
        ).scalar_one()
        incidents = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM alerted_incidents WHERE child_user_id = :id"
                ),
                {"id": user_id},
            )
        ).scalar_one()
    assert user == 1
    assert incidents == 2
