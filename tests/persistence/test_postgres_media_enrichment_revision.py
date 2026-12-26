"""Postgres integration tests for the revision-aware enrichment fence.

Covers the review finding (2026-12-26): an edited media caption or a
replaced URL must never serve its stale enrichment. The
``message_enrichments.source_edited_at`` column (migration 0100) is
the fence — exercised here through the REAL repository against a
migrated Postgres: a completed row records the revision it was
produced from, a claim against a different revision reclaims the row
fresh (attempts reset, stale text cleared), and a matching revision
keeps the completed row unclaimable (the cache hit).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.media_enrichment import EnrichmentKind, EnrichmentStatus
from echo_v2.persistence.media_enrichment import (
    PostgresMessageEnrichmentRepository,
)
from echo_v2.persistence.postgres_chat import PostgresMessageRepository
from echo_v2.ports.whatsapp import MessageDirection
from tests.persistence.conftest import insert_user

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
VERSION = "media-summary-test"


async def _seed_message(session_factory) -> tuple[str, str]:
    from sqlalchemy import text

    user_id = await insert_user(session_factory)
    async with session_factory() as session:
        conn_id = (
            await session.execute(
                text(
                    "INSERT INTO whatsapp_connections"
                    " (user_id, provider, provider_connection_id, credentials,"
                    "  webhook_token_hash, connection_status)"
                    " VALUES (:u, 'waha', :pid, 'x'::bytea, 'h'::bytea,"
                    " 'connected') RETURNING id"
                ),
                {"u": user_id, "pid": str(uuid.uuid4())},
            )
        ).scalar_one()
        await session.commit()
    messages = PostgresMessageRepository(session_factory)
    message = Message(
        id=str(uuid.uuid4()),
        user_id=user_id,
        connection_id=str(conn_id),
        chat_id="chat@c.us",
        provider_message_id="provider-edit-1",
        direction=MessageDirection.INBOUND,
        sender_id="peer",
        timestamp=NOW,
        message_type="video",
        text="original caption",
    )
    await messages.save(message)
    return str(message.id), user_id


async def test_completed_enrichment_is_fenced_by_revision(
    session_factory, clean_db
) -> None:
    message_id, _ = await _seed_message(session_factory)
    repo = PostgresMessageEnrichmentRepository(session_factory)
    edit_time = NOW + timedelta(minutes=5)

    # 1. Produced from the never-edited message: source_edited_at NULL.
    claim = await repo.claim(
        message_id=message_id,
        enrichment_version=VERSION,
        owner="owner-1",
        lease_seconds=60,
        now=NOW,
        current_edited_at=None,
    )
    assert claim is not None and claim.lease_owner == "owner-1"
    assert await repo.complete(
        message_id=message_id,
        enrichment_version=VERSION,
        owner="owner-1",
        kind=EnrichmentKind.MEDIA_SUMMARY,
        text="original caption | summary",
        model="test",
        now=NOW,
        source_edited_at=None,
    )
    completed = await repo.get(message_id=message_id, enrichment_version=VERSION)
    assert completed is not None
    assert completed.status is EnrichmentStatus.COMPLETED
    assert completed.source_edited_at is None

    # 2. A claim for the EDITED revision reclaims the stale row fresh:
    #    attempts reset, the stale text cleared.
    reclaimed = await repo.claim(
        message_id=message_id,
        enrichment_version=VERSION,
        owner="owner-2",
        lease_seconds=60,
        now=NOW,
        current_edited_at=edit_time,
    )
    assert reclaimed is not None
    assert reclaimed.lease_owner == "owner-2"
    assert reclaimed.attempts == 1, "a stale row is reclaimed with a fresh budget"
    assert reclaimed.text is None, "the stale content artifact is cleared"

    # 3. The re-production completes with the NEW revision.
    assert await repo.complete(
        message_id=message_id,
        enrichment_version=VERSION,
        owner="owner-2",
        kind=EnrichmentKind.MEDIA_SUMMARY,
        text="edited caption | summary",
        model="test",
        now=NOW,
        source_edited_at=edit_time,
    )
    fenced = await repo.get(message_id=message_id, enrichment_version=VERSION)
    assert fenced is not None
    assert fenced.status is EnrichmentStatus.COMPLETED
    assert fenced.source_edited_at == edit_time

    # 4. A claim for the SAME revision does not take the row (the
    #    cache hit): the completed row is returned untouched — not
    #    leased to the new owner, text and status intact.
    cache = await repo.claim(
        message_id=message_id,
        enrichment_version=VERSION,
        owner="owner-3",
        lease_seconds=60,
        now=NOW,
        current_edited_at=edit_time,
    )
    assert cache is not None
    assert cache.lease_owner != "owner-3", (
        "a matching-revision completed row is not claimable"
    )
    assert cache.status is EnrichmentStatus.COMPLETED
    assert cache.text == "edited caption | summary"


async def test_backed_off_stale_row_is_still_reclaimed(
    session_factory, clean_db
) -> None:
    """A stale row inside its retry backoff is still reclaimed fresh —
    the backoff belongs to the OLD content's production, not to the
    edited message."""
    message_id, _ = await _seed_message(session_factory)
    repo = PostgresMessageEnrichmentRepository(session_factory)
    edit_time = NOW + timedelta(minutes=5)

    claim = await repo.claim(
        message_id=message_id,
        enrichment_version=VERSION,
        owner="owner-1",
        lease_seconds=60,
        now=NOW,
        current_edited_at=None,
    )
    assert claim is not None
    # A failed, backed-off row for the old revision.
    assert await repo.fail(
        message_id=message_id,
        enrichment_version=VERSION,
        owner="owner-1",
        error="provider unavailable",
        next_retry_at=NOW + timedelta(hours=1),
        terminal=False,
        now=NOW,
    )
    # The edited message reclaims it immediately despite the backoff.
    reclaimed = await repo.claim(
        message_id=message_id,
        enrichment_version=VERSION,
        owner="owner-2",
        lease_seconds=60,
        now=NOW,
        current_edited_at=edit_time,
    )
    assert reclaimed is not None
    assert reclaimed.lease_owner == "owner-2"
    assert reclaimed.attempts == 1
