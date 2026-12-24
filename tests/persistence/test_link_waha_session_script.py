"""Container-backed test for scripts/link_waha_session.py.

Drives the REAL script against a Postgres testcontainer: the manual
link must maintain the SAME assignment invariants as normal
provisioning (one ``waha_sessions`` row per user, the session pinned to
one registered worker, an assignment never existing without an
executable ``create_and_start`` command — enqueued in the same
transaction), be idempotent (no duplicate sessions, no re-pairing, no
duplicate commands), and refuse conflicting assignments rather than
overwriting them.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.link_waha_session import main as link_main

pytestmark = pytest.mark.asyncio

PHONE = "+972549999931"
OTHER_PHONE = "+972549999932"
WORKER = "waha-01-8e3dfc4bab32"


async def _seed(session_factory) -> tuple[str, str]:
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
        await conn.execute(
            text(
                "INSERT INTO waha_workers (worker_id, region, endpoint,"
                " max_sessions, active_sessions, agent_version, health,"
                " reported_heartbeat, pending, management_protocol)"
                " VALUES (:wid, 'uk-lon1', 'http://127.0.0.1:3000', 4, 0,"
                " '1.1', 'ok', now(), 0, 1)"
            ),
            {"wid": WORKER},
        )
        await conn.commit()
    return user_id, other_id


async def _run_script(monkeypatch, *args: str) -> None:
    monkeypatch.setattr(
        sys, "argv", ["link_waha_session.py", "--session", "gaddy-test", *args]
    )
    await link_main()


async def _count(session_factory, sql: str, **params) -> int:
    async with session_factory() as conn:
        return (await conn.execute(text(sql), params)).scalar_one()


async def test_link_creates_assignment_and_command(
    postgres_url, session_factory, clean_db, monkeypatch, capsys
) -> None:
    user_id, _other_id = await _seed(session_factory)
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    await _run_script(monkeypatch, "--user-phone", PHONE, "--worker", WORKER)

    output = capsys.readouterr().out
    assert "recorded WAHA assignment 'gaddy-test'" in output
    assert "create_and_start command enqueued" in output
    assert (
        await _count(
            session_factory,
            "SELECT count(*) FROM waha_sessions WHERE user_id = :u",
            u=user_id,
        )
        == 1
    )
    assert (
        await _count(
            session_factory,
            "SELECT count(*) FROM waha_sessions"
            " WHERE session_name = 'gaddy-test' AND worker_id = :w"
            " AND status = 'connected'",
            w=WORKER,
        )
        == 1
    )
    # The allocation invariant: assignment + executable command, one
    # transaction — the agent's idempotent create reuses the existing
    # session (no re-pairing).
    assert (
        await _count(
            session_factory,
            "SELECT count(*) FROM waha_commands WHERE session_name ="
            " 'gaddy-test' AND worker_id = :w AND action = 'create_and_start'"
            " AND status = 'pending'",
            w=WORKER,
        )
        == 1
    )
    assert (
        await _count(
            session_factory,
            "SELECT count(*) FROM whatsapp_connections"
            " WHERE provider = 'waha' AND provider_connection_id = 'gaddy-test'",
        )
        == 1
    )


async def test_link_is_idempotent_no_duplicates(
    postgres_url, session_factory, clean_db, monkeypatch, capsys
) -> None:
    user_id, _other_id = await _seed(session_factory)
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    await _run_script(monkeypatch, "--user-phone", PHONE, "--worker", WORKER)
    # Second run without --worker: the existing assignment is reused
    # untouched; no duplicate session, command or connection rows.
    await _run_script(monkeypatch, "--user-phone", PHONE)
    output = capsys.readouterr().out
    assert "assignment already recorded" in output

    assert (
        await _count(
            session_factory,
            "SELECT count(*) FROM waha_sessions WHERE user_id = :u",
            u=user_id,
        )
        == 1
    )
    assert (
        await _count(
            session_factory,
            "SELECT count(*) FROM waha_commands"
            " WHERE session_name = 'gaddy-test'"
            " AND action = 'create_and_start'"
            " AND status IN ('pending', 'claimed')",
        )
        == 1
    )
    assert (
        await _count(
            session_factory,
            "SELECT count(*) FROM whatsapp_connections"
            " WHERE provider = 'waha' AND provider_connection_id = 'gaddy-test'",
        )
        == 1
    )


async def test_link_refuses_conflicting_assignments(
    postgres_url, session_factory, clean_db, monkeypatch, capsys
) -> None:
    _user_id, other_id = await _seed(session_factory)
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    await _run_script(monkeypatch, "--user-phone", OTHER_PHONE, "--worker", WORKER)

    # The session is now assigned to the other user: a second user must
    # be refused, not silently re-assigned.
    with pytest.raises(SystemExit) as excinfo:
        await _run_script(monkeypatch, "--user-phone", PHONE, "--worker", WORKER)
    assert "already assigned to another user" in str(excinfo.value)
    capsys.readouterr()
    assert (
        await _count(
            session_factory,
            "SELECT count(*) FROM waha_sessions WHERE session_name = 'gaddy-test'",
        )
        == 1
    )
    assert (
        await _count(
            session_factory,
            "SELECT count(*) FROM whatsapp_connections WHERE user_id = :u",
            u=other_id,
        )
        == 1
    )


async def test_link_requires_registered_worker(
    postgres_url, session_factory, clean_db, monkeypatch, capsys
) -> None:
    await _seed(session_factory)
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    # New assignment without --worker: refused.
    with pytest.raises(SystemExit) as excinfo:
        await _run_script(monkeypatch, "--user-phone", PHONE)
    assert "--worker is required" in str(excinfo.value)
    # --worker pointing at an unregistered worker: refused.
    with pytest.raises(SystemExit) as excinfo:
        await _run_script(
            monkeypatch, "--user-phone", PHONE, "--worker", "waha-99-unknown"
        )
    assert "not registered" in str(excinfo.value)
    capsys.readouterr()
    assert await _count(session_factory, "SELECT count(*) FROM waha_sessions") == 0
    assert await _count(session_factory, "SELECT count(*) FROM waha_commands") == 0
