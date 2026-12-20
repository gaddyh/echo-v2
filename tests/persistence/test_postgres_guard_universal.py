"""Postgres-backed tests for the Universal Analyzer commit path (§11.F).

Verifies the atomic-commit, checkpoint, dedup and reconstruction
invariants for Universal-mode batches: both mapped assessments (including
private-chat Exposure), their judge jobs and the processing checkpoint
commit in ONE transaction; a failure anywhere rolls back everything; an
identical retry inserts no new rows; the stored input hash is the exact
Universal model input.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload
from echo_v2.persistence.postgres_chat import PostgresMessageRepository
from echo_v2.persistence.postgres_guard_simple import (
    PostgresGuardSimpleAssessmentRepository,
)
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_universal_adapter import (
    adapt_universal_decision,
    universal_input_hash,
)
from echo_v2.services.guard_universal_analyzer import (
    UNIVERSAL_GUARD_PROMPT_SHA256,
    UNIVERSAL_GUARD_SCHEMA_SHA256,
    AnalyzerReviewRequired,
    UniversalGuardOutput,
    universal_guard_prompt_for,
)
from echo_v2.services.guard_universal_payload import build_universal_input
from echo_v2.services.guard_universal_processor import GuardUniversalProcessor
from tests.persistence.conftest import insert_user

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 10, 16, 10, tzinfo=timezone.utc)


async def _connection(session_factory, user_id: str) -> str:
    from sqlalchemy import text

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


async def _seed_chat(
    session_factory, *, child: str, connection_id: str, chat_id: str, is_group: bool
) -> list[str]:
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                "connection_id, pending_since, next_analysis_at, is_group) "
                "VALUES (:child, :chat, 1, :at, :connection, :at, :at, :is_group)"
            ),
            {
                "child": child,
                "chat": chat_id,
                "connection": connection_id,
                "at": NOW,
                "is_group": is_group,
            },
        )
        await session.commit()
    messages = PostgresMessageRepository(session_factory)
    message_ids = []
    for index in range(3):
        item = Message(
            id=str(uuid.uuid4()),
            user_id=child,
            connection_id=connection_id,
            chat_id=chat_id,
            provider_message_id=f"universal-{uuid.uuid4()}",
            direction=MessageDirection.INBOUND
            if index % 2
            else MessageDirection.OUTBOUND,
            sender_id="peer" if index % 2 else None,
            timestamp=NOW - timedelta(minutes=3 - index),
            message_type="text",
            text=f"message {index}",
        )
        await messages.save(item)
        message_ids.append(item.id)
    return message_ids


async def _prepare(
    session_factory,
    *,
    child: str,
    connection_id: str,
    chat_id: str,
    is_group: bool,
    notification_type: str = "security",
) -> tuple:
    from echo_v2.services.guard_conversation import SimpleGuardConversationBuilder

    builder = SimpleGuardConversationBuilder(PostgresMessageRepository(session_factory))
    conversation = await builder.build(
        child_user_id=child,
        child_name="Noa",
        connection_id=connection_id,
        chat_id=chat_id,
        timezone_name="Asia/Jerusalem",
        as_of=NOW,
    )
    assert conversation.pending_message_ids
    universal_input = build_universal_input(conversation)
    prompt, prompt_version = universal_guard_prompt_for(universal_input.chat_type)
    output = UniversalGuardOutput.model_validate(
        {
            "parent_should_know": True,
            "reason": "credible concern",
            "evidence_message_ids": [
                universal_input.id_to_short[universal_input.latest_message_ids[-1]]
            ],
            "parent_message": "נועה נמצאת במצב שדורש תשומת לב.",
            "notification_type": notification_type,
        }
    )
    adapted = adapt_universal_decision(
        output=output,
        conversation=conversation,
        universal_input=universal_input,
        model="gpt-6-luna",
        prompt_version=prompt_version,
        analyzer_version="2026-12-20.3",
        schema_sha256=UNIVERSAL_GUARD_SCHEMA_SHA256,
        prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),
        target_version=1,
    )
    return adapted, universal_input, conversation


def _judge_job(
    serialized_input: str,
    guard_type: str,
    *,
    chat_type: str = "private",
) -> GuardJudgeJobPayload:
    prompt, prompt_version = universal_guard_prompt_for(chat_type)
    return GuardJudgeJobPayload(
        guard_type=guard_type,
        serialized_input=serialized_input,
        analyzer_output={"parent_should_know": False, "evidence_message_ids": []},
        analyzer_model="gpt-6-luna",
        analyzer_prompt_version=prompt_version,
        analyzer_version="2026-12-20.3",
        analyzer_policy=prompt,
        context_hash="hash",
        judge_prompt_version="guard-security-judge-v5",
        judge_model="judge-model",
        judge_provider="openai",
    )


async def test_universal_commit_is_atomic_with_checkpoint(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610701")
    connection_id = await _connection(session_factory, child)
    message_ids = await _seed_chat(
        session_factory,
        child=child,
        connection_id=connection_id,
        chat_id="private@c.us",
        is_group=False,
    )
    adapted, universal_input, conversation = await _prepare(
        session_factory,
        child=child,
        connection_id=connection_id,
        chat_id="private@c.us",
        is_group=False,
    )
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)
    outcome = await repository.commit_batch_outcome(
        child_user_id=child,
        chat_id="private@c.us",
        target_version=1,
        assessment=adapted.security,
        processed_message_ids=list(conversation.pending_message_ids),
        analyzed_at=NOW,
        judge_job=_judge_job(universal_input.serialized, "security"),
        exposure_assessment=adapted.exposure,
        exposure_judge_job=None,
        parent_should_know=adapted.security.parent_should_know,
    )
    assert outcome.status == "committed"
    assert outcome.security_assessment_id
    assert outcome.exposure_assessment_id

    from sqlalchemy import text

    async with session_factory() as session:
        security = (
            await session.execute(
                text(
                    "SELECT parent_should_know, category, child_role, "
                    "input_content_hash, input_message_ids, diagnostics, "
                    "prompt_version FROM guard_simple_assessments WHERE id = :id"
                ),
                {"id": outcome.security_assessment_id},
            )
        ).one()
        exposure = (
            await session.execute(
                text(
                    "SELECT significant_exposure, category, chat_type, "
                    "input_content_hash, prompt_version FROM guard_exposure_assessments "
                    "WHERE id = :id"
                ),
                {"id": outcome.exposure_assessment_id},
            )
        ).one()
        judge_snapshot = (
            await session.execute(
                text(
                    "SELECT analyzer_prompt_version, analyzer_policy "
                    "FROM guard_judge_evaluations "
                    "WHERE assessment_id = :id AND guard_type = 'security'"
                ),
                {"id": outcome.security_assessment_id},
            )
        ).one()
        processed = (
            await session.execute(
                text(
                    "SELECT count(*) FROM messages WHERE id = ANY(:ids) "
                    "AND guard_processed_at IS NOT NULL"
                ),
                {"ids": message_ids},
            )
        ).scalar_one()

    assert security.parent_should_know is True
    assert security.category is None
    assert security.child_role == "unknown"
    assert security.input_content_hash == universal_input_hash(universal_input)
    assert security.diagnostics["analysis_mode"] == "universal"
    assert security.diagnostics["notification_type"] == "security"
    # Private-chat rows keep the frozen private prompt version and digest.
    assert security.prompt_version == "universal-intent-general-he-v2"
    assert security.diagnostics["prompt_sha256"] == UNIVERSAL_GUARD_PROMPT_SHA256
    assert exposure.prompt_version == "universal-intent-general-he-v2"
    # The judge snapshot records the exact private policy and version.
    assert judge_snapshot.analyzer_prompt_version == ("universal-intent-general-he-v2")
    assert judge_snapshot.analyzer_policy == universal_guard_prompt_for("private")[0]
    # Private-chat Exposure row persisted with the same input contract.
    assert exposure.significant_exposure is False
    assert exposure.category is None
    assert exposure.chat_type == "private"
    assert exposure.input_content_hash == universal_input_hash(universal_input)
    # The checkpoint advanced for the full batch.
    assert processed == len(message_ids)


async def test_identical_retry_dedups_on_the_universal_hash(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610702")
    connection_id = await _connection(session_factory, child)
    await _seed_chat(
        session_factory,
        child=child,
        connection_id=connection_id,
        chat_id="group@g.us",
        is_group=True,
    )
    adapted, _universal_input, conversation = await _prepare(
        session_factory,
        child=child,
        connection_id=connection_id,
        chat_id="group@g.us",
        is_group=True,
    )
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)
    first = await repository.commit_batch_outcome(
        child_user_id=child,
        chat_id="group@g.us",
        target_version=1,
        assessment=adapted.security,
        processed_message_ids=list(conversation.pending_message_ids),
        analyzed_at=NOW,
        parent_should_know=adapted.security.parent_should_know,
    )
    assert first.status == "committed"

    from sqlalchemy import text

    async with session_factory() as session:
        before = (
            await session.execute(
                text(
                    "SELECT count(*) FROM guard_simple_assessments "
                    "WHERE child_user_id = :child AND chat_id = 'group@g.us'"
                ),
                {"child": child},
            )
        ).scalar_one()
        group_version = (
            await session.execute(
                text(
                    "SELECT prompt_version FROM guard_simple_assessments "
                    "WHERE child_user_id = :child AND chat_id = 'group@g.us'"
                ),
                {"child": child},
            )
        ).scalar_one()
    # Group rows record the exposure-threshold prompt version.
    assert group_version == "universal-intent-general-he-v2-exposure-threshold"

    # An identical retry (same input ids and the exact same serialized
    # input → same hash) inserts no new rows.
    from echo_v2.persistence.guard_simple_repositories import (
        GuardProcessingIntegrityError,
    )

    try:
        second = await repository.commit_batch_outcome(
            child_user_id=child,
            chat_id="group@g.us",
            target_version=1,
            assessment=adapted.security,
            processed_message_ids=list(conversation.pending_message_ids),
            analyzed_at=NOW,
            parent_should_know=adapted.security.parent_should_know,
        )
        assert second.status in {"committed", "completed"}
    except GuardProcessingIntegrityError:
        pass  # already-processed pendings may fail the marking validation

    async with session_factory() as session:
        after = (
            await session.execute(
                text(
                    "SELECT count(*) FROM guard_simple_assessments "
                    "WHERE child_user_id = :child AND chat_id = 'group@g.us'"
                ),
                {"child": child},
            )
        ).scalar_one()
    assert after == before


async def test_exposure_failure_rolls_back_the_whole_batch(
    session_factory, clean_db, monkeypatch
) -> None:
    from unittest.mock import AsyncMock

    import echo_v2.persistence.postgres_guard_simple as persistence_module

    child = await insert_user(session_factory, "+972546610703")
    connection_id = await _connection(session_factory, child)
    message_ids = await _seed_chat(
        session_factory,
        child=child,
        connection_id=connection_id,
        chat_id="group@g.us",
        is_group=True,
    )
    adapted, _universal_input, conversation = await _prepare(
        session_factory,
        child=child,
        connection_id=connection_id,
        chat_id="group@g.us",
        is_group=True,
        notification_type="exposure",
    )
    monkeypatch.setattr(
        persistence_module,
        "insert_exposure_in_session",
        AsyncMock(side_effect=RuntimeError("exposure insert failed")),
    )
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)
    with pytest.raises(RuntimeError, match="exposure insert failed"):
        await repository.commit_batch_outcome(
            child_user_id=child,
            chat_id="group@g.us",
            target_version=1,
            assessment=adapted.security,
            processed_message_ids=list(conversation.pending_message_ids),
            analyzed_at=NOW,
            exposure_assessment=adapted.exposure,
            parent_should_know=adapted.security.parent_should_know,
        )

    from sqlalchemy import text

    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT count(*) FROM guard_simple_assessments "
                    "WHERE child_user_id = :child"
                ),
                {"child": child},
            )
        ).scalar_one()
        processed = (
            await session.execute(
                text(
                    "SELECT count(*) FROM messages WHERE id = ANY(:ids) "
                    "AND guard_processed_at IS NOT NULL"
                ),
                {"ids": message_ids},
            )
        ).scalar_one()
    # Nothing persisted, nothing marked processed — the retry starts clean.
    assert rows == 0
    assert processed == 0


class _ReviewRequiredAnalyzer:
    """A cognitive-arm analyzer that reaches a valid unresolved outcome."""

    analyzer_version = "2026-12-21.1"

    async def analyze_with_raw(self, universal_input):
        raise AnalyzerReviewRequired(
            {
                "cognitive_status": "requires_review",
                "cognitive_policy_decision": "review",
                "cognitive_failure_code": "requires_review",
                "model": "mock",
                "prompt_version": "cognitive-v1-hebrew-draft",
                "analyzer_version": "2026-12-21.1",
            }
        )


async def test_review_outcome_commit_is_atomic_with_checkpoint(
    session_factory, clean_db
) -> None:
    """A valid requires_review outcome commits both null rows and the
    checkpoint in ONE transaction — never deferred, never retried and
    never a negative decision."""
    child = await insert_user(session_factory, "+972546610704")
    connection_id = await _connection(session_factory, child)
    message_ids = await _seed_chat(
        session_factory,
        child=child,
        connection_id=connection_id,
        chat_id="review@c.us",
        is_group=False,
    )
    processor = GuardUniversalProcessor(
        message_repo=PostgresMessageRepository(session_factory),
        analyzer=_ReviewRequiredAnalyzer(),
        analysis_mode="cognitive",
    )
    prepared = await processor.process_with_context(
        child_user_id=child,
        connection_id=connection_id,
        chat_id="review@c.us",
        child_name="Noa",
        as_of=NOW,
    )
    assert prepared is not None
    assert prepared.security_assessment.parent_should_know is None
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)
    outcome = await repository.commit_batch_outcome(
        child_user_id=child,
        chat_id="review@c.us",
        target_version=1,
        assessment=prepared.security_assessment,
        processed_message_ids=list(prepared.conversation.pending_message_ids),
        analyzed_at=NOW,
        judge_job=None,
        exposure_assessment=prepared.exposure_assessment,
        exposure_judge_job=None,
        parent_should_know=None,
    )
    # NOT deferred — the review outcome is a decision, not a media retry.
    assert outcome.status == "committed"
    assert outcome.security_assessment_id
    assert outcome.exposure_assessment_id

    from sqlalchemy import text

    async with session_factory() as session:
        security = (
            await session.execute(
                text(
                    "SELECT parent_should_know, reason, model, diagnostics "
                    "FROM guard_simple_assessments WHERE id = :id"
                ),
                {"id": outcome.security_assessment_id},
            )
        ).one()
        exposure = (
            await session.execute(
                text(
                    "SELECT significant_exposure FROM guard_exposure_assessments "
                    "WHERE id = :id"
                ),
                {"id": outcome.exposure_assessment_id},
            )
        ).one()
        processed = (
            await session.execute(
                text(
                    "SELECT count(*) FROM messages WHERE id = ANY(:ids) "
                    "AND guard_processed_at IS NOT NULL"
                ),
                {"ids": message_ids},
            )
        ).scalar_one()

    # Operational nulls — semantic uncertainty, never negative decisions.
    assert security.parent_should_know is None
    assert exposure.significant_exposure is None
    assert security.reason == "requires_review"
    assert security.model == "mock"
    assert security.diagnostics["semantic_uncertainty"] is True
    assert security.diagnostics["cognitive_requires_review"] is True
    assert security.diagnostics["cognitive_status"] == "requires_review"
    assert security.diagnostics["analysis_mode"] == "cognitive"
    # The checkpoint advanced for the full batch (no automatic retry).
    assert processed == len(message_ids)
