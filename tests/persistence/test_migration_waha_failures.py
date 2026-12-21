"""Rollout-safety test: populated revision-0084 database → head.

Simulates the production upgrade path for the WAHA session failure
classification (migration 0085): a realistic pre-existing dataset must
survive unchanged, the new failure table must arrive empty, and the
``waha_sessions.last_working_at`` backfill must mark exactly the
sessions with durable evidence of having been live — including
established sessions that happen to be FAILED / STOPPED / connecting at
deployment time (proved by ``waha_event_inbox`` rows, which only exist
once a session is connected and receiving). Onboarding sessions without
inbox rows stay NULL (never connected). Runs against a scratch database
inside the test Postgres server so the shared testcontainer schema is
untouched.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.asyncio

REV_0084 = "0084_waha_chat_metadata"
NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)


def _alembic_config(sync_db_url: str):
    from pathlib import Path

    from alembic.config import Config

    ini = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "echo_v2"
        / "persistence"
        / "alembic"
        / "alembic.ini"
    )
    cfg = Config(str(ini))
    cfg.set_main_option("sqlalchemy.url", sync_db_url)
    return cfg


def _upgrade(sync_db_url: str, revision: str) -> None:
    from alembic import command

    saved_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = ""
    try:
        command.upgrade(_alembic_config(sync_db_url), revision)
    finally:
        if saved_url is not None:
            os.environ["DATABASE_URL"] = saved_url
        else:
            os.environ.pop("DATABASE_URL", None)


async def _insert_session(
    conn, name: str, user_id: str, status: str, raw: str, minutes_ago: float
) -> None:
    conn.execute(
        text(
            "INSERT INTO waha_sessions (session_name, user_id, worker_id,"
            " status, raw_status, last_status_at, event_seq, created_at)"
            " VALUES (:n, :u, 'worker-1', :s, :r, :at, 2, :at - interval '2 hours')"
        ),
        {
            "n": name,
            "u": user_id,
            "s": status,
            "r": raw,
            "at": NOW - timedelta(minutes=minutes_ago),
        },
    )


async def test_populated_0084_upgrades_with_correct_last_working_backfill(
    postgres_url,
) -> None:
    """REGRESSION (rollout): the last_working_at backfill distinguishes
    established sessions (connected now, or disconnected with inbox
    evidence) from onboarding sessions — the durable-history signal the
    notification policy depends on."""

    scratch = f"echo_migration_{uuid.uuid4().hex[:12]}"
    server_url = postgres_url.rsplit("/", 1)[0] + "/test"

    admin = create_engine(server_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
            conn.exec_driver_sql(f'CREATE DATABASE "{scratch}"')
    finally:
        admin.dispose()

    scratch_async_url = postgres_url.rsplit("/", 1)[0] + "/" + scratch
    from echo_v2.persistence.db import _sync_url

    sync_url = _sync_url(scratch_async_url)

    try:
        _upgrade(sync_url, REV_0084)

        seed = create_engine(sync_url)
        users = {
            role: str(uuid.uuid4())
            for role in (
                "connected",
                "failed_established",
                "stopped_established",
                "connecting_established",
                "onboarding_qr",
                "provisioning",
            )
        }
        try:
            with seed.begin() as conn:
                for role, uid in users.items():
                    conn.execute(
                        text(
                            "INSERT INTO users (id, phone_number, timezone,"
                            " onboarding_status) VALUES (:id, :phone,"
                            " 'Asia/Jerusalem', 'active')"
                        ),
                        {"id": uid, "phone": f"+9725400000{list(users).index(role)}"},
                    )
                await _insert_session(
                    conn,
                    "echo-connected",
                    users["connected"],
                    "connected",
                    "WORKING",
                    5,
                )
                await _insert_session(
                    conn,
                    "echo-failed-est",
                    users["failed_established"],
                    "pairing_required",
                    "FAILED",
                    30,
                )
                await _insert_session(
                    conn,
                    "echo-stopped-est",
                    users["stopped_established"],
                    "pairing_required",
                    "STOPPED",
                    60,
                )
                await _insert_session(
                    conn,
                    "echo-connecting-est",
                    users["connecting_established"],
                    "connecting",
                    "STARTING",
                    2,
                )
                await _insert_session(
                    conn,
                    "echo-onboarding",
                    users["onboarding_qr"],
                    "pairing_required",
                    "SCAN_QR_CODE",
                    1,
                )
                await _insert_session(
                    conn,
                    "echo-provisioning",
                    users["provisioning"],
                    "provisioning",
                    None,
                    1,
                )
                # inbox rows: only the established (was-live) sessions
                for name in (
                    "echo-failed-est",
                    "echo-stopped-est",
                    "echo-connecting-est",
                ):
                    conn.execute(
                        text(
                            "INSERT INTO waha_event_inbox (session,"
                            " message_id, chat_jid, whatsapp_timestamp,"
                            " from_me, is_real, data, sha256, seq,"
                            " agent_first_seen_at, first_received_at,"
                            " last_updated_at, status, revision, batch_id)"
                            " VALUES (:s, :m, '972500000009@c.us', :at, 0,"
                            " 1, '{}', 'x', 1, :at, :at, :at, 'processed',"
                            " 1, 'b')"
                        ),
                        {
                            "s": name,
                            "m": f"{name}-msg1",
                            "at": NOW - timedelta(hours=3),
                        },
                    )
        finally:
            seed.dispose()

        _upgrade(sync_url, "head")

        check = create_engine(sync_url)
        try:
            with check.connect() as conn:
                rows = {
                    r.session_name: r.last_working_at
                    for r in conn.execute(
                        text("SELECT session_name, last_working_at FROM waha_sessions")
                    )
                }
                failures = conn.execute(
                    text("SELECT count(*) FROM waha_session_failures")
                ).scalar()
        finally:
            check.dispose()

        # established sessions — connected now or disconnected at
        # deployment time with inbox evidence — are backfilled
        assert rows["echo-connected"] == NOW - timedelta(minutes=5)
        assert rows["echo-failed-est"] == NOW - timedelta(minutes=30)
        assert rows["echo-stopped-est"] == NOW - timedelta(minutes=60)
        assert rows["echo-connecting-est"] == NOW - timedelta(minutes=2)
        # onboarding (QR shown, never connected, no inbox rows) and fresh
        # provisioning rows stay NULL — the never-connected policy
        assert rows["echo-onboarding"] is None
        assert rows["echo-provisioning"] is None
        # the failure table arrives empty (no fabricated records)
        assert failures == 0
    finally:
        admin = create_engine(server_url, isolation_level="AUTOCOMMIT")
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
        admin.dispose()
