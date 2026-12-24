"""Database-backed Baileys connector event consumption tests."""

from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from echo_v2.integrations.baileys.events import BaileysMessageEvent
from echo_v2.persistence.baileys_events import BaileysEventRepository
from echo_v2.persistence.postgres_guard import PostgresGuardianChildLinkRepository
from echo_v2.persistence.postgres_pipeline_events import PostgresPipelineEventRepository
from echo_v2.persistence.postgres_whatsapp_connections import (
    PostgresWhatsAppConnectionRepository,
)
from echo_v2.persistence.user_repository import PostgresUserRepository
from echo_v2.ports.whatsapp import (
    ConnectionStatus,
    ConnectionStatusSnapshot,
    PairingOutcome,
    PairingResult,
)
from echo_v2.services.onboarding import OnboardingService

pytestmark = pytest.mark.asyncio


async def _create_connector_tables(session_factory) -> None:
    async with session_factory() as session:
        await session.execute(text("CREATE SCHEMA IF NOT EXISTS whatsapp_connector"))
        await session.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS whatsapp_connector.connections (
                    id uuid PRIMARY KEY,
                    status text NOT NULL DEFAULT 'provisioning',
                    raw_status text,
                    state_version bigint NOT NULL DEFAULT 0
                )
                """
            )
        )
        await session.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS whatsapp_connector.event_inbox (
                    id bigserial PRIMARY KEY,
                    event_id text NOT NULL,
                    connection_id uuid NOT NULL
                        REFERENCES whatsapp_connector.connections(id) ON DELETE CASCADE,
                    event_type text NOT NULL,
                    payload jsonb NOT NULL,
                    received_at timestamptz NOT NULL DEFAULT now(),
                    processed_at timestamptz,
                    UNIQUE(connection_id, event_id)
                )
                """
            )
        )
        await session.commit()


async def test_consumer_claims_updates_and_enqueues_once(
    session_factory,
    clean_db,
):
    await _create_connector_tables(session_factory)
    user_id = str(uuid.uuid4())
    guardian_id = str(uuid.uuid4())
    connection_id = str(uuid.uuid4())
    connector_id = str(uuid.uuid4())
    event_id = f"state:{connector_id}:42"
    payload = {
        "schema_version": 1,
        "event_type": "connection_state",
        "event_id": event_id,
        "provider": "baileys",
        "connection_id": connector_id,
        "status": "pairing_required",
        "provider_raw_status": "logged_out:401",
        "state_version": 42,
        "timestamp": "2026-10-03T00:00:00Z",
    }

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO users(id, phone_number, onboarding_status) VALUES (:id, :phone, 'active')"
            ),
            {"id": user_id, "phone": "972500000001"},
        )
        await session.execute(
            text(
                "INSERT INTO users(id, phone_number, onboarding_status) VALUES (:id, :phone, 'active')"
            ),
            {"id": guardian_id, "phone": "972500000009"},
        )
        await session.execute(
            text(
                "INSERT INTO guardian_child_links(guardian_user_id, child_user_id, status, guardian_authorized_at, safety_enabled_at) VALUES (:guardian, :child, 'active', now(), now())"
            ),
            {"guardian": guardian_id, "child": user_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO whatsapp_connections(
                    id, user_id, provider, provider_connection_id, credentials,
                    webhook_token_hash, connection_status, provider_raw_status
                ) VALUES(
                    :id, :user_id, 'baileys', :provider_id, :credentials,
                    :webhook_hash, 'connected', 'open'
                )
                """
            ),
            {
                "id": connection_id,
                "user_id": user_id,
                "provider_id": connector_id,
                "credentials": b"",
                "webhook_hash": b"",
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO whatsapp_connector.connections(id, status, raw_status)
                VALUES (:id, 'pairing_required', 'logged_out:401')
                """
            ),
            {"id": connector_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO whatsapp_connector.event_inbox(
                    event_id, connection_id, event_type, payload
                ) VALUES (:event_id, :connection_id, 'connection_state', CAST(:payload AS jsonb))
                """
            ),
            {
                "event_id": event_id,
                "connection_id": connector_id,
                "payload": json.dumps(payload),
            },
        )
        await session.commit()

    repository = BaileysEventRepository(session_factory)
    claimed = await repository.claim_batch(
        "test-worker", batch_size=50, lease_seconds=60
    )
    assert len(claimed) == 1
    assert claimed[0].event.status is ConnectionStatus.PAIRING_REQUIRED
    assert (
        await repository.claim_batch("second-worker", batch_size=50, lease_seconds=60)
        == []
    )

    assert (
        await repository.process_claimed_event(
            claimed[0], notification_message="reauth"
        )
        is True
    )
    assert (
        await repository.claim_batch("test-worker-2", batch_size=50, lease_seconds=60)
        == []
    )

    async with session_factory() as session:
        status = (
            await session.execute(
                text("SELECT connection_status FROM whatsapp_connections WHERE id=:id"),
                {"id": connection_id},
            )
        ).scalar_one()
        action = (
            await session.execute(
                text("SELECT payload FROM scheduled_actions WHERE user_id=:user_id"),
                {"user_id": guardian_id},
            )
        ).scalar_one()
        ledger = (
            await session.execute(
                text(
                    "SELECT status, notification_state FROM baileys_connector_event_processing WHERE event_id=:event_id"
                ),
                {"event_id": event_id},
            )
        ).one()
        transport = (
            await session.execute(
                text(
                    "SELECT processed_at FROM whatsapp_connector.event_inbox WHERE event_id=:event_id"
                ),
                {"event_id": event_id},
            )
        ).scalar_one()

    assert status == "pairing_required"
    async with session_factory() as session:
        events = (
            await session.execute(
                text(
                    "SELECT event_name, event_id, metadata FROM pipeline_events WHERE pipeline='guard_reconnect' ORDER BY created_at, id"
                )
            )
        ).all()
    assert {row.event_name for row in events} >= {
        "reconnect.auth_lost",
        "reconnect.notification_queued",
    }
    assert any(row.event_id == event_id for row in events)
    assert all(
        "phone" not in str(row.metadata) and "qr" not in str(row.metadata)
        for row in events
    )
    assert action["template"]["name"] == "guard_reconnect_v1"
    assert action["reconnect_request_id"]
    assert action["idempotency_key"].startswith("baileys-reauth:")
    assert ledger == ("processed", "pending")
    assert transport is not None
    await repository.mark_notification_sent(event_id)
    async with session_factory() as session:
        assert (
            await session.execute(
                text(
                    "SELECT notification_state FROM baileys_connector_event_processing WHERE event_id=:event_id"
                ),
                {"event_id": event_id},
            )
        ).scalar_one() == "sent"
        connected_event_id = f"state:{connector_id}:43"
        connected_payload = {
            **payload,
            "event_id": connected_event_id,
            "status": "connected",
            "provider_raw_status": "open",
            "state_version": 43,
        }
        await session.execute(
            text(
                "INSERT INTO whatsapp_connector.event_inbox(event_id,connection_id,event_type,payload) VALUES (:event_id,:connection_id,'connection_state',CAST(:payload AS jsonb))"
            ),
            {
                "event_id": connected_event_id,
                "connection_id": connector_id,
                "payload": json.dumps(connected_payload),
            },
        )
        await session.commit()
    connected_claim = (
        await repository.claim_batch("worker-3", batch_size=50, lease_seconds=60)
    )[0]
    assert (
        await repository.process_claimed_event(
            connected_claim, notification_message="reauth"
        )
        is False
    )
    async with session_factory() as session:
        assert (
            await session.execute(
                text(
                    "SELECT processed_at FROM whatsapp_connector.event_inbox WHERE event_id=:event_id"
                ),
                {"event_id": connected_event_id},
            )
        ).scalar_one() is not None


async def test_state_event_stale_version_marks_transport_row(session_factory, clean_db):
    await _create_connector_tables(session_factory)
    user_id = str(uuid.uuid4())
    connection_id = str(uuid.uuid4())
    connector_id = str(uuid.uuid4())
    event_id = f"state:{connector_id}:9"
    payload = {
        "schema_version": 1,
        "event_type": "connection_state",
        "event_id": event_id,
        "provider": "baileys",
        "connection_id": connector_id,
        "status": "connected",
        "provider_raw_status": "open",
        "state_version": 9,
        "timestamp": "2026-10-03T00:00:00Z",
    }

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO users(id, phone_number, onboarding_status) VALUES (:id, :phone, 'active')"
            ),
            {"id": user_id, "phone": "972500000002"},
        )
        await session.execute(
            text(
                """
                INSERT INTO whatsapp_connections(
                    id, user_id, provider, provider_connection_id, credentials,
                    webhook_token_hash, connection_status, baileys_state_version
                ) VALUES(
                    :id, :user_id, 'baileys', :provider_id, :credentials,
                    :webhook_hash, 'connected', 11
                )
                """
            ),
            {
                "id": connection_id,
                "user_id": user_id,
                "provider_id": connector_id,
                "credentials": b"",
                "webhook_hash": b"",
            },
        )
        await session.execute(
            text(
                "INSERT INTO whatsapp_connector.connections(id, status) VALUES (:id, 'connected')"
            ),
            {"id": connector_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO whatsapp_connector.event_inbox(
                    event_id, connection_id, event_type, payload
                ) VALUES (:event_id, :connection_id, 'connection_state', CAST(:payload AS jsonb))
                """
            ),
            {
                "event_id": event_id,
                "connection_id": connector_id,
                "payload": json.dumps(payload),
            },
        )
        await session.commit()

    repository = BaileysEventRepository(session_factory)
    claimed = [
        item
        for item in await repository.claim_batch(
            "test-worker", batch_size=50, lease_seconds=60
        )
        if item.event.event_id == event_id
    ]
    assert len(claimed) == 1
    assert (
        await repository.process_claimed_event(
            claimed[0], notification_message="reauth"
        )
        is False
    )

    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    """
                    SELECT p.status AS ledger_status, e.processed_at AS transport_processed_at
                      FROM baileys_connector_event_processing p
                      JOIN whatsapp_connector.event_inbox e ON e.event_id = p.event_id
                     WHERE p.event_id = :event_id
                    """
                ),
                {"event_id": event_id},
            )
        ).one()
    assert row.ledger_status == "processed"
    assert row.transport_processed_at is not None
    assert [
        item
        for item in await repository.claim_batch(
            "test-worker-2", batch_size=50, lease_seconds=60
        )
        if item.event.event_id == event_id
    ] == []


async def test_recent_event_queries(session_factory, clean_db):
    await _create_connector_tables(session_factory)
    repository = BaileysEventRepository(session_factory)
    assert isinstance(await repository.recent_connection_events(), list)
    assert isinstance(await repository.recent_processing_failures(), list)


async def test_reconnect_request_queries_and_atomic_close(session_factory, clean_db):
    child_id = str(uuid.uuid4())
    guardian_id = str(uuid.uuid4())
    connection_id = str(uuid.uuid4())
    request_id = str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO users(id, phone_number, first_name, onboarding_status) VALUES (:id, :phone, 'Auria', 'active')"
            ),
            {"id": child_id, "phone": "+972500000010"},
        )
        await session.execute(
            text(
                "INSERT INTO users(id, phone_number, onboarding_status) VALUES (:id, :phone, 'active')"
            ),
            {"id": guardian_id, "phone": "+972500000011"},
        )
        await session.execute(
            text(
                "INSERT INTO whatsapp_connections(id, user_id, provider, provider_connection_id, credentials, webhook_token_hash, connection_status) VALUES (:id, :user_id, 'baileys', :provider_id, :credentials, :token, 'pairing_required')"
            ),
            {
                "id": connection_id,
                "user_id": child_id,
                "provider_id": str(uuid.uuid4()),
                "credentials": b"",
                "token": b"",
            },
        )
        await session.execute(
            text(
                "INSERT INTO guardian_child_links(guardian_user_id, child_user_id, status, guardian_authorized_at, safety_enabled_at) VALUES (:guardian, :child, 'active', now(), now())"
            ),
            {"guardian": guardian_id, "child": child_id},
        )
        await session.execute(
            text(
                "INSERT INTO guard_reconnect_requests(id, child_user_id, guardian_user_id, episode_key, connection_id) VALUES (:id, :child, :guardian, 'episode-queries', :connection)"
            ),
            {
                "id": request_id,
                "child": child_id,
                "guardian": guardian_id,
                "connection": connection_id,
            },
        )
        await session.commit()
    repository = BaileysEventRepository(session_factory)
    assert (
        str((await repository.list_open_reconnect_requests(guardian_id))[0]["id"])
        == request_id
    )
    assert (
        str(
            (await repository.list_open_reconnect_requests_for_child(child_id))[0][
                "guardian_user_id"
            ]
        )
        == guardian_id
    )
    loaded = await repository.get_reconnect_request(request_id)
    assert loaded is not None and loaded["first_name"] == "Auria"
    bot, provisioner = AsyncMock(), AsyncMock()
    provisioner.get_pairing_qr.return_value = PairingResult(
        outcome=PairingOutcome.PREPARING
    )
    onboarding = OnboardingService(
        bot=bot,
        user_repo=PostgresUserRepository(session_factory),
        connection_repo=PostgresWhatsAppConnectionRepository(session_factory),
        provisioner=provisioner,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=PostgresGuardianChildLinkRepository(session_factory),
        reconnect_requests=repository,
    )
    await onboarding.handle_guard_reconnect("972500000011", request_id)
    assert bot.send_buttons.await_count == 1
    await onboarding.handle_guard_reconnect_qr("972500000011", request_id)
    provisioner.get_pairing_qr.assert_awaited_once()
    await repository.close_reconnect_episode(child_id, "episode-queries")
    assert await repository.list_open_reconnect_requests(guardian_id) == []
    await repository.close_open_reconnect_requests(child_id)
    await repository.complete_verified_reconnect(child_id)
    assert await repository.list_open_reconnect_requests(guardian_id) == []


async def test_wrong_account_keeps_reconnect_episode_until_verified_recovery(
    session_factory, clean_db
):
    await _create_connector_tables(session_factory)
    child_id, guardian_id, guardian2_id, connection_id, connector_id = (
        str(uuid.uuid4()) for _ in range(5)
    )
    child_phone = "+972546610654"
    guardian_phone = "+972546610653"
    guardian2_phone = "+972546610652"
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO users(id, phone_number, onboarding_status) VALUES (:id, :phone, 'active')"
            ),
            {"id": child_id, "phone": child_phone},
        )
        await session.execute(
            text(
                "INSERT INTO users(id, phone_number, onboarding_status) VALUES (:id, :phone, 'active')"
            ),
            {"id": guardian_id, "phone": guardian_phone},
        )
        await session.execute(
            text(
                "INSERT INTO users(id, phone_number, onboarding_status) VALUES (:id, :phone, 'active')"
            ),
            {"id": guardian2_id, "phone": guardian2_phone},
        )
        await session.execute(
            text("""INSERT INTO guardian_child_links(
                guardian_user_id, child_user_id, status, guardian_authorized_at, safety_enabled_at
            ) VALUES (:guardian, :child, 'active', now(), now())"""),
            {"guardian": guardian_id, "child": child_id},
        )
        await session.execute(
            text("""INSERT INTO guardian_child_links(
                guardian_user_id, child_user_id, status, guardian_authorized_at, safety_enabled_at
            ) VALUES (:guardian, :child, 'active', now(), now())"""),
            {"guardian": guardian2_id, "child": child_id},
        )
        await session.execute(
            text("""INSERT INTO whatsapp_connections(
                id, user_id, provider, provider_connection_id, credentials,
                webhook_token_hash, connection_status, last_authenticated_at
            ) VALUES (:id, :user_id, 'baileys', :provider_id, :credentials,
                      :webhook_hash, 'connected', now())"""),
            {
                "id": connection_id,
                "user_id": child_id,
                "provider_id": connector_id,
                "credentials": b"",
                "webhook_hash": b"",
            },
        )
        await session.execute(
            text(
                "INSERT INTO whatsapp_connector.connections(id, status) VALUES (:id, 'connected')"
            ),
            {"id": connector_id},
        )
        await session.commit()

    repository = BaileysEventRepository(session_factory)

    async def apply_state(version: int | None, status: str, raw: str) -> bool:
        event_id = (
            f"state:{connector_id}:{version if version is not None else 'legacy'}"
        )
        payload = {
            "schema_version": 1,
            "event_type": "connection_state",
            "event_id": event_id,
            "provider": "baileys",
            "connection_id": connector_id,
            "status": status,
            "provider_raw_status": raw,
            "state_version": version,
            "timestamp": "2026-10-20T00:00:00Z",
        }
        async with session_factory() as session:
            await session.execute(
                text("""INSERT INTO whatsapp_connector.event_inbox(
                    event_id, connection_id, event_type, payload
                ) VALUES (:event_id, :connection_id, 'connection_state', CAST(:payload AS jsonb))"""),
                {
                    "event_id": event_id,
                    "connection_id": connector_id,
                    "payload": json.dumps(payload),
                },
            )
            await session.commit()
        claimed = await repository.claim_batch(
            "worker", batch_size=100, lease_seconds=60
        )
        matching = [item for item in claimed if item.event.event_id == event_id]
        assert len(matching) == 1
        return await repository.process_claimed_event(
            matching[0], notification_message="reauth"
        )

    async def episode_state() -> tuple[str | None, int, int]:
        async with session_factory() as session:
            episode = (
                await session.execute(
                    text(
                        "SELECT auth_loss_episode_key FROM whatsapp_connections WHERE id=:id"
                    ),
                    {"id": connection_id},
                )
            ).scalar_one()
            open_requests = (
                await session.execute(
                    text(
                        "SELECT count(*) FROM guard_reconnect_requests WHERE child_user_id=:child AND status='open'"
                    ),
                    {"child": child_id},
                )
            ).scalar_one()
            actions = (
                await session.execute(
                    text(
                        "SELECT count(*) FROM scheduled_actions WHERE user_id=:guardian"
                    ),
                    {"guardian": guardian_id},
                )
            ).scalar_one()
            return episode, open_requests, actions

    assert await apply_state(10, "degraded", "disconnect:500") is False
    assert await episode_state() == (None, 0, 0)
    assert await apply_state(11, "pairing_required", "logged_out:401") is True
    episode, open_count, action_count = await episode_state()
    assert episode is not None and (open_count, action_count) == (2, 1)
    links = PostgresGuardianChildLinkRepository(session_factory)
    assert await links.get_active_for_child(child_id) is None
    assert await apply_state(9, "connected", "open") is False
    assert await apply_state(None, "connected", "open") is False
    async with session_factory() as session:
        status, version = (
            await session.execute(
                text(
                    "SELECT connection_status, baileys_state_version FROM whatsapp_connections WHERE id=:id"
                ),
                {"id": connection_id},
            )
        ).one()
    assert (status, version) == ("pairing_required", 11)
    assert await episode_state() == (episode, 2, 1)
    assert await apply_state(12, "connected", "open") is False
    assert await links.get_active_for_child(child_id) is None
    assert await repository.reconnect_child_for_event(connector_id, 12) is None
    assert await repository.reconnect_child_for_event(connector_id, 13) == child_id

    bot, provisioner = AsyncMock(), AsyncMock()
    provisioner.get_status.return_value = ConnectionStatusSnapshot(
        status=ConnectionStatus.PAIRING_REQUIRED, phone_number=child_phone
    )
    onboarding = OnboardingService(
        bot=bot,
        user_repo=PostgresUserRepository(session_factory),
        connection_repo=PostgresWhatsAppConnectionRepository(session_factory),
        provisioner=provisioner,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=PostgresGuardianChildLinkRepository(session_factory),
        reconnect_requests=repository,
    )
    await onboarding.handle_connection_established(child_id, child_phone)
    assert bot.send_text.call_count == 1
    assert "לא תואם" in bot.send_text.call_args.args[1]
    assert await episode_state() == (episode, 2, 1)
    provisioner.get_status.return_value = ConnectionStatusSnapshot(
        status=ConnectionStatus.CONNECTED, phone_number="+972546610655"
    )
    await onboarding.handle_connection_established(child_id, child_phone)
    assert bot.send_text.call_count == 2
    assert "לא תואם" in bot.send_text.call_args.args[1]
    assert await episode_state() == (episode, 2, 1)
    assert await links.get_active_for_child(child_id) is None
    assert await apply_state(13, "pairing_required", "logged_out:401") is False
    assert await episode_state() == (episode, 2, 1)

    assert await apply_state(14, "connected", "open") is False
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE guardian_child_links SET status='revoked' WHERE guardian_user_id=:guardian"
            ),
            {"guardian": guardian_id},
        )
        await session.commit()
    provisioner.get_status.return_value = ConnectionStatusSnapshot(
        status=ConnectionStatus.CONNECTED, phone_number=child_phone
    )
    onboarding._pipeline_events = PostgresPipelineEventRepository(session_factory)
    await onboarding.handle_connection_established(child_id, child_phone)
    assert await episode_state() == (None, 0, 1)
    async with session_factory() as session:
        logged = (
            await session.execute(
                text(
                    "SELECT event_name, metadata FROM pipeline_events WHERE pipeline='guard_reconnect' AND event_name='reconnect.verified'"
                )
            )
        ).all()
    assert len(logged) == 2
    assert all("phone" not in str(item.metadata) for item in logged)
    assert await links.get_active_for_child(child_id) is not None
    assert bot.send_text.call_count == 3
    assert bot.send_text.call_args.args[0] == guardian2_phone
    assert await apply_state(15, "pairing_required", "logged_out:401") is True
    new_episode, open_count, action_count = await episode_state()
    assert new_episode is not None and new_episode != episode
    assert (open_count, action_count) == (1, 1)
    assert await apply_state(8, "connected", "open") is False
    assert await episode_state() == (new_episode, 1, 1)
    async with session_factory() as session:
        status, version = (
            await session.execute(
                text(
                    "SELECT connection_status, baileys_state_version FROM whatsapp_connections WHERE id=:id"
                ),
                {"id": connection_id},
            )
        ).one()
    assert (status, version) == ("pairing_required", 15)


async def test_initial_verified_child_pairing_records_authenticated_boundary(
    session_factory, clean_db
):
    users = PostgresUserRepository(session_factory)
    guardian = await users.create_user("+972546610650", onboarding_status="active")
    child_phone = "+972546610651"
    child = await users.create_user(child_phone, onboarding_status="active")
    links = PostgresGuardianChildLinkRepository(session_factory)
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    await links.upsert_pending(guardian_user_id=guardian, child_user_id=child, now=now)
    await links.authorize_guardian(
        guardian_user_id=guardian, child_user_id=child, now=now
    )
    connection_id = str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text("""INSERT INTO whatsapp_connections(
                id, user_id, provider, provider_connection_id, credentials,
                webhook_token_hash, connection_status
            ) VALUES (:id, :child, 'baileys', :connector, :credentials, :hash, 'connected')"""),
            {
                "id": connection_id,
                "child": child,
                "connector": str(uuid.uuid4()),
                "credentials": b"",
                "hash": b"",
            },
        )
        await session.commit()
    bot, provisioner = AsyncMock(), AsyncMock()
    provisioner.get_status.return_value = ConnectionStatusSnapshot(
        status=ConnectionStatus.CONNECTED, phone_number=child_phone
    )
    service = OnboardingService(
        bot=bot,
        user_repo=users,
        connection_repo=PostgresWhatsAppConnectionRepository(session_factory),
        provisioner=provisioner,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        reconnect_requests=BaileysEventRepository(session_factory),
    )
    await service.handle_connection_established(child, child_phone)
    assert await links.get_active_for_child(child) is not None
    async with session_factory() as session:
        last_verified, episode = (
            await session.execute(
                text("""SELECT last_authenticated_at, auth_loss_episode_key
                    FROM whatsapp_connections WHERE id = :id"""),
                {"id": connection_id},
            )
        ).one()
    assert last_verified is not None and episode is None
    bot.send_text.assert_awaited_once()


async def test_message_event_claim_and_connection_resolution(session_factory, clean_db):
    await _create_connector_tables(session_factory)
    user_id = str(uuid.uuid4())
    connection_id = str(uuid.uuid4())
    connector_id = str(uuid.uuid4())
    event_id = f"message:{connector_id}:message:in"
    payload = {
        "schema_version": 1,
        "event_type": "message",
        "event_id": event_id,
        "provider": "baileys",
        "connection_id": connector_id,
        "chat_id": "15551234567@s.whatsapp.net",
        "is_group": False,
        "provider_message_id": "message",
        "direction": "inbound",
        "source": None,
        "timestamp": "2026-10-03T00:00:00Z",
        "kind": "text",
        "text": "hello",
    }
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO users(id, phone_number, onboarding_status) VALUES (:id, :phone, 'active')"
            ),
            {"id": user_id, "phone": "972500000002"},
        )
        await session.execute(
            text(
                """
                INSERT INTO whatsapp_connections(
                    id, user_id, provider, provider_connection_id, credentials,
                    webhook_token_hash, connection_status, provider_raw_status
                ) VALUES(:id, :user_id, 'baileys', :provider_id, :credentials, :hash, 'connected', 'open')
                """
            ),
            {
                "id": connection_id,
                "user_id": user_id,
                "provider_id": connector_id,
                "credentials": b"",
                "hash": b"",
            },
        )
        await session.execute(
            text(
                "INSERT INTO whatsapp_connector.connections(id, status) VALUES (:id, 'connected')"
            ),
            {"id": connector_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO whatsapp_connector.event_inbox(event_id, connection_id, event_type, payload)
                VALUES (:event_id, :connection_id, 'message', CAST(:payload AS jsonb))
                """
            ),
            {
                "event_id": event_id,
                "connection_id": connector_id,
                "payload": json.dumps(payload),
            },
        )
        await session.commit()

    repository = BaileysEventRepository(session_factory)
    claimed = await repository.claim_batch(
        "message-worker", batch_size=10, lease_seconds=60, event_type="message"
    )
    assert len(claimed) == 1
    envelope = claimed[0].event
    event = BaileysMessageEvent.from_payload(envelope.payload)
    assert await repository.resolve_message_user(event) == (user_id, connection_id)
    assert await repository.complete_claimed_event(claimed[0]) is True
    async with session_factory() as session:
        marked = (
            await session.execute(
                text(
                    "SELECT processed_at FROM whatsapp_connector.event_inbox WHERE event_id = :event_id"
                ),
                {"event_id": event_id},
            )
        ).scalar_one_or_none()
    assert marked is not None
    # A stale re-complete (claim already consumed) must not re-mark or lie.
    assert await repository.complete_claimed_event(claimed[0]) is False


async def test_open_reconnect_request_upsert_is_idempotent(session_factory, clean_db):
    """The WAHA disconnect path's provider-neutral request creation: the
    same (guardian, child, episode) upsert returns the SAME request id,
    a different episode opens a new request, and a closed episode is
    never resurrected by a re-open with the same key."""
    child_id = str(uuid.uuid4())
    guardian_id = str(uuid.uuid4())
    connection_id = str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO users(id, phone_number, first_name, onboarding_status)"
                " VALUES (:id, :phone, 'Lalush', 'active')"
            ),
            {"id": child_id, "phone": "+972500000030"},
        )
        await session.execute(
            text(
                "INSERT INTO users(id, phone_number, onboarding_status)"
                " VALUES (:id, :phone, 'active')"
            ),
            {"id": guardian_id, "phone": "+972500000031"},
        )
        await session.execute(
            text(
                "INSERT INTO whatsapp_connections(id, user_id, provider,"
                " provider_connection_id, credentials, webhook_token_hash,"
                " connection_status) VALUES (:id, :user_id, 'waha',"
                " :provider_id, :credentials, :token, 'pairing_required')"
            ),
            {
                "id": connection_id,
                "user_id": child_id,
                "provider_id": "echo-test",
                "credentials": b"",
                "token": b"",
            },
        )
        await session.commit()
    repository = BaileysEventRepository(session_factory)

    first = await repository.open_reconnect_request(
        child_user_id=child_id,
        guardian_user_id=guardian_id,
        episode_key="waha-disconnect:1",
        connection_id=connection_id,
    )
    assert first is not None
    again = await repository.open_reconnect_request(
        child_user_id=child_id,
        guardian_user_id=guardian_id,
        episode_key="waha-disconnect:1",
        connection_id=connection_id,
    )
    assert again == first, "same episode must not fork requests"

    fresh = await repository.open_reconnect_request(
        child_user_id=child_id,
        guardian_user_id=guardian_id,
        episode_key="waha-disconnect:2",
        connection_id=connection_id,
    )
    assert fresh is not None and fresh != first

    await repository.close_open_reconnect_requests(child_id)
    async with session_factory() as session:
        status = (
            await session.execute(
                text("SELECT status FROM guard_reconnect_requests WHERE id = :id"),
                {"id": first},
            )
        ).scalar()
    assert status == "closed"


# ---------------------------------------------------------------------------
# Claim eligibility before LIMIT — regression tests for claim starvation.
# The inbox query must exclude terminally-failed and actively-claimed
# events BEFORE applying LIMIT, so a backlog of dead/in-flight events can
# never starve newer messages out of the batch window.
# ---------------------------------------------------------------------------


def _message_payload(event_id: str, connection_id: str) -> dict:
    return {
        "schema_version": 1,
        "event_type": "message",
        "event_id": event_id,
        "provider": "baileys",
        "connection_id": connection_id,
        "chat_id": "972501234567@s.whatsapp.net",
        "provider_message_id": event_id,
        "direction": "inbound",
        "source": None,
        "timestamp": "2026-12-20T09:00:00Z",
        "kind": "text",
        "text": "hello",
        "is_group": False,
    }


async def _insert_message_events(
    session_factory, connection_id: str, count: int, *, prefix: str
) -> list[str]:
    event_ids = [f"{prefix}-{i}" for i in range(count)]
    async with session_factory() as session:
        for event_id in event_ids:
            await session.execute(
                text(
                    "INSERT INTO whatsapp_connector.event_inbox"
                    " (event_id, connection_id, event_type, payload)"
                    " VALUES (:event_id, :connection_id, 'message',"
                    " CAST(:payload AS jsonb))"
                ),
                {
                    "event_id": event_id,
                    "connection_id": connection_id,
                    "payload": json.dumps(_message_payload(event_id, connection_id)),
                },
            )
        await session.commit()
    return event_ids


async def test_claim_batch_terminal_failures_do_not_starve_newer_events(
    session_factory, clean_db
) -> None:
    """55 terminally-failed events ahead of 5 valid ones: the LIMIT
    must apply to ELIGIBLE events only — the 5 valid ones are claimed
    (previously the first 50 dead events filled the window and the
    valid events starved forever)."""
    await _create_connector_tables(session_factory)
    repository = BaileysEventRepository(session_factory)
    dead = await _insert_message_events(
        session_factory, await _insert_connector(session_factory), 55, prefix="dead"
    )
    valid = await _insert_message_events(
        session_factory, await _insert_connector(session_factory), 5, prefix="live"
    )

    # Exhaust the dead events' attempt budget directly (the terminal
    # state the ledger itself produces after max_attempts claims).
    async with session_factory() as session:
        for event_id in dead:
            await session.execute(
                text(
                    "INSERT INTO baileys_connector_event_processing"
                    " (event_id, inbox_id, status, claimed_by, claimed_at,"
                    "  attempt_count, updated_at)"
                    " SELECT :event_id, e.id, 'failed', 'dead-worker', now(),"
                    " 10, now()"
                    "   FROM whatsapp_connector.event_inbox e"
                    "  WHERE e.event_id = :event_id"
                ),
                {"event_id": event_id},
            )
        await session.commit()

    claimed = await repository.claim_batch(
        "healthy-worker",
        batch_size=50,
        lease_seconds=60,
        max_attempts=10,
        event_type="message",
    )
    assert sorted(item.event.event_id for item in claimed) == sorted(valid)
    for item in claimed:
        assert isinstance(item.event.payload, dict)


async def test_claim_batch_active_claims_do_not_starve_newer_events(
    session_factory, clean_db
) -> None:
    """Events actively claimed by another worker (unexpired lease) are
    excluded from the candidate set BEFORE the LIMIT — a second worker
    still reaches the newer unclaimed events behind them."""
    await _create_connector_tables(session_factory)
    connector_id = await _insert_connector(session_factory)
    held = await _insert_message_events(session_factory, connector_id, 5, prefix="held")
    newer = await _insert_message_events(session_factory, connector_id, 5, prefix="new")
    repository = BaileysEventRepository(session_factory)
    first = await repository.claim_batch(
        "worker-a", batch_size=5, lease_seconds=60, event_type="message"
    )
    assert sorted(item.event.event_id for item in first) == sorted(held)

    second = await repository.claim_batch(
        "worker-b", batch_size=5, lease_seconds=60, event_type="message"
    )
    # Previously: the SELECT returned worker-a's 5 held events, the
    # atomic upsert refused them all, and the newer 5 starved.
    assert sorted(item.event.event_id for item in second) == sorted(newer)


async def test_claim_batch_expired_claims_remain_eligible(
    session_factory, clean_db
) -> None:
    """An expired claim lease keeps the event eligible — the crash
    safety net (a dead worker's claim is re-claimed idempotently)."""
    await _create_connector_tables(session_factory)
    connector_id = await _insert_connector(session_factory)
    event_ids = await _insert_message_events(
        session_factory, connector_id, 3, prefix="exp"
    )
    repository = BaileysEventRepository(session_factory)
    first = await repository.claim_batch(
        "worker-a", batch_size=10, lease_seconds=60, event_type="message"
    )
    assert len(first) == 3
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE baileys_connector_event_processing"
                " SET claimed_at = now() - interval '120 seconds'"
            )
        )
        await session.commit()
    second = await repository.claim_batch(
        "worker-b", batch_size=10, lease_seconds=60, event_type="message"
    )
    assert sorted(item.event.event_id for item in second) == sorted(event_ids)


async def test_terminal_failures_remain_visible_for_operational_review(
    session_factory, clean_db
) -> None:
    """Terminal failures are excluded from claiming but never hidden:
    the ledger rows keep their failed status, attempt counters and
    last errors; the transport rows stay unprocessed; the operational
    failure listing still surfaces them."""
    await _create_connector_tables(session_factory)
    connector_id = await _insert_connector(session_factory)
    dead = await _insert_message_events(session_factory, connector_id, 2, prefix="dead")
    await _insert_message_events(session_factory, connector_id, 1, prefix="live")
    repository = BaileysEventRepository(session_factory)
    async with session_factory() as session:
        for event_id in dead:
            await session.execute(
                text(
                    "INSERT INTO baileys_connector_event_processing"
                    " (event_id, inbox_id, status, claimed_by, claimed_at,"
                    "  attempt_count, last_error, updated_at)"
                    " SELECT :event_id, e.id, 'failed', 'dead-worker', now(),"
                    " 10, 'sender_identity_invalid', now()"
                    "   FROM whatsapp_connector.event_inbox e"
                    "  WHERE e.event_id = :event_id"
                ),
                {"event_id": event_id},
            )
        await session.commit()

    claimed = await repository.claim_batch(
        "worker", batch_size=10, lease_seconds=60, max_attempts=10, event_type="message"
    )
    assert [item.event.event_id for item in claimed] == ["live-0"]

    failures = await repository.recent_processing_failures(limit=10)
    assert [row["event_id"] for row in failures] == sorted(dead, reverse=True)
    for row in failures:
        assert row["status"] == "failed"
        assert row["attempt_count"] == 10
        assert row["last_error"] == "sender_identity_invalid"
    async with session_factory() as session:
        processed = {
            row[0]: row[1]
            for row in (
                await session.execute(
                    text(
                        "SELECT event_id, processed_at IS NOT NULL"
                        " FROM whatsapp_connector.event_inbox"
                    )
                )
            ).fetchall()
        }
    assert processed["dead-0"] is False and processed["dead-1"] is False
    assert processed["live-0"] is False  # claimed but not yet completed


async def _insert_connector(session_factory) -> str:
    """A connector connection row for message-event fixtures."""
    connector_id = str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO whatsapp_connector.connections(id, status,"
                " raw_status) VALUES (:id, 'connected', 'open')"
            ),
            {"id": connector_id},
        )
        await session.commit()
    return connector_id
