"""Rollout-safety test: populated revision-0098 database → head.

Simulates the production upgrade path for the bot MESSAGE_EDIT
application (migration 0099 ``messages.edited_at``): a realistic
pre-existing message dataset must survive the upgrade unchanged (the
new column arrives NULL — never edited), and the column backs the edit
ordering guard (an older edit never overwrites a newer one's text).
Runs against a scratch database inside the test Postgres server so the
shared testcontainer schema is untouched.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.asyncio

REV_0098 = "0098_waha_upgrade_checks"
NOW = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)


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


async def test_messages_edited_at_additive_upgrade_and_guard(postgres_url) -> None:
    """Pre-existing messages keep NULL ``edited_at`` (never edited), and
    after the upgrade the edit ordering guard works: an older edit never
    regresses a newer edit's final text; downgrade drops the column."""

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
        _upgrade(sync_url, REV_0098)
        user_id = uuid.uuid4()
        connection_id = uuid.uuid4()
        seed = create_engine(sync_url)
        with seed.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (id, phone_number, first_name)"
                    " VALUES (:u, '+972500000000', 'מיקה')"
                ),
                {"u": user_id},
            )
            conn.execute(
                text(
                    "INSERT INTO whatsapp_connections (id, user_id, provider,"
                    " provider_connection_id, credentials, webhook_token_hash,"
                    " connection_status)"
                    " VALUES (:c, :u, 'waha', 'seed-session', 'x'::bytea,"
                    " 'h'::bytea, 'connected')"
                ),
                {"c": connection_id, "u": user_id},
            )
            conn.execute(
                text(
                    "INSERT INTO messages (id, user_id, connection_id, chat_id,"
                    " provider_message_id, direction, timestamp, message_type, text,"
                    " created_at)"
                    " VALUES (:id, :u, :c, '867051314767696@bot', '3AF0',"
                    " 'inbound', :at, 'text', 'first revision', :at)"
                ),
                {"id": uuid.uuid4(), "u": user_id, "c": connection_id, "at": NOW},
            )

        # Upgrade to head: the column arrives NULL for pre-existing rows.
        _upgrade(sync_url, "head")
        with seed.connect() as conn:
            row = (
                conn.execute(
                    text(
                        "SELECT text, edited_at FROM messages"
                        " WHERE provider_message_id = '3AF0'"
                    )
                )
                .mappings()
                .one()
            )
            assert row["text"] == "first revision"
            assert row["edited_at"] is None, "pre-existing rows are never-edited"

        # The edit ordering guard: a newer edit applies, an older edit
        # never regresses it (the SQL guard the repository relies on).
        newer = NOW + timedelta(seconds=10)
        older = NOW + timedelta(seconds=5)
        with seed.begin() as conn:
            updated = conn.execute(
                text(
                    "UPDATE messages SET text = 'final text',"
                    " edited_at = :ts, guard_processed_at = NULL"
                    " WHERE provider_message_id = '3AF0'"
                    " AND (edited_at IS NULL OR edited_at <= :ts)"
                    " RETURNING id"
                ),
                {"ts": newer},
            ).scalar_one_or_none()
            assert updated is not None
            stale = conn.execute(
                text(
                    "UPDATE messages SET text = 'stale intermediate',"
                    " edited_at = :ts"
                    " WHERE provider_message_id = '3AF0'"
                    " AND (edited_at IS NULL OR edited_at <= :ts)"
                    " RETURNING id"
                ),
                {"ts": older},
            ).scalar_one_or_none()
            assert stale is None, "an older edit never wins"
            final = (
                conn.execute(
                    text(
                        "SELECT text, edited_at, guard_processed_at FROM messages"
                        " WHERE provider_message_id = '3AF0'"
                    )
                )
                .mappings()
                .one()
            )
            assert final["text"] == "final text"
            assert final["edited_at"] == newer
            assert final["guard_processed_at"] is None

        # Downgrade drops the column (rollback path).
        from alembic import command

        saved_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = ""
        try:
            command.downgrade(_alembic_config(sync_url), REV_0098)
        finally:
            if saved_url is not None:
                os.environ["DATABASE_URL"] = saved_url
            else:
                os.environ.pop("DATABASE_URL", None)
        with seed.connect() as conn:
            columns = {
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_name = 'messages'"
                    )
                )
            }
            assert "edited_at" not in columns
        seed.dispose()
    finally:
        cleanup = create_engine(server_url, isolation_level="AUTOCOMMIT")
        with cleanup.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}" WITH (FORCE)')
        cleanup.dispose()
