"""In-memory contract tests for Guard judge outbox retry and fencing behavior."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload
from echo_v2.persistence.guard_judge_evaluations import (
    InMemoryGuardJudgeEvaluationRepository,
)


def job_payload(assessment_id: str) -> GuardJudgeJobPayload:
    return GuardJudgeJobPayload(
        guard_type="security",
        serialized_input='{"messages":[{"id":"m1","text":"concern"}]}',
        analyzer_output={"parent_should_know": False},
        analyzer_model="analyzer-model",
        analyzer_prompt_version="security-prompt",
        analyzer_version="security-version",
        analyzer_policy="policy",
        context_hash=f"hash-{assessment_id}",
        judge_prompt_version="security-judge-v1",
        judge_model="judge-model",
        judge_provider="openai",
    )


async def test_inmemory_outbox_deduplicates_concurrent_assessment_enqueues() -> None:
    repository = InMemoryGuardJudgeEvaluationRepository()
    await asyncio.gather(
        repository.enqueue(
            child_user_id="child",
            assessment_id="assessment",
            payload=job_payload("assessment"),
        ),
        repository.enqueue(
            child_user_id="child",
            assessment_id="assessment",
            payload=job_payload("assessment"),
        ),
    )
    assert len(repository.jobs) == 1


async def test_inmemory_outbox_lease_fences_stale_worker_and_retries() -> None:
    repository = InMemoryGuardJudgeEvaluationRepository()
    await repository.enqueue(
        child_user_id="child",
        assessment_id="assessment",
        payload=job_payload("assessment"),
    )
    [old_worker] = await repository.claim_due(lease_seconds=1)
    repository._update(
        old_worker.id,
        lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    [new_worker] = await repository.claim_due(lease_seconds=300)
    assert old_worker.lease_token != new_worker.lease_token
    assert not await repository.skip(old_worker, reason="stale worker")
    assert await repository.retry_or_fail(
        new_worker, error="timeout", max_attempts=3, backoff_seconds=0
    )
    [retry] = await repository.claim_due()
    assert retry.attempt_count == 3
    assert await repository.retry_or_fail(
        retry, error="still failing", max_attempts=3, backoff_seconds=0
    )
    assert await repository.claim_due() == []
    assert repository.jobs[0].status == "failed"


async def test_inmemory_outbox_can_skip_budget_and_save_result() -> None:
    repository = InMemoryGuardJudgeEvaluationRepository()
    await repository.enqueue(
        child_user_id="child",
        assessment_id="assessment",
        payload=job_payload("assessment"),
    )
    [job] = await repository.claim_due()
    assert await repository.reserve_daily_budget(
        job, daily_limit_usd=None, reservation_usd=1.0
    )
    assert repository.jobs[0].reserved_cost_usd is None
    assert await repository.save_judgment(
        job.id,
        lease_token=job.lease_token or "",
        result={"verdict": "correct", "score": 1.0},
        judge_model="judge-model",
        judge_provider="openai",
        judge_run_id="run-id",
        judge_run_start_time=datetime.now(timezone.utc).isoformat(),
        latency_ms=10,
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        estimated_cost_usd=0.001,
        price_version="prices-v1",
        queue_id=None,
    )
    assert repository.jobs[0].status == "completed"
    assert not await repository.mark_completed(
        job.id, lease_token=job.lease_token or ""
    )
    assert await repository.claim_due(limit=0) == []


async def test_inmemory_outbox_can_skip_with_owned_lease() -> None:
    repository = InMemoryGuardJudgeEvaluationRepository()
    await repository.enqueue(
        child_user_id="child",
        assessment_id="assessment",
        payload=job_payload("assessment"),
    )
    [job] = await repository.claim_due()
    assert await repository.skip(job, reason="disabled")
    assert repository.jobs[0].status == "skipped"
    assert not await repository.skip(job, reason="stale")


async def test_inmemory_outbox_daily_budget_reservations_are_atomic() -> None:
    repository = InMemoryGuardJudgeEvaluationRepository()
    await repository.enqueue(
        child_user_id="child",
        assessment_id="assessment-a",
        payload=job_payload("assessment-a"),
    )
    await repository.enqueue(
        child_user_id="child",
        assessment_id="assessment-b",
        payload=job_payload("assessment-b"),
    )
    jobs = await repository.claim_due(limit=2)
    results = await asyncio.gather(
        *(
            repository.reserve_daily_budget(
                item, daily_limit_usd=0.01, reservation_usd=0.007
            )
            for item in jobs
        )
    )
    assert sorted(results) == [False, True]


async def test_inmemory_retention_only_removes_terminal_expired_rows() -> None:
    repository = InMemoryGuardJudgeEvaluationRepository()
    for assessment_id in ("complete", "pending"):
        await repository.enqueue(
            child_user_id="child",
            assessment_id=assessment_id,
            payload=job_payload(assessment_id),
        )
    repository._update(
        "judge-job-1",
        status="completed",
        created_at=datetime.now(timezone.utc) - timedelta(days=31),
    )
    repository._update(
        "judge-job-2",
        status="pending",
        created_at=datetime.now(timezone.utc) - timedelta(days=31),
    )
    deleted = await repository.cleanup_terminal_before(
        cutoff=datetime.now(timezone.utc) - timedelta(days=30)
    )
    assert deleted == 1
    assert [job.assessment_id for job in repository.jobs] == ["pending"]
