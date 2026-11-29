"""Postgres-backed tests for isolated Baseline B assessment history."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload
from echo_v2.domain.guard_simple import ChildRole, SafetyAssessment
from echo_v2.persistence.guard_judge_evaluations import (
    PostgresGuardJudgeEvaluationRepository,
)
from echo_v2.persistence.postgres_chat import PostgresMessageRepository
from echo_v2.persistence.postgres_guard_simple import (
    PostgresGuardSimpleAssessmentRepository,
    _json_safe_diagnostics,
)
from echo_v2.ports.whatsapp import MessageDirection
from tests.persistence.conftest import insert_user

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 10, 16, 10, tzinfo=timezone.utc)


async def connection(session_factory, user_id: str) -> str:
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


def assessment(
    child: str,
    connection_id: str,
    *,
    parent_should_know: bool | None,
    created_at: datetime,
    chat_id: str = "group@g.us",
    chat_name: str = "Class group",
) -> SafetyAssessment:
    return SafetyAssessment(
        child_user_id=child,
        connection_id=connection_id,
        chat_id=chat_id,
        chat_type="group",
        chat_name=chat_name,
        timezone="Asia/Jerusalem",
        window_start=NOW.replace(hour=0),
        window_end=NOW,
        parent_should_know=parent_should_know,
        child_role=ChildRole.TARGET,
        summary="summary",
        reason="reason",
        evidence_message_ids=("message-1",) if parent_should_know else (),
        model="test",
        prompt_version="baseline-b-test",
        analyzer_version="baseline-b-test",
        created_at=created_at,
    )


async def test_assessment_commit_enqueues_judge_snapshot_atomically(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610691")
    connection_id = await connection(session_factory, child)
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                "connection_id, pending_since, next_analysis_at, is_group) "
                "VALUES (:child, 'group@g.us', 1, :at, :connection, :at, :at, true)"
            ),
            {"child": child, "connection": connection_id, "at": NOW},
        )
        await session.commit()
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)
    job = GuardJudgeJobPayload(
        guard_type="security",
        serialized_input='{"messages":[{"id":"message-1","text":"test"}]}',
        analyzer_output={"parent_should_know": False, "evidence_message_ids": []},
        analyzer_model="analyzer-model",
        analyzer_prompt_version="prompt-v1",
        analyzer_version="analyzer-v1",
        analyzer_policy="policy",
        context_hash="snapshot-hash",
        judge_prompt_version="guard-security-judge-v1",
        judge_model="judge-model",
        judge_provider="openai",
    )

    status, assessment_id = await repository.commit_if_current(
        child_user_id=child,
        chat_id="group@g.us",
        target_version=1,
        assessment=assessment(
            child,
            connection_id,
            parent_should_know=False,
            created_at=NOW,
        ),
        judge_job=job,
    )

    assert status == "committed" and assessment_id
    [queued] = await PostgresGuardJudgeEvaluationRepository(session_factory).claim_due()
    assert queued.assessment_id == assessment_id
    assert queued.serialized_input == job.serialized_input
    assert queued.configured_judge_model == "judge-model"


async def test_judge_outbox_failure_does_not_rollback_security_assessment(
    session_factory, clean_db, monkeypatch
) -> None:
    from unittest.mock import AsyncMock

    import echo_v2.persistence.postgres_guard_simple as persistence_module

    child = await insert_user(session_factory, "+972546610693")
    connection_id = await connection(session_factory, child)
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                "connection_id, pending_since, next_analysis_at, is_group) "
                "VALUES (:child, 'group@g.us', 1, :at, :connection, :at, :at, true)"
            ),
            {"child": child, "connection": connection_id, "at": NOW},
        )
        await session.commit()
    monkeypatch.setattr(
        persistence_module,
        "enqueue_guard_judge_job",
        AsyncMock(side_effect=RuntimeError("outbox unavailable")),
    )
    assessment_repo = PostgresGuardSimpleAssessmentRepository(session_factory)
    status, assessment_id = await assessment_repo.commit_if_current(
        child_user_id=child,
        chat_id="group@g.us",
        target_version=1,
        assessment=assessment(
            child, connection_id, parent_should_know=True, created_at=NOW
        ),
        judge_job=GuardJudgeJobPayload(
            guard_type="security",
            serialized_input='{"messages":[]}',
            analyzer_output={"parent_should_know": True},
            analyzer_model="model",
            analyzer_prompt_version="prompt",
            analyzer_version="analyzer",
            analyzer_policy="policy",
            context_hash="hash",
            judge_prompt_version="judge-prompt",
            judge_model="judge",
            judge_provider="openai",
        ),
    )
    assert status == "committed" and assessment_id
    assert await assessment_repo.get(assessment_id) is not None
    assert (
        await PostgresGuardJudgeEvaluationRepository(session_factory).claim_due() == []
    )


async def test_assessments_are_isolated_and_resolution_is_separate(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610690")
    connection_id = await connection(session_factory, child)
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)

    result_id = await repository.save(
        assessment(child, connection_id, parent_should_know=True, created_at=NOW)
    )
    assert result_id
    await repository.save(
        assessment(
            child,
            connection_id,
            parent_should_know=None,
            created_at=NOW.replace(hour=10, minute=30),
        )
    )
    await repository.save(
        assessment(
            child,
            connection_id,
            parent_should_know=False,
            created_at=NOW.replace(hour=11),
        )
    )
    await repository.save(
        assessment(
            child,
            connection_id,
            parent_should_know=True,
            created_at=NOW.replace(hour=12),
            chat_id="other@g.us",
            chat_name="Other group",
        )
    )

    current = await repository.latest_unresolved(
        child_user_id=child, chat_id="group@g.us"
    )
    assert current is not None
    assert current.id == result_id
    assert current.parent_should_know is True

    assert await repository.resolve(
        assessment_id=result_id, resolved_by="guardian", resolved_at=NOW
    )
    assert (
        await repository.latest_unresolved(child_user_id=child, chat_id="group@g.us")
        is None
    )
    listed = await repository.list_for_chat(child_user_id=child, chat_id="group@g.us")
    assert len(listed) == 3
    assert listed[0].resolved_at == NOW
    assert listed[0].summary == "summary"
    filtered = await repository.list_for_children(
        child_user_ids=[child], chat_name="class", limit=10
    )
    assert len(filtered) == 3
    counts = await repository.count_for_children(
        child_user_ids=[child], chat_name="class"
    )
    assert counts == {"analyzed": 3, "yes": 1, "no": 1, "unknown": 1}
    uncertain = await repository.list_for_children(
        child_user_ids=[child], chat_name="class", decision="uncertain", limit=10
    )
    assert len(uncertain) == 1
    assert uncertain[0].parent_should_know is None


async def test_postgres_message_window_reports_bounds_connections_and_unknown_senders(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610691")
    connection_id = await connection(session_factory, child)
    repository = PostgresMessageRepository(session_factory)
    await repository.save(
        Message(
            id=str(uuid.uuid4()),
            user_id=child,
            connection_id=connection_id,
            chat_id="chat@c.us",
            provider_message_id="window-1",
            direction=MessageDirection.INBOUND,
            sender_id=None,
            timestamp=NOW,
            text="unknown sender",
        )
    )

    window = await repository.list_for_chat_window(
        user_id=child,
        chat_id="chat@c.us",
        since=NOW.replace(hour=0),
        until=NOW + timedelta(microseconds=1),
        limit=100,
    )

    assert len(window.messages) == 1
    assert window.connection_ids == (connection_id,)
    assert window.unknown_sender_count == 1


def test_guard_diagnostics_are_json_safe() -> None:
    value = _json_safe_diagnostics(
        {
            "retry_at": NOW,
            "items": (NOW, {"nested": NOW}),
        }
    )
    assert value == {
        "retry_at": NOW.isoformat(),
        "items": [NOW.isoformat(), {"nested": NOW.isoformat()}],
    }
