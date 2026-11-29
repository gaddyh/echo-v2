"""Postgres tests for the durable Guard judge outbox."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import text

from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload
from echo_v2.persistence.guard_judge_evaluations import (
    PostgresGuardJudgeEvaluationRepository,
    enqueue_guard_judge_job,
)
from tests.persistence.conftest import insert_user

pytestmark = pytest.mark.asyncio


def payload() -> GuardJudgeJobPayload:
    return GuardJudgeJobPayload(
        guard_type="security",
        serialized_input='{"messages":[{"id":"m1","text":"help"}]}',
        analyzer_output={"parent_should_know": False, "evidence_message_ids": []},
        analyzer_model="guard-model",
        analyzer_prompt_version="guard-prompt-v1",
        analyzer_version="guard-analyzer-v1",
        analyzer_policy="policy text",
        context_hash="snapshot-hash",
        judge_prompt_version="guard-security-judge-v1",
        judge_model="judge-model",
        judge_provider="openai",
    )


async def test_outbox_deduplicates_claims_and_completes(
    session_factory, clean_db
) -> None:
    child_id = await insert_user(session_factory)
    assessment_id = str(uuid4())
    async with session_factory() as session:
        await enqueue_guard_judge_job(
            session,
            child_user_id=child_id,
            assessment_id=assessment_id,
            payload=payload(),
        )
        await enqueue_guard_judge_job(
            session,
            child_user_id=child_id,
            assessment_id=assessment_id,
            payload=payload(),
        )
        await session.commit()

    repository = PostgresGuardJudgeEvaluationRepository(session_factory)
    claimed = await repository.claim_due()
    assert len(claimed) == 1
    assert claimed[0].serialized_input == payload().serialized_input
    assert claimed[0].analyzer_output["parent_should_know"] is False
    assert await repository.claim_due() == []

    await repository.save_judgment(
        claimed[0].id,
        result={"verdict": "incorrect", "score": 0.0},
        judge_model="judge-model",
        judge_provider="openai",
        judge_run_id="langsmith-run-id",
        judge_run_start_time="2026-11-29T12:00:00+00:00",
        latency_ms=20.0,
        prompt_tokens=500,
        completion_tokens=100,
        total_tokens=600,
        estimated_cost_usd=0.002,
        price_version="prices-v1",
        queue_id=None,
    )
    assert await repository.claim_due() == []


async def test_queue_retry_claims_saved_judgment_without_recalling_judge(
    session_factory, clean_db
) -> None:
    child_id = await insert_user(session_factory)
    async with session_factory() as session:
        await enqueue_guard_judge_job(
            session,
            child_user_id=child_id,
            assessment_id=str(uuid4()),
            payload=payload(),
        )
        await session.commit()

    repository = PostgresGuardJudgeEvaluationRepository(session_factory)
    [job] = await repository.claim_due()
    await repository.save_judgment(
        job.id,
        result={"verdict": "incorrect", "score": 0.0},
        judge_model="judge-model",
        judge_provider="openai",
        judge_run_id="langsmith-run-id",
        judge_run_start_time="2026-11-29T12:00:00+00:00",
        latency_ms=20.0,
        prompt_tokens=500,
        completion_tokens=100,
        total_tokens=600,
        estimated_cost_usd=0.002,
        price_version="prices-v1",
        queue_id="queue-id",
    )
    [queue_attempt] = await repository.claim_due()
    assert queue_attempt.judge_result == {"verdict": "incorrect", "score": 0.0}
    assert queue_attempt.judge_run_id == "langsmith-run-id"
    assert queue_attempt.queue_attempt_count == 1
    await repository.retry_or_fail(
        queue_attempt,
        error="temporary queue error",
        max_attempts=3,
        backoff_seconds=0,
        queue_stage=True,
    )
    [queue_retry] = await repository.claim_due()
    assert queue_retry.judge_result == {"verdict": "incorrect", "score": 0.0}
    assert queue_retry.attempt_count == 1
    assert queue_retry.queue_attempt_count == 2
    await repository.mark_completed(queue_retry.id)
    assert await repository.claim_due() == []


async def test_judge_attempts_are_bounded_and_failures_are_recoverable(
    session_factory, clean_db
) -> None:
    child_id = await insert_user(session_factory)
    async with session_factory() as session:
        await enqueue_guard_judge_job(
            session,
            child_user_id=child_id,
            assessment_id=str(uuid4()),
            payload=payload(),
        )
        await session.commit()
    repository = PostgresGuardJudgeEvaluationRepository(session_factory)

    [first] = await repository.claim_due()
    await repository.retry_or_fail(
        first, error="timeout", max_attempts=2, backoff_seconds=0
    )
    [second] = await repository.claim_due()
    assert second.attempt_count == 2
    await repository.retry_or_fail(
        second, error="invalid output", max_attempts=2, backoff_seconds=0
    )
    assert await repository.claim_due() == []


async def test_outbox_rows_cascade_with_child_deletion(
    session_factory, clean_db
) -> None:
    child_id = await insert_user(session_factory)
    async with session_factory() as session:
        await enqueue_guard_judge_job(
            session,
            child_user_id=child_id,
            assessment_id=str(uuid4()),
            payload=payload(),
        )
        await session.commit()
        await session.execute(
            text("DELETE FROM users WHERE id = :user_id"), {"user_id": child_id}
        )
        await session.commit()

    async with session_factory() as session:
        count = await session.scalar(
            text("SELECT count(*) FROM guard_judge_evaluations")
        )
    assert count == 0
