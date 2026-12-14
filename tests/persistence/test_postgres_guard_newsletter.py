"""Postgres-backed tests for the Newsletter Guard assessment table and commit."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload
from echo_v2.domain.guard_newsletter import NewsletterAssessment, NewsletterCategory
from echo_v2.persistence.postgres_chat import PostgresMessageRepository
from echo_v2.persistence.postgres_guard_simple import (
    PostgresGuardSimpleAssessmentRepository,
)
from echo_v2.ports.whatsapp import MessageDirection
from tests.persistence.conftest import insert_user

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 13, 10, tzinfo=timezone.utc)
CHANNEL = "channel@newsletter"


async def _connection(session_factory, user_id: str) -> str:
    async with session_factory() as session:
        result = await session.execute(
            text(
                "INSERT INTO whatsapp_connections "
                "(user_id, provider, provider_connection_id, credentials, "
                "webhook_token_hash, connection_status) "
                "VALUES (:uid, 'baileys', :pid, :creds, :hash, 'connected') RETURNING id"
            ),
            {"uid": user_id, "pid": str(uuid.uuid4()), "creds": b"x", "hash": b"x"},
        )
        value = str(result.scalar_one())
        await session.commit()
        return value


async def _arm_chat_state(
    session_factory, child: str, connection_id: str, *, activity_version: int = 1
) -> None:
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                "connection_id, pending_since, next_analysis_at, is_group) "
                "VALUES (:child, :chat, :version, :at, :connection, :at, :at, false)"
            ),
            {
                "child": child,
                "chat": CHANNEL,
                "version": activity_version,
                "connection": connection_id,
                "at": NOW,
            },
        )
        await session.commit()


MSG_ID = "11111111-1111-4111-8111-111111111111"
MSG_IDS = [f"11111111-1111-4111-8111-11111111111{index}" for index in range(3)]


def newsletter_assessment(
    child: str,
    connection_id: str,
    *,
    parent_should_know: bool | None,
    created_at: datetime = NOW,
    input_content_hash: str = "hash-1",
) -> NewsletterAssessment:
    return NewsletterAssessment(
        child_user_id=child,
        connection_id=connection_id,
        chat_id=CHANNEL,
        chat_type="channel",
        chat_name="ערוץ הכדורגל",
        timezone="Asia/Jerusalem",
        window_start=NOW.replace(hour=0),
        window_end=NOW,
        parent_should_know=parent_should_know,
        summary="הערוץ פרסם תוכן שדורש תשומת לב",
        reason="reason",
        evidence_message_ids=(MSG_ID,) if parent_should_know else (),
        input_message_ids=(MSG_ID,),
        input_content_hash=input_content_hash,
        model="gpt-6-luna",
        prompt_version="newsletter-v1",
        analyzer_version="2026-12-13.2",
        created_at=created_at,
    )


def judge_job() -> GuardJudgeJobPayload:
    return GuardJudgeJobPayload(
        guard_type="newsletter",
        serialized_input='{"context": {"chat_type": "channel"}, "messages": []}',
        analyzer_output={"parent_should_know": True},
        analyzer_model="gpt-6-luna",
        analyzer_prompt_version="newsletter-v1",
        analyzer_version="2026-12-13.2",
        analyzer_policy="policy",
        context_hash="hash",
        judge_prompt_version="guard-newsletter-judge-v1",
        judge_model="gpt-6-luna",
        judge_provider="openai",
    )


async def test_newsletter_table_accepts_channel_rows_and_cascades(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610691")
    connection_id = await _connection(session_factory, child)
    await _arm_chat_state(session_factory, child, connection_id)
    messages = PostgresMessageRepository(session_factory)
    await messages.save(
        Message(
            id=MSG_ID,
            user_id=child,
            connection_id=connection_id,
            chat_id=CHANNEL,
            provider_message_id="p1",
            direction=MessageDirection.INBOUND,
            sender_id=CHANNEL,
            timestamp=NOW,
            text="channel post",
        )
    )
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)

    outcome = await repository.commit_newsletter_outcome(
        child_user_id=child,
        chat_id=CHANNEL,
        assessment=newsletter_assessment(child, connection_id, parent_should_know=True),
        processed_message_ids=[MSG_ID],
        analyzed_at=NOW,
        judge_job=judge_job(),
        parent_should_know=True,
    )
    assert outcome.status == "committed"
    assert outcome.newsletter_assessment_id

    stored = await repository.get_newsletter(outcome.newsletter_assessment_id or "")
    assert stored is not None
    assert stored.chat_type == "channel"
    assert stored.parent_should_know is True
    assert stored.chat_name == "ערוץ הכדורגל"
    assert stored.prompt_version == "newsletter-v1"

    # Judge job enqueued in the same transaction, guard_type newsletter.
    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT guard_type, status FROM guard_judge_evaluations "
                    "WHERE assessment_id = :id"
                ),
                {"id": outcome.newsletter_assessment_id},
            )
        ).first()
    assert row is not None
    assert row[0] == "newsletter"
    assert row[1] == "pending"

    # Account deletion cascades (remove_user_cleanly relies on FK CASCADE).
    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM users WHERE id = :child"), {"child": child}
        )
        await session.commit()
    assert (
        await repository.get_newsletter(outcome.newsletter_assessment_id or "") is None
    )


async def test_newsletter_chat_type_check_rejects_non_channel(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610700")
    connection_id = await _connection(session_factory, child)
    await _arm_chat_state(session_factory, child, connection_id)
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)
    assessment = newsletter_assessment(child, connection_id, parent_should_know=False)
    from dataclasses import replace

    with pytest.raises(Exception, match="guard_newsletter_assessments_chat_type_check"):
        await repository.commit_newsletter_outcome(
            child_user_id=child,
            chat_id=CHANNEL,
            assessment=replace(assessment, chat_type="private"),
            processed_message_ids=[MSG_ID],
            analyzed_at=NOW,
        )


async def test_newsletter_commit_advances_checkpoint_and_drains(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610701")
    connection_id = await _connection(session_factory, child)
    messages = PostgresMessageRepository(session_factory)
    for index in range(3):
        await messages.save(
            Message(
                id=MSG_IDS[index],
                user_id=child,
                connection_id=connection_id,
                chat_id=CHANNEL,
                provider_message_id=f"p{index}",
                direction=MessageDirection.INBOUND,
                sender_id=CHANNEL,
                timestamp=NOW - timedelta(minutes=3 - index),
                text=f"post {index}",
            )
        )
    await _arm_chat_state(session_factory, child, connection_id, activity_version=3)
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)

    outcome = await repository.commit_newsletter_outcome(
        child_user_id=child,
        chat_id=CHANNEL,
        assessment=newsletter_assessment(
            child, connection_id, parent_should_know=False
        ),
        processed_message_ids=[MSG_IDS[0]],
        analyzed_at=NOW,
    )
    assert outcome.status == "committed"
    assert outcome.checkpoint_status == "scheduled"  # backlog remains
    assert outcome.remaining_pending == 2

    outcome2 = await repository.commit_newsletter_outcome(
        child_user_id=child,
        chat_id=CHANNEL,
        assessment=newsletter_assessment(
            child, connection_id, parent_should_know=False, input_content_hash="hash-2"
        ),
        processed_message_ids=[MSG_IDS[1], MSG_IDS[2]],
        analyzed_at=NOW,
    )
    assert outcome2.status == "committed"
    assert outcome2.checkpoint_status == "drained"
    assert outcome2.remaining_pending == 0


async def test_newsletter_media_deferral_is_idempotent(
    session_factory, clean_db
) -> None:
    """Unchanged retry input (same window ids + hash) inserts no new row."""
    child = await insert_user(session_factory, "+972546610702")
    connection_id = await _connection(session_factory, child)
    await _arm_chat_state(session_factory, child, connection_id)
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)
    assessment = newsletter_assessment(
        child,
        connection_id,
        parent_should_know=None,
        input_content_hash="retry-hash",
    )
    from dataclasses import replace

    deferred = replace(
        assessment,
        diagnostics={
            "retryable_media_evidence": True,
            "next_media_retry_at": (NOW + timedelta(minutes=5)).isoformat(),
        },
    )
    first = await repository.commit_newsletter_outcome(
        child_user_id=child,
        chat_id=CHANNEL,
        assessment=deferred,
        processed_message_ids=[MSG_ID],
        analyzed_at=NOW,
    )
    assert first.status == "deferred"
    second = await repository.commit_newsletter_outcome(
        child_user_id=child,
        chat_id=CHANNEL,
        assessment=deferred,
        processed_message_ids=[MSG_ID],
        analyzed_at=NOW,
    )
    assert second.status == "deferred"
    assert second.newsletter_assessment_id == first.newsletter_assessment_id
    async with session_factory() as session:
        count = (
            await session.execute(
                text(
                    "SELECT count(*) FROM guard_newsletter_assessments "
                    "WHERE child_user_id = :child"
                ),
                {"child": child},
            )
        ).scalar_one()
    assert count == 1


async def test_newsletter_category_round_trip_and_check_constraint(
    session_factory, clean_db
) -> None:
    """The nullable category persists on positive newsletter assessments; the
    check constraint rejects values outside the newsletter enum."""
    from dataclasses import replace as _replace

    child = await insert_user(session_factory, "+972546610702")
    connection_id = await _connection(session_factory, child)
    await _arm_chat_state(session_factory, child, connection_id)
    messages = PostgresMessageRepository(session_factory)
    await messages.save(
        Message(
            id=MSG_ID,
            user_id=child,
            connection_id=connection_id,
            chat_id=CHANNEL,
            provider_message_id="p1",
            direction=MessageDirection.INBOUND,
            sender_id=CHANNEL,
            timestamp=NOW,
            text="channel post",
        )
    )
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)

    outcome = await repository.commit_newsletter_outcome(
        child_user_id=child,
        chat_id=CHANNEL,
        assessment=_replace(
            newsletter_assessment(child, connection_id, parent_should_know=True),
            category=NewsletterCategory.DRUG_SOLICITATION,
        ),
        processed_message_ids=[MSG_ID],
        analyzed_at=NOW,
    )
    assert outcome.status == "committed"
    stored = await repository.get_newsletter(outcome.newsletter_assessment_id or "")
    assert stored is not None
    assert stored.category is not None
    assert stored.category.value == "drug_solicitation"

    negative_outcome = await repository.commit_newsletter_outcome(
        child_user_id=child,
        chat_id=CHANNEL,
        assessment=newsletter_assessment(
            child,
            connection_id,
            parent_should_know=False,
            input_content_hash="hash-negative",
        ),
        processed_message_ids=[],
        analyzed_at=NOW,
    )
    negative = await repository.get_newsletter(
        negative_outcome.newsletter_assessment_id or ""
    )
    assert negative is not None and negative.category is None

    # The check constraint admits only the reviewed Newsletter categories
    # (the domain enum prevents this in code; the DB is the backstop).
    from echo_v2.persistence.orm import GuardNewsletterAssessmentRow

    async with session_factory() as session:
        session.add(
            GuardNewsletterAssessmentRow(
                child_user_id=child,
                connection_id=connection_id,
                chat_id=CHANNEL,
                chat_type="channel",
                chat_name="ערוץ הכדורגל",
                timezone="Asia/Jerusalem",
                window_start=NOW.replace(hour=0),
                window_end=NOW,
                parent_should_know=True,
                category="bullying",
                summary="summary",
                reason="reason",
                evidence_message_ids=[MSG_ID],
                input_message_ids=[MSG_ID],
                model="test",
                prompt_version="newsletter-test",
                analyzer_version="newsletter-test",
            )
        )
        with pytest.raises(
            Exception, match="guard_newsletter_assessments_category_check"
        ):
            await session.commit()
