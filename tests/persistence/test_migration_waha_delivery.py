"""Rollout-safety test: populated revision-0096 database → head.

Simulates the production upgrade path for the WAHA worker delivery
telemetry (migration 0097): a realistic pre-existing ``waha_workers``
dataset must survive unchanged and gain the nullable ``delivery`` /
``delivery_observed_at`` columns (NULL for every existing row — old
agents report no delivery telemetry and every metric renders as
explicitly unknown, never healthy and never zero). Downgrade drops the
columns without touching the worker rows. Runs against a scratch
database inside the test Postgres server so the shared testcontainer
schema is untouched.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.asyncio

REV_0096 = "0096_newsletter_v2_posts"
NOW = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)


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


async def test_populated_0096_upgrades_and_downgrades_cleanly(postgres_url) -> None:
    """REGRESSION (rollout): existing worker rows survive the delivery
    columns; new columns are NULL (unknown, not zero); downgrade drops
    only the new columns."""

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
        _upgrade(sync_url, REV_0096)

        seed = create_engine(sync_url)
        try:
            with seed.begin() as conn:
                for wid in ("waha-01-8e3dfc4bab32", "waha-05-41c61c2aeffc"):
                    conn.execute(
                        text(
                            "INSERT INTO waha_workers (worker_id, region,"
                            " endpoint, max_sessions, active_sessions,"
                            " agent_version, health, reported_heartbeat,"
                            " pending, management_protocol)"
                            " VALUES (:wid, 'uk-lon1', 'http://127.0.0.1:3000',"
                            " 4, 1, '1.0', 'degraded', :ts, 3, 1)"
                        ),
                        {"wid": wid, "ts": NOW},
                    )
        finally:
            seed.dispose()

        _upgrade(sync_url, "head")

        check = create_engine(sync_url)
        try:
            with check.begin() as conn:
                columns = {
                    row[0]
                    for row in conn.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns"
                            " WHERE table_name = 'waha_workers'"
                        )
                    )
                }
                assert {"delivery", "delivery_observed_at"} <= columns
                rows = conn.execute(
                    text(
                        "SELECT worker_id, health, pending, delivery,"
                        " delivery_observed_at FROM waha_workers ORDER BY worker_id"
                    )
                ).fetchall()
                assert len(rows) == 2
                for row in rows:
                    assert row.health == "degraded"  # pre-existing data intact
                    assert row.pending == 3
                    assert row.delivery is None  # NULL — unknown, not zero
                    assert row.delivery_observed_at is None
        finally:
            check.dispose()

        from alembic import command

        saved_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = ""
        try:
            command.downgrade(_alembic_config(sync_url), REV_0096)
        finally:
            if saved_url is not None:
                os.environ["DATABASE_URL"] = saved_url
            else:
                os.environ.pop("DATABASE_URL", None)

        after = create_engine(sync_url)
        try:
            with after.begin() as conn:
                columns = {
                    row[0]
                    for row in conn.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns"
                            " WHERE table_name = 'waha_workers'"
                        )
                    )
                }
                assert "delivery" not in columns
                assert "delivery_observed_at" not in columns
                count = conn.execute(
                    text("SELECT count(*) FROM waha_workers")
                ).scalar_one()
                assert count == 2  # worker rows survive the downgrade
        finally:
            after.dispose()
    finally:
        cleanup = create_engine(server_url, isolation_level="AUTOCOMMIT")
        try:
            with cleanup.connect() as conn:
                conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
        finally:
            cleanup.dispose()
