"""Postgres persistence tests for the Newsletter V2 (per-post) pipeline.

Covers the three new tables (migrations 0095/0096), their repositories,
the atomic ``commit_newsletter_v2_outcome`` window commit, and the
cross-child shared-cache isolation invariants (no child data in shared
records; version-based invalidation; TTL expiry).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from echo_v2.domain.guard_newsletter import NewsletterAssessment
from echo_v2.domain.newsletter_v2 import (
    NewsletterExtractedContent,
    NewsletterLinkRecord,
    NewsletterLinkStatus,
    NewsletterMediaEvidence,
    NewsletterPostAssessment,
    NewsletterPostState,
    NewsletterSharedLinkRecord,
)
from echo_v2.persistence.newsletter_v2 import (
    DEFAULT_SHARED_LINK_FAILURE_TTL,
    DEFAULT_SHARED_LINK_SUCCESS_TTL,
)
from echo_v2.persistence.postgres_guard_simple import (
    PostgresGuardSimpleAssessmentRepository,
)
from echo_v2.persistence.postgres_newsletter_v2 import (
    PostgresNewsletterLinkRepository,
    PostgresNewsletterPostRepository,
    PostgresNewsletterSharedLinkCache,
)
from tests.persistence.conftest import insert_user

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
CHANNEL = "123456789@newsletter"


async def _child_and_connection(session_factory) -> tuple[str, str]:
    child = await insert_user(session_factory, "+972546610654")
    async with session_factory() as session:
        result = await session.execute(
            text(
                "INSERT INTO whatsapp_connections "
                "(user_id, provider, provider_connection_id, credentials, "
                "webhook_token_hash, connection_status) "
                "VALUES (:uid, 'baileys', :pid, :creds, :hash, 'connected') "
                "RETURNING id"
            ),
            {
                "uid": child,
                "pid": str(uuid.uuid4()),
                "creds": b"x",
                "hash": b"x",
            },
        )
        connection_id = str(result.scalar_one())
        await session.commit()
    return child, connection_id


def _link(child: str, message_id: str, index: int = 1, **kwargs):
    base = {
        "child_user_id": child,
        "chat_id": CHANNEL,
        "message_id": message_id,
        "link_index": index,
        "url": f"https://example.com/{message_id}/{index}",
        "status": NewsletterLinkStatus.PENDING,
    }
    base.update(kwargs)
    return NewsletterLinkRecord(**base)


def _post(child: str, connection_id: str, message_id: str, **kwargs):
    base = {
        "child_user_id": child,
        "chat_id": CHANNEL,
        "connection_id": connection_id,
        "message_id": message_id,
        "post_state": NewsletterPostState.FULLY_ASSESSED,
        "parent_should_know": False,
        "harm_categories": ("scam",),
        "severity": "none",
        "reasoning": "benign",
        "evidence_refs": ("M1",),
        "evidence_message_ids": (message_id,),
        "evidence_status": "sufficient",
        "analyzer_version": "2026-12-24.1",
        "prompt_version": "newsletter-v2-single-v0.3.1",
        "model": "gpt-6-luna",
    }
    base.update(kwargs)
    return NewsletterPostAssessment(**base)


async def test_link_repository_roundtrip_and_retry_state(session_factory, clean_db):
    child, _connection = await _child_and_connection(session_factory)
    repo = PostgresNewsletterLinkRepository(session_factory)
    await repo.upsert_links(
        [
            _link(
                child,
                "m1",
                status=NewsletterLinkStatus.AWAITING_RETRY,
                attempts=2,
                next_retry_at=NOW + timedelta(minutes=10),
                error_code="fetch_failed",
            ),
            _link(
                child,
                "m1",
                index=2,
                status=NewsletterLinkStatus.FETCHED,
                content_kind="webpage",
                extracted=NewsletterExtractedContent(title="T", text="body"),
                media_evidence=(
                    NewsletterMediaEvidence(
                        kind="image_description", status="available", text="img"
                    ),
                ),
            ),
        ]
    )
    stored = await repo.list_for_messages(
        child_user_id=child, chat_id=CHANNEL, message_ids=["m1"]
    )
    assert [record.link_index for record in stored] == [1, 2]
    first, second = stored
    assert first.status is NewsletterLinkStatus.AWAITING_RETRY
    assert first.attempts == 2
    assert first.next_retry_at == NOW + timedelta(minutes=10)
    assert second.status is NewsletterLinkStatus.FETCHED
    assert second.extracted.title == "T"
    assert second.media_evidence[0].text == "img"
    # Update in place: the retry ladder advances on the same row.
    await repo.upsert_links(
        [
            _link(
                child,
                "m1",
                status=NewsletterLinkStatus.INACCESSIBLE,
                attempts=5,
                error_code="fetch_failed",
            )
        ]
    )
    stored = await repo.list_for_messages(
        child_user_id=child, chat_id=CHANNEL, message_ids=["m1"]
    )
    assert stored[0].status is NewsletterLinkStatus.INACCESSIBLE
    assert stored[0].attempts == 5
    assert stored[0].next_retry_at is None


async def test_post_repository_roundtrip(session_factory, clean_db):
    child, connection = await _child_and_connection(session_factory)
    repo = PostgresNewsletterPostRepository(session_factory)
    await repo.upsert_posts(
        [
            _post(
                child,
                connection,
                "m1",
                post_state=NewsletterPostState.AWAITING_EVIDENCE,
                parent_should_know=None,
                evidence_status="pending",
                missing_evidence_refs=("M1:L1",),
                retry_recommended=True,
                next_retry_at=NOW + timedelta(minutes=15),
                attempts=1,
            )
        ]
    )
    stored = await repo.list_for_messages(
        child_user_id=child, chat_id=CHANNEL, message_ids=["m1"]
    )
    [row] = stored
    assert row.post_state is NewsletterPostState.AWAITING_EVIDENCE
    assert row.missing_evidence_refs == ("M1:L1",)
    assert row.next_retry_at == NOW + timedelta(minutes=15)
    assert row.harm_categories == ("scam",)
    # One post's result never touches another post's row.
    await repo.upsert_posts([_post(child, connection, "m2", parent_should_know=True)])
    stored = await repo.list_for_messages(
        child_user_id=child, chat_id=CHANNEL, message_ids=["m1", "m2"]
    )
    by_id = {row.message_id: row for row in stored}
    assert by_id["m1"].parent_should_know is None
    assert by_id["m2"].parent_should_know is True


async def test_shared_cache_ttl_versioning_and_isolation(session_factory, clean_db):
    """Cross-user leakage tests for the shared link cache."""
    cache = PostgresNewsletterSharedLinkCache(session_factory)
    fingerprint = "a" * 64
    await cache.put(
        NewsletterSharedLinkRecord(
            url_fingerprint=fingerprint,
            inspection_version="2026-12-24.1",
            success=True,
            content_kind="webpage",
            destination_domain="example.com",
            resolved_url="https://example.com/x",
            extracted=NewsletterExtractedContent(title="T", text="body"),
            media_evidence=(
                NewsletterMediaEvidence(
                    kind="image_description", status="available", text="img"
                ),
            ),
            fetched_at=NOW,
        )
    )
    cached = await cache.get(
        url_fingerprint=fingerprint, inspection_version="2026-12-24.1", now=NOW
    )
    assert cached is not None
    assert cached.extracted.title == "T"
    assert cached.media_evidence[0].text == "img"
    # Success TTL: 7 days by default.
    assert cached.expires_at == NOW + DEFAULT_SHARED_LINK_SUCCESS_TTL
    assert (
        await cache.get(
            url_fingerprint=fingerprint,
            inspection_version="2026-12-24.1",
            now=NOW + DEFAULT_SHARED_LINK_SUCCESS_TTL + timedelta(seconds=1),
        )
        is None
    )  # expired -> miss, refreshed on next write
    # Version-based invalidation: a different version never sees it.
    assert (
        await cache.get(
            url_fingerprint=fingerprint, inspection_version="2027-01-01.1", now=NOW
        )
        is None
    )
    # Failure TTL: 24 hours by default.
    await cache.put(
        NewsletterSharedLinkRecord(
            url_fingerprint="b" * 64,
            inspection_version="2026-12-24.1",
            success=False,
            error_code="fetch_failed",
            fetched_at=NOW,
        )
    )
    failed = await cache.get(
        url_fingerprint="b" * 64, inspection_version="2026-12-24.1", now=NOW
    )
    assert failed is not None and failed.success is False
    assert failed.expires_at == NOW + DEFAULT_SHARED_LINK_FAILURE_TTL
    # Housekeeping: expired rows can be purged.
    await cache.put(
        NewsletterSharedLinkRecord(
            url_fingerprint="c" * 64,
            inspection_version="2026-12-24.1",
            success=True,
            fetched_at=NOW - timedelta(days=30),
            expires_at=NOW - timedelta(days=1),
        )
    )
    assert await cache.purge_expired(now=NOW) >= 1
    assert (
        await cache.get(
            url_fingerprint="c" * 64, inspection_version="2026-12-24.1", now=NOW
        )
        is None
    )


async def test_shared_cache_table_carries_no_child_columns(session_factory, clean_db):
    """The shared cache schema itself cannot hold child data: no child,
    chat or message columns exist on the table."""
    async with session_factory() as session:
        columns = {
            row[0]
            for row in (
                await session.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'newsletter_shared_link_cache'"
                    )
                )
            ).all()
        }
    for forbidden in ("child_user_id", "chat_id", "message_id", "user_id"):
        assert forbidden not in columns, forbidden


async def test_commit_newsletter_v2_outcome_atomic_window(session_factory, clean_db):
    """The V2 window commit: per-post rows + window assessment + judge
    outbox + checkpoint (completed posts only) + awaiting reschedule,
    all in one transaction."""
    from echo_v2.persistence.postgres_guard import PostgresGuardChatStateRepository

    child, connection = await _child_and_connection(session_factory)
    # Real messages so the checkpoint can mark them processed.
    from echo_v2.domain.chat import Message
    from echo_v2.persistence.postgres_chat import PostgresMessageRepository
    from echo_v2.ports.whatsapp import MessageDirection

    messages = PostgresMessageRepository(session_factory)
    message_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    for index, message_id in enumerate(message_ids):
        await messages.save(
            Message(
                id=message_id,
                user_id=child,
                connection_id=connection,
                chat_id=CHANNEL,
                provider_message_id=f"provider-{message_id}",
                direction=MessageDirection.INBOUND,
                sender_id=CHANNEL,
                timestamp=NOW + timedelta(minutes=index),
                text=f"post {message_id}",
            )
        )
    states = PostgresGuardChatStateRepository(session_factory)
    await states.upsert_on_message(
        child_user_id=child,
        chat_id=CHANNEL,
        observed_at=NOW,
        next_analysis_at=NOW,
        pending_since=NOW,
    )
    repo = PostgresGuardSimpleAssessmentRepository(session_factory)
    assessment = NewsletterAssessment(
        parent_should_know=True,
        summary="הערוץ פרסם פוסט אחד שתוכנו מדאיג (הונאה). מומלץ להעביר לבדיקה.",
        evidence_message_ids=("m1",),
        reason="m1: scam",
        child_user_id=child,
        connection_id=connection,
        chat_id=CHANNEL,
        chat_type="channel",
        created_at=NOW,
        first_detected_at=NOW,
        model="gpt-6-luna",
        prompt_version="newsletter-v2-single-v0.3.1",
        analyzer_version="2026-12-24.1",
        window_start=NOW,
        window_end=NOW + timedelta(minutes=1),
        timezone="Asia/Jerusalem",
    )
    awaiting_retry = NOW + timedelta(minutes=20)
    outcome = await repo.commit_newsletter_v2_outcome(
        child_user_id=child,
        chat_id=CHANNEL,
        assessment=assessment,
        post_assessments=[
            _post(child, connection, message_ids[0], parent_should_know=True),
            _post(
                child,
                connection,
                message_ids[1],
                post_state=NewsletterPostState.AWAITING_EVIDENCE,
                parent_should_know=None,
                evidence_status="pending",
                next_retry_at=awaiting_retry,
                attempts=1,
            ),
        ],
        processed_message_ids=[message_ids[0]],
        awaiting_retry_at=awaiting_retry,
        analyzed_at=NOW,
        parent_should_know=True,
    )
    assert outcome.status == "committed"
    assert outcome.newsletter_assessment_id is not None
    # The completed post's message is processed; the awaiting one is not.
    remaining = await messages.list_pending_for_guard(
        user_id=child, chat_id=CHANNEL, limit=10
    )
    assert [message.id for message in remaining] == [message_ids[1]]
    # The chat reschedules to the awaiting retry.
    state = await states.get(child, CHANNEL)
    assert state.next_analysis_at == awaiting_retry
    assert state.next_analysis_reason == "awaiting_evidence_retry"
    # Both per-post rows persisted with independent states.
    post_repo = PostgresNewsletterPostRepository(session_factory)
    stored = await post_repo.list_for_messages(
        child_user_id=child, chat_id=CHANNEL, message_ids=message_ids
    )
    by_id = {row.message_id: row for row in stored}
    assert by_id[message_ids[0]].post_state is NewsletterPostState.FULLY_ASSESSED
    assert by_id[message_ids[1]].post_state is NewsletterPostState.AWAITING_EVIDENCE
    # The window assessment row landed.
    fetched = await repo.get_newsletter(outcome.newsletter_assessment_id)
    assert fetched is not None and fetched.parent_should_know is True
