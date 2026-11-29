"""Postgres outbox for durable run-level Guard judge evaluations."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.domain.guard_judge_evaluation import (
    GuardJudgeJobPayload,
    GuardJudgeOutboxJob,
)
from echo_v2.persistence.orm import GuardJudgeEvaluationRow


class GuardJudgeEvaluationRepository(Protocol):
    async def claim_due(
        self, *, limit: int = 20, lease_seconds: int = 120
    ) -> list[GuardJudgeOutboxJob]: ...

    async def save_judgment(
        self,
        job_id: str,
        *,
        result: dict[str, Any],
        judge_model: str,
        judge_provider: str,
        judge_run_id: str | None,
        judge_run_start_time: str | None,
        latency_ms: float,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        total_tokens: int | None,
        estimated_cost_usd: float | None,
        price_version: str | None,
        queue_id: str | None,
    ) -> None: ...

    async def mark_completed(self, job_id: str) -> None: ...

    async def retry_or_fail(
        self,
        job: GuardJudgeOutboxJob,
        *,
        error: str,
        max_attempts: int,
        backoff_seconds: int,
        queue_stage: bool = False,
    ) -> None: ...

    async def skip(self, job_id: str, *, reason: str) -> None: ...


async def enqueue_guard_judge_job(
    session: AsyncSession,
    *,
    child_user_id: str,
    assessment_id: str,
    payload: GuardJudgeJobPayload,
) -> None:
    await session.execute(
        pg_insert(GuardJudgeEvaluationRow)
        .values(
            child_user_id=child_user_id,
            guard_type=payload.guard_type,
            assessment_id=assessment_id,
            serialized_input=payload.serialized_input,
            analyzer_output=_json_safe(payload.analyzer_output),
            analyzer_model=payload.analyzer_model,
            analyzer_prompt_version=payload.analyzer_prompt_version,
            analyzer_version=payload.analyzer_version,
            analyzer_policy=payload.analyzer_policy,
            context_hash=payload.context_hash,
            judge_prompt_version=payload.judge_prompt_version,
            configured_judge_model=payload.judge_model,
            configured_judge_provider=payload.judge_provider,
            status="pending",
        )
        .on_conflict_do_nothing(constraint="guard_judge_evaluations_assessment_key")
    )


class PostgresGuardJudgeEvaluationRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def claim_due(
        self, *, limit: int = 20, lease_seconds: int = 120
    ) -> list[GuardJudgeOutboxJob]:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(GuardJudgeEvaluationRow)
                        .where(
                            GuardJudgeEvaluationRow.status.in_(
                                ("pending", "queue_pending", "running")
                            ),
                            GuardJudgeEvaluationRow.next_attempt_at <= now,
                            or_(
                                GuardJudgeEvaluationRow.lease_expires_at.is_(None),
                                GuardJudgeEvaluationRow.lease_expires_at <= now,
                            ),
                        )
                        .order_by(
                            GuardJudgeEvaluationRow.next_attempt_at,
                            GuardJudgeEvaluationRow.created_at,
                        )
                        .limit(limit)
                        .with_for_update(skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            jobs = []
            for row in rows:
                row.status = "running"
                row.lease_expires_at = now + timedelta(seconds=lease_seconds)
                if row.judge_result is None:
                    row.attempt_count += 1
                else:
                    row.queue_attempt_count += 1
                row.updated_at = now
                jobs.append(_to_job(row))
            await session.commit()
            return jobs

    async def save_judgment(
        self,
        job_id: str,
        *,
        result: dict[str, Any],
        judge_model: str,
        judge_provider: str,
        judge_run_id: str | None,
        judge_run_start_time: str | None,
        latency_ms: float,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        total_tokens: int | None,
        estimated_cost_usd: float | None,
        price_version: str | None,
        queue_id: str | None,
    ) -> None:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            row = await session.get(GuardJudgeEvaluationRow, UUID(job_id))
            if row is None or row.status != "running" or row.judge_result is not None:
                await session.rollback()
                return
            row.judge_result = _json_safe(result)
            row.judge_model = judge_model
            row.judge_provider = judge_provider
            row.judge_run_id = judge_run_id
            row.judge_run_start_time = judge_run_start_time
            row.latency_ms = latency_ms
            row.prompt_tokens = prompt_tokens
            row.completion_tokens = completion_tokens
            row.total_tokens = total_tokens
            row.estimated_cost_usd = (
                Decimal(str(estimated_cost_usd))
                if estimated_cost_usd is not None
                else None
            )
            row.price_version = price_version
            row.queue_id = queue_id
            row.status = "queue_pending" if queue_id else "completed"
            row.lease_expires_at = None
            row.next_attempt_at = now
            row.updated_at = now
            await session.commit()

    async def mark_completed(self, job_id: str) -> None:
        async with self._session_factory() as session:
            row = await session.get(GuardJudgeEvaluationRow, UUID(job_id))
            if row is None or row.judge_result is None:
                await session.rollback()
                return
            row.status = "completed"
            row.lease_expires_at = None
            row.last_error = None
            row.updated_at = datetime.now(timezone.utc)
            await session.commit()

    async def retry_or_fail(
        self,
        job: GuardJudgeOutboxJob,
        *,
        error: str,
        max_attempts: int,
        backoff_seconds: int,
        queue_stage: bool = False,
    ) -> None:
        attempts = job.queue_attempt_count if queue_stage else job.attempt_count
        status = "queue_pending" if queue_stage else "pending"
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            row = await session.get(GuardJudgeEvaluationRow, UUID(job.id))
            if row is None:
                await session.rollback()
                return
            row.status = status if attempts < max_attempts else "failed"
            row.last_error = error[:500]
            row.lease_expires_at = None
            row.next_attempt_at = now + timedelta(seconds=backoff_seconds)
            row.updated_at = now
            await session.commit()

    async def skip(self, job_id: str, *, reason: str) -> None:
        async with self._session_factory() as session:
            row = await session.get(GuardJudgeEvaluationRow, UUID(job_id))
            if row is None:
                await session.rollback()
                return
            row.status = "skipped"
            row.last_error = reason[:500]
            row.lease_expires_at = None
            row.updated_at = datetime.now(timezone.utc)
            await session.commit()


class InMemoryGuardJudgeEvaluationRepository:
    def __init__(self) -> None:
        self.jobs: list[GuardJudgeOutboxJob] = []

    async def enqueue(
        self,
        *,
        child_user_id: str,
        assessment_id: str,
        payload: GuardJudgeJobPayload,
    ) -> None:
        key = (
            child_user_id,
            payload.guard_type,
            assessment_id,
            payload.judge_prompt_version,
        )
        if any(
            (
                job.child_user_id,
                job.guard_type,
                job.assessment_id,
                job.judge_prompt_version,
            )
            == key
            for job in self.jobs
        ):
            return
        self.jobs.append(
            GuardJudgeOutboxJob(
                id=f"judge-job-{len(self.jobs) + 1}",
                child_user_id=child_user_id,
                guard_type=payload.guard_type,
                assessment_id=assessment_id,
                serialized_input=payload.serialized_input,
                analyzer_output=payload.analyzer_output,
                analyzer_model=payload.analyzer_model,
                analyzer_prompt_version=payload.analyzer_prompt_version,
                analyzer_version=payload.analyzer_version,
                analyzer_policy=payload.analyzer_policy,
                context_hash=payload.context_hash,
                judge_prompt_version=payload.judge_prompt_version,
                configured_judge_model=payload.judge_model,
                configured_judge_provider=payload.judge_provider,
                status="pending",
                attempt_count=0,
                queue_attempt_count=0,
            )
        )

    async def claim_due(
        self, *, limit: int = 20, lease_seconds: int = 120
    ) -> list[GuardJudgeOutboxJob]:
        claimed = []
        for index, job in enumerate(self.jobs):
            if job.status not in {"pending", "queue_pending", "running"}:
                continue
            if (
                job.status == "running"
                and job.lease_expires_at is not None
                and job.lease_expires_at > datetime.now(timezone.utc)
            ):
                continue
            claimed_job = replace(
                job,
                status="running",
                attempt_count=job.attempt_count + (job.judge_result is None),
                queue_attempt_count=job.queue_attempt_count
                + (job.judge_result is not None),
                lease_expires_at=datetime.now(timezone.utc)
                + timedelta(seconds=lease_seconds),
            )
            self.jobs[index] = claimed_job
            claimed.append(claimed_job)
            if len(claimed) >= limit:
                break
        return claimed

    async def save_judgment(self, job_id: str, **values: Any) -> None:
        for index, job in enumerate(self.jobs):
            if job.id == job_id and job.judge_result is None:
                result = values["result"]
                self.jobs[index] = replace(
                    job,
                    judge_result=result,
                    judge_model=values["judge_model"],
                    judge_provider=values["judge_provider"],
                    judge_run_id=values["judge_run_id"],
                    judge_run_start_time=values["judge_run_start_time"],
                    queue_id=values["queue_id"],
                    status="queue_pending" if values["queue_id"] else "completed",
                    lease_expires_at=None,
                )
                return

    async def mark_completed(self, job_id: str) -> None:
        self._update(job_id, status="completed", lease_expires_at=None, last_error=None)

    async def retry_or_fail(
        self,
        job: GuardJudgeOutboxJob,
        *,
        error: str,
        max_attempts: int,
        backoff_seconds: int,
        queue_stage: bool = False,
    ) -> None:
        attempts = job.queue_attempt_count if queue_stage else job.attempt_count
        self._update(
            job.id,
            status=("queue_pending" if queue_stage else "pending")
            if attempts < max_attempts
            else "failed",
            lease_expires_at=None,
            last_error=error,
        )

    async def skip(self, job_id: str, *, reason: str) -> None:
        self._update(job_id, status="skipped", lease_expires_at=None, last_error=reason)

    def _update(self, job_id: str, **values: Any) -> None:
        for index, job in enumerate(self.jobs):
            if job.id == job_id:
                self.jobs[index] = replace(job, **values)
                return


def _to_job(row: GuardJudgeEvaluationRow) -> GuardJudgeOutboxJob:
    return GuardJudgeOutboxJob(
        id=str(row.id),
        child_user_id=str(row.child_user_id),
        guard_type=row.guard_type,
        assessment_id=str(row.assessment_id),
        serialized_input=row.serialized_input,
        analyzer_output=row.analyzer_output,
        analyzer_model=row.analyzer_model,
        analyzer_prompt_version=row.analyzer_prompt_version,
        analyzer_version=row.analyzer_version,
        analyzer_policy=row.analyzer_policy,
        context_hash=row.context_hash,
        judge_prompt_version=row.judge_prompt_version,
        configured_judge_model=row.configured_judge_model,
        configured_judge_provider=row.configured_judge_provider,
        status=row.status,
        attempt_count=row.attempt_count,
        queue_attempt_count=row.queue_attempt_count,
        next_attempt_at=row.next_attempt_at,
        lease_expires_at=row.lease_expires_at,
        judge_result=row.judge_result,
        judge_model=row.judge_model,
        judge_provider=row.judge_provider,
        judge_run_id=row.judge_run_id,
        judge_run_start_time=row.judge_run_start_time,
        queue_id=row.queue_id,
    )


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


__all__ = [
    "GuardJudgeEvaluationRepository",
    "InMemoryGuardJudgeEvaluationRepository",
    "PostgresGuardJudgeEvaluationRepository",
    "enqueue_guard_judge_job",
]
