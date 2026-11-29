"""Rollout-safety test: populated revision-0068 database → head.

Simulates the production upgrade path for the consent feature
(migrations 0069 + 0070 + 0071): a realistic pre-existing dataset must
survive unchanged, and the new consent tables must arrive empty (no
fabricated consent). Runs against a scratch database inside the test
Postgres server so the shared testcontainer schema is untouched.

Rollback behavior (documented, deliberately NOT executed beyond the safe
first step): ``downgrade`` of 0071 drops only the partial unique index;
downgrading 0070/0069 would DROP the consent audit tables — these are
consent records and must be exported and legally reviewed before any
production downgrade. The test verifies the safe 0071→0070 downgrade only.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.asyncio

REV_0068 = "0068_waha_account_identity"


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


def _downgrade(sync_db_url: str, revision: str) -> None:
    from alembic import command

    saved_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = ""
    try:
        command.downgrade(_alembic_config(sync_db_url), revision)
    finally:
        if saved_url is not None:
            os.environ["DATABASE_URL"] = saved_url
        else:
            os.environ.pop("DATABASE_URL", None)


async def test_populated_0068_upgrades_to_head_unchanged(postgres_url) -> None:
    """REGRESSION (rollout): upgrading a populated revision-0068 database
    through 0069/0070/0071 preserves every existing record, status and
    connection identity, and creates the consent tables EMPTY.

    Production invariant: the consent feature must be a no-op for existing
    customers — no data changes, no fabricated consent records.
    """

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
        # 1. Fresh database at revision 0068 (the pre-consent world).
        _upgrade(sync_url, REV_0068)

        seed = create_engine(sync_url)
        try:
            with seed.begin() as conn:
                guardian = str(uuid.uuid4())
                child = str(uuid.uuid4())
                guardian2 = str(uuid.uuid4())
                child2 = str(uuid.uuid4())
                child3 = str(uuid.uuid4())
                for uid, phone, name, status in [
                    (guardian, "+972540000001", "דנה", "active"),
                    (child, "+972540000002", "אוריה", "active"),
                    (guardian2, "+972540000003", "רות", "active"),
                    (child2, "+972540000004", "נועה", "active"),
                    (child3, "+972540000005", "ים", "active"),
                ]:
                    conn.execute(
                        text(
                            "INSERT INTO users (id, phone_number, timezone, "
                            "first_name, onboarding_status) "
                            "VALUES (:id, :phone, 'Asia/Jerusalem', :name, :status)"
                        ),
                        {"id": uid, "phone": phone, "name": name, "status": status},
                    )
                # Active (authorized + activated) link — the existing customer.
                conn.execute(
                    text(
                        "INSERT INTO guardian_child_links (id, guardian_user_id, "
                        "child_user_id, status, guardian_authorized_at, "
                        "safety_enabled_at) VALUES (:id, :g, :c, 'active', "
                        "'2026-10-01T09:00:00+00', '2026-10-01T09:05:00+00')"
                    ),
                    {"id": str(uuid.uuid4()), "g": guardian, "c": child},
                )
                # Pending-unauthorized link — mid-onboarding customer.
                conn.execute(
                    text(
                        "INSERT INTO guardian_child_links (id, guardian_user_id, "
                        "child_user_id, status) VALUES (:id, :g, :c, 'pending')"
                    ),
                    {"id": str(uuid.uuid4()), "g": guardian2, "c": child2},
                )
                # Revoked link.
                conn.execute(
                    text(
                        "INSERT INTO guardian_child_links (id, guardian_user_id, "
                        "child_user_id, status, guardian_authorized_at, "
                        "safety_enabled_at) VALUES (:id, :g, :c, 'revoked', "
                        "'2026-09-01T09:00:00+00', '2026-09-01T09:05:00+00')"
                    ),
                    {"id": str(uuid.uuid4()), "g": guardian, "c": child3},
                )
                # Connected WAHA session for the child + a message + incident.
                connection_id = str(uuid.uuid4())
                conn.execute(
                    text(
                        "INSERT INTO whatsapp_connections (id, user_id, provider, "
                        "provider_connection_id, credentials, webhook_token_hash, "
                        "connection_status, provider_raw_status) "
                        "VALUES (:id, :u, 'waha', 'echo-0042', :creds, :hash, "
                        "'connected', 'WORKING')"
                    ),
                    {
                        "id": connection_id,
                        "u": child,
                        "creds": b"",
                        "hash": b"",
                    },
                )
                conn.execute(
                    text(
                        "INSERT INTO waha_sessions (session_name, user_id, "
                        "worker_id, status, event_seq) "
                        "VALUES ('echo-0042', :u, 'waha-1', 'connected', 3)"
                    ),
                    {"u": child},
                )
                conn.execute(
                    text(
                        "INSERT INTO messages (id, user_id, connection_id, chat_id, "
                        "provider_message_id, direction, sender_id, timestamp, "
                        "message_type, text) "
                        "VALUES (:id, :u, :conn, 'friend@c.us', :mid, 'inbound', "
                        "'friend@c.us', '2026-10-02T10:00:00+00', 'text', "
                        "'הודעה קיימת')"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "u": child,
                        "conn": connection_id,
                        "mid": "wamid-1",
                    },
                )
                conn.execute(
                    text(
                        "INSERT INTO alerted_incidents (id, child_user_id, "
                        "chat_id, alert_type, summary, severity_summary, "
                        "notified_severity_summary, last_seen_at) "
                        "VALUES (:id, :u, 'friend@c.us', 'security', "
                        "'סיכום קיים', 'חמור', 'חמור', "
                        "'2026-10-02T10:05:00+00')"
                    ),
                    {"id": str(uuid.uuid4()), "u": child},
                )
        finally:
            seed.dispose()

        # 2. Capture the pre-upgrade state for comparison.
        before = {}
        verify = create_engine(sync_url)
        try:
            with verify.connect() as conn:
                before["links"] = [
                    tuple(r)
                    for r in conn.execute(
                        text(
                            "SELECT guardian_user_id, child_user_id, status, "
                            "guardian_authorized_at, safety_enabled_at "
                            "FROM guardian_child_links ORDER BY child_user_id"
                        )
                    )
                ]
                before["connections"] = [
                    tuple(r)
                    for r in conn.execute(
                        text(
                            "SELECT user_id, provider, provider_connection_id, "
                            "connection_status, provider_raw_status "
                            "FROM whatsapp_connections"
                        )
                    )
                ]
                before["sessions"] = [
                    tuple(r)
                    for r in conn.execute(
                        text("SELECT session_name, user_id, status FROM waha_sessions")
                    )
                ]
                before["messages"] = [
                    tuple(r)
                    for r in conn.execute(
                        text(
                            "SELECT user_id, chat_id, provider_message_id, text "
                            "FROM messages"
                        )
                    )
                ]
                before["incidents"] = [
                    tuple(r)
                    for r in conn.execute(
                        text(
                            "SELECT child_user_id, alert_type, summary "
                            "FROM alerted_incidents"
                        )
                    )
                ]
        finally:
            verify.dispose()

        # 3. Upgrade through the consent migrations to head.
        _upgrade(sync_url, "head")

        after = {}
        verify = create_engine(sync_url)
        try:
            with verify.connect() as conn:
                after["links"] = [
                    tuple(r)
                    for r in conn.execute(
                        text(
                            "SELECT guardian_user_id, child_user_id, status, "
                            "guardian_authorized_at, safety_enabled_at "
                            "FROM guardian_child_links ORDER BY child_user_id"
                        )
                    )
                ]
                after["connections"] = [
                    tuple(r)
                    for r in conn.execute(
                        text(
                            "SELECT user_id, provider, provider_connection_id, "
                            "connection_status, provider_raw_status "
                            "FROM whatsapp_connections"
                        )
                    )
                ]
                after["sessions"] = [
                    tuple(r)
                    for r in conn.execute(
                        text("SELECT session_name, user_id, status FROM waha_sessions")
                    )
                ]
                after["messages"] = [
                    tuple(r)
                    for r in conn.execute(
                        text(
                            "SELECT user_id, chat_id, provider_message_id, text "
                            "FROM messages"
                        )
                    )
                ]
                after["incidents"] = [
                    tuple(r)
                    for r in conn.execute(
                        text(
                            "SELECT child_user_id, alert_type, summary "
                            "FROM alerted_incidents"
                        )
                    )
                ]
                # Consent tables exist and are EMPTY — no fabricated consent.
                for table in ("guardian_consents", "guardian_consent_challenges"):
                    count = conn.execute(
                        text(f"SELECT count(*) FROM {table}")
                    ).scalar_one()
                    assert count == 0, f"{table} must start empty"
                # The one-open-challenge invariant index exists.
                index = conn.execute(
                    text(
                        "SELECT indexname FROM pg_indexes WHERE indexname = "
                        "'uq_guardian_consent_challenges_open_enrollment'"
                    )
                ).scalar_one_or_none()
                assert index is not None
                # The consent-record → challenge FK exists.
                fk = conn.execute(
                    text(
                        "SELECT count(*) FROM information_schema."
                        "table_constraints WHERE constraint_name = "
                        "'fk_guardian_consents_challenge_token'"
                    )
                ).scalar_one()
                assert fk == 1
        finally:
            verify.dispose()

        for key, expected in before.items():
            assert after[key] == expected, f"{key} changed across the upgrade"

        # 4. Documented safe downgrade: 0071 → 0070 removes ONLY the partial
        #    unique index. (Further downgrades would drop the consent audit
        #    tables and are out of scope by design — see the migration
        #    docstrings and docs/privacy-launch-readiness.md.)
        _downgrade(sync_url, "0070_guardian_consent_challenges")
        verify = create_engine(sync_url)
        try:
            with verify.connect() as conn:
                gone = conn.execute(
                    text(
                        "SELECT indexname FROM pg_indexes WHERE indexname = "
                        "'uq_guardian_consent_challenges_open_enrollment'"
                    )
                ).scalar_one_or_none()
                assert gone is None
                # Consent tables still present (audit records preserved).
                count = conn.execute(
                    text("SELECT count(*) FROM guardian_consents")
                ).scalar_one()
                assert count == 0
        finally:
            verify.dispose()

        # 5. Round-trip back to head for cleanliness.
        _upgrade(sync_url, "head")
    finally:
        admin = create_engine(server_url, isolation_level="AUTOCOMMIT")
        try:
            with admin.connect() as conn:
                conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
        finally:
            admin.dispose()


async def test_legacy_button_routes_end_to_end_fail_closed() -> None:
    """Rolling deployment: an OLD (token-less) ``onboarding:authorize``
    interactive button, delivered as a production-shaped 360dialog
    webhook, parses and routes end-to-end — and fails closed into a fresh
    consent request rather than authorizing anything."""
    import asyncio
    import sys
    from pathlib import Path

    services_dir = str(Path(__file__).resolve().parents[1] / "services")
    if services_dir not in sys.path:
        sys.path.insert(0, services_dir)
    import test_onboarding_waha as waha

    h = waha.GuardHarness()
    await h.users.create_user(
        waha.GUARDIAN_PHONE, first_name="דנה", onboarding_status="active"
    )
    child = await h.users.create_user(
        waha.CHILD_PHONE, first_name="אוריה", onboarding_status="active"
    )
    from datetime import datetime, timezone

    await h.links.upsert_pending(
        guardian_user_id=(await h.users.get_by_phone(waha.GUARDIAN_PHONE))[0],
        child_user_id=child,
        now=datetime.now(timezone.utc),
    )

    # Old-format button from a message sent before the deployment.
    await h.webhook(
        waha._d360_button_reply(
            "wa-legacy-1", waha.GUARDIAN_PHONE, "onboarding:authorize", "אני מאשר/ת"
        )
    )
    await asyncio.sleep(0.05)
    link = await h.links.get_pending_for_pair(
        guardian_user_id=(await h.users.get_by_phone(waha.GUARDIAN_PHONE))[0],
        child_user_id=child,
    )
    assert link is not None and link.guardian_authorized_at is None
    # A fresh, challenge-bound consent request was presented instead.
    fresh = [
        buttons
        for _p, _b, buttons in h.bot.sent_buttons
        if any(str(b["id"]).startswith("onboarding:authorize:") for b in buttons)
    ]
    assert fresh, "legacy click must trigger a fresh challenge-bound request"
