"""Postgres tests for the durable Guard judge outbox."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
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
    second_worker = PostgresGuardJudgeEvaluationRepository(session_factory)
    claims = await asyncio.gather(
        repository.claim_due(limit=1), second_worker.claim_due(limit=1)
    )
    claimed = [job for batch in claims for job in batch]
    assert len(claimed) == 1
    assert claimed[0].serialized_input == payload().serialized_input
    assert claimed[0].analyzer_output["parent_should_know"] is False

    saved = await repository.save_judgment(
        claimed[0].id,
        lease_token=claimed[0].lease_token or "",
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
    assert saved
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
    assert await repository.save_judgment(
        job.id,
        lease_token=job.lease_token or "",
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
    assert queue_retry.judge_run_id == "langsmith-run-id"
    assert await repository.mark_completed(
        queue_retry.id,
        lease_token=queue_retry.lease_token or "",
        evaluation_run_id="retrospective-evaluation-run",
        evaluation_run_start_time="2026-11-29T12:01:00+00:00",
    )
    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT judge_run_id, evaluation_run_id "
                    "FROM guard_judge_evaluations WHERE id = :id"
                ),
                {"id": queue_retry.id},
            )
        ).one()
    assert row.judge_run_id == "langsmith-run-id"
    assert row.evaluation_run_id == "retrospective-evaluation-run"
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


async def test_daily_budget_reservations_are_atomic_across_workers(
    session_factory, clean_db
) -> None:
    child_id = await insert_user(session_factory)
    async with session_factory() as session:
        for _ in range(2):
            await enqueue_guard_judge_job(
                session,
                child_user_id=child_id,
                assessment_id=str(uuid4()),
                payload=payload(),
            )
        await session.commit()

    repository_a = PostgresGuardJudgeEvaluationRepository(session_factory)
    repository_b = PostgresGuardJudgeEvaluationRepository(session_factory)
    claimed_a, claimed_b = await asyncio.gather(
        repository_a.claim_due(limit=1), repository_b.claim_due(limit=1)
    )
    [job_a] = claimed_a
    [job_b] = claimed_b
    results = await asyncio.gather(
        repository_a.reserve_daily_budget(
            job_a, daily_limit_usd=0.01, reservation_usd=0.007
        ),
        repository_b.reserve_daily_budget(
            job_b, daily_limit_usd=0.01, reservation_usd=0.007
        ),
    )
    assert sorted(results) == [False, True]
    denied = job_a if results[0] is False else job_b
    assert await (
        repository_a if results[0] is False else repository_b
    ).defer_for_budget(denied)
    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT status, next_attempt_at FROM guard_judge_evaluations "
                    "WHERE id = :id"
                ),
                {"id": denied.id},
            )
        ).one()
    assert row.status == "pending"
    assert row.next_attempt_at.date() > datetime.now(timezone.utc).date()


async def test_daily_budget_unlimited_and_same_job_reservation_are_idempotent(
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
    assert await repository.reserve_daily_budget(
        job, daily_limit_usd=None, reservation_usd=0.25
    )
    assert await repository.reserve_daily_budget(
        job, daily_limit_usd=1.0, reservation_usd=0.25
    )
    assert await repository.reserve_daily_budget(
        job, daily_limit_usd=1.0, reservation_usd=0.25
    )


async def test_expired_lease_fences_stale_judge_result(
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
    [old_worker] = await repository.claim_due(lease_seconds=1)
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE guard_judge_evaluations "
                "SET lease_expires_at = now() - interval '1 second' WHERE id = :id"
            ),
            {"id": old_worker.id},
        )
        await session.commit()
    [new_worker] = await repository.claim_due(lease_seconds=300)
    assert new_worker.lease_token != old_worker.lease_token
    stale_saved = await repository.save_judgment(
        old_worker.id,
        lease_token=old_worker.lease_token or "",
        result={"verdict": "incorrect", "score": 0.0},
        judge_model="stale-model",
        judge_provider="openai",
        judge_run_id="stale-run",
        judge_run_start_time="2026-11-29T12:00:00+00:00",
        latency_ms=30.0,
        prompt_tokens=100,
        completion_tokens=40,
        total_tokens=140,
        estimated_cost_usd=0.001,
        price_version="prices-v1",
        queue_id=None,
    )
    assert not stale_saved
    saved = await repository.save_judgment(
        new_worker.id,
        lease_token=new_worker.lease_token or "",
        result={"verdict": "correct", "score": 1.0},
        judge_model="current-model",
        judge_provider="openai",
        judge_run_id="current-run",
        judge_run_start_time="2026-11-29T12:00:01+00:00",
        latency_ms=30.0,
        prompt_tokens=100,
        completion_tokens=40,
        total_tokens=140,
        estimated_cost_usd=0.001,
        price_version="prices-v1",
        queue_id=None,
    )
    assert saved
    async with session_factory() as session:
        result = await session.execute(
            text(
                "SELECT judge_model, judge_run_id FROM guard_judge_evaluations WHERE id = :id"
            ),
            {"id": old_worker.id},
        )
        model, run_id = result.one()
    assert (model, run_id) == ("current-model", "current-run")


async def test_skip_transition_and_empty_retention_sweep(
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
    assert await repository.skip(job, reason="judge disabled")
    assert await repository.claim_due() == []
    assert (
        await repository.cleanup_terminal_before(
            cutoff=datetime.now(timezone.utc) - timedelta(days=30)
        )
        == 0
    )


async def test_all_persistence_transitions_reject_expired_lease_owner(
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
    [stale] = await repository.claim_due(lease_seconds=1)
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE guard_judge_evaluations "
                "SET lease_expires_at = now() - interval '1 second' WHERE id = :id"
            ),
            {"id": stale.id},
        )
        await session.commit()
    assert not await repository.reserve_daily_budget(
        stale, daily_limit_usd=1.0, reservation_usd=0.1
    )
    assert not await repository.defer_for_budget(stale)
    assert not await repository.skip(stale, reason="stale")
    assert not await repository.mark_completed(
        stale.id, lease_token=stale.lease_token or ""
    )
    assert not await repository.retry_or_fail(
        stale, error="stale", max_attempts=2, backoff_seconds=0
    )
    assert not await repository.save_judgment(
        stale.id,
        lease_token=stale.lease_token or "",
        result={"verdict": "correct", "score": 1.0},
        judge_model="judge-model",
        judge_provider="openai",
        judge_run_id="stale-run",
        judge_run_start_time="2026-11-29T12:00:00+00:00",
        latency_ms=1,
        prompt_tokens=None,
        completion_tokens=None,
        total_tokens=None,
        estimated_cost_usd=None,
        price_version=None,
        queue_id=None,
    )
    [current] = await repository.claim_due()
    assert await repository.save_judgment(
        current.id,
        lease_token=current.lease_token or "",
        result={"verdict": "correct", "score": 1.0},
        judge_model="judge-model",
        judge_provider="openai",
        judge_run_id="current-run",
        judge_run_start_time="2026-11-29T12:00:00+00:00",
        latency_ms=1,
        prompt_tokens=None,
        completion_tokens=None,
        total_tokens=None,
        estimated_cost_usd=None,
        price_version=None,
        queue_id=None,
    )


async def test_retention_deletes_only_expired_terminal_rows(
    session_factory, clean_db
) -> None:
    child_id = await insert_user(session_factory)
    assessment_ids = [str(uuid4()), str(uuid4())]
    async with session_factory() as session:
        for assessment_id in assessment_ids:
            await enqueue_guard_judge_job(
                session,
                child_user_id=child_id,
                assessment_id=assessment_id,
                payload=payload(),
            )
        await session.commit()
    repository = PostgresGuardJudgeEvaluationRepository(session_factory)
    jobs = await repository.claim_due(limit=2)
    completed = next(job for job in jobs if job.assessment_id == assessment_ids[0])
    await repository.save_judgment(
        completed.id,
        lease_token=completed.lease_token or "",
        result={"verdict": "correct", "score": 1.0},
        judge_model="judge-model",
        judge_provider="openai",
        judge_run_id="run-1",
        judge_run_start_time="2026-11-29T12:00:00+00:00",
        latency_ms=10,
        prompt_tokens=100,
        completion_tokens=40,
        total_tokens=140,
        estimated_cost_usd=0.001,
        price_version="prices-v1",
        queue_id=None,
    )
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE guard_judge_evaluations "
                "SET created_at = now() - interval '31 days'"
            )
        )
        await session.commit()

    deleted = await repository.cleanup_terminal_before(
        cutoff=datetime.now(timezone.utc) - timedelta(days=30)
    )
    assert deleted == 1
    async with session_factory() as session:
        rows = (
            (await session.execute(text("SELECT status FROM guard_judge_evaluations")))
            .scalars()
            .all()
        )
    assert rows == ["running"]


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
