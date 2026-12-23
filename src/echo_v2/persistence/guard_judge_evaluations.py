"""Postgres outbox for durable run-level Guard judge evaluations."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID, uuid4

from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.domain.guard_judge_evaluation import (
    GuardJudgeJobPayload,
    GuardJudgeOutboxJob,
)
from echo_v2.persistence.orm import GuardJudgeEvaluationRow


class GuardJudgeEvaluationRepository(Protocol):
    async def claim_due(
        self, *, limit: int = 20, lease_seconds: int = 300
    ) -> list[GuardJudgeOutboxJob]: ...

    async def reserve_daily_budget(
        self,
        job: GuardJudgeOutboxJob,
        *,
        daily_limit_usd: float | None,
        reservation_usd: float,
    ) -> bool: ...

    async def defer_for_budget(self, job: GuardJudgeOutboxJob) -> bool: ...

    async def save_judgment(
        self,
        job_id: str,
        *,
        lease_token: str,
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
    ) -> bool: ...

    async def mark_completed(self, job_id: str, *, lease_token: str) -> bool: ...

    async def retry_or_fail(
        self,
        job: GuardJudgeOutboxJob,
        *,
        error: str,
        max_attempts: int,
        backoff_seconds: int,
        queue_stage: bool = False,
    ) -> bool: ...

    async def skip(self, job: GuardJudgeOutboxJob, *, reason: str) -> bool: ...

    async def latest_snapshot_for_assessment(
        self, *, guard_type: str, assessment_id: str
    ) -> GuardJudgeOutboxJob | None:
        """Return the most recent judge job snapshot for an assessment.

        Read-only recovery source for the parent-feedback review worker:
        ``serialized_input`` is the byte-exact analyzer input captured at
        assessment time. Judge snapshots are sampled and retention-bound —
        this is a best-effort source, never a dependency.
        """
        ...

    async def cleanup_terminal_before(
        self, *, cutoff: datetime, limit: int = 500
    ) -> int: ...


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
            situation_key=payload.situation_key,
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
        .on_conflict_do_nothing(
            index_elements=[
                GuardJudgeEvaluationRow.child_user_id,
                GuardJudgeEvaluationRow.guard_type,
                GuardJudgeEvaluationRow.assessment_id,
                GuardJudgeEvaluationRow.judge_prompt_version,
                text("COALESCE(situation_key, '')"),
            ]
        )
    )


_BUDGET_LOCK_KEY = 0x4543484F5F474A42


class PostgresGuardJudgeEvaluationRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def claim_due(
        self, *, limit: int = 20, lease_seconds: int = 300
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
                row.lease_token = str(uuid4())
                row.lease_expires_at = now + timedelta(seconds=lease_seconds)
                if row.judge_result is None:
                    row.attempt_count += 1
                else:
                    row.queue_attempt_count += 1
                row.updated_at = now
                jobs.append(_to_job(row))
            await session.commit()
            return jobs

    async def reserve_daily_budget(
        self,
        job: GuardJudgeOutboxJob,
        *,
        daily_limit_usd: float | None,
        reservation_usd: float,
    ) -> bool:
        now = datetime.now(timezone.utc)
        today = now.date()
        async with self._session_factory() as session:
            await session.execute(select(func.pg_advisory_xact_lock(_BUDGET_LOCK_KEY)))
            row = (
                await session.execute(
                    select(GuardJudgeEvaluationRow)
                    .where(GuardJudgeEvaluationRow.id == UUID(job.id))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if (
                row is None
                or row.status != "running"
                or str(row.lease_token) != job.lease_token
                or row.lease_expires_at is None
                or row.lease_expires_at <= now
            ):
                await session.rollback()
                return False
            if daily_limit_usd is None:
                await session.commit()
                return True
            if row.budget_date == today and row.reserved_cost_usd is not None:
                await session.commit()
                return True
            already_reserved = await session.scalar(
                select(
                    func.coalesce(
                        func.sum(GuardJudgeEvaluationRow.reserved_cost_usd), 0
                    )
                ).where(GuardJudgeEvaluationRow.budget_date == today)
            )
            reserved = Decimal(str(already_reserved or 0))
            amount = Decimal(str(reservation_usd))
            if reserved + amount > Decimal(str(daily_limit_usd)):
                await session.rollback()
                return False
            row.budget_date = today
            row.reserved_cost_usd = amount
            row.updated_at = now
            await session.commit()
            return True

    async def defer_for_budget(self, job: GuardJudgeOutboxJob) -> bool:
        now = datetime.now(timezone.utc)
        tomorrow = datetime.combine(
            now.date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc
        )
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardJudgeEvaluationRow)
                    .where(GuardJudgeEvaluationRow.id == UUID(job.id))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if (
                row is None
                or row.status != "running"
                or str(row.lease_token) != job.lease_token
                or row.lease_expires_at is None
                or row.lease_expires_at <= now
            ):
                await session.rollback()
                return False
            row.status = "pending"
            row.next_attempt_at = tomorrow
            row.lease_expires_at = None
            row.lease_token = None
            row.last_error = "daily cost limit reached"
            row.updated_at = now
            await session.commit()
            return True

    async def save_judgment(
        self,
        job_id: str,
        *,
        lease_token: str,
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
    ) -> bool:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardJudgeEvaluationRow)
                    .where(GuardJudgeEvaluationRow.id == UUID(job_id))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if (
                row is None
                or row.status != "running"
                or str(row.lease_token) != lease_token
                or row.lease_expires_at is None
                or row.lease_expires_at <= now
                or row.judge_result is not None
            ):
                await session.rollback()
                return False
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
            if estimated_cost_usd is not None:
                row.reserved_cost_usd = Decimal(str(estimated_cost_usd))
                row.budget_date = row.budget_date or now.date()
            row.price_version = price_version
            row.queue_id = queue_id
            row.status = "queue_pending" if queue_id else "completed"
            row.lease_expires_at = None
            row.next_attempt_at = now
            row.updated_at = now
            row.lease_token = None
            await session.commit()
            return True

    async def mark_completed(self, job_id: str, *, lease_token: str) -> bool:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardJudgeEvaluationRow)
                    .where(GuardJudgeEvaluationRow.id == UUID(job_id))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if (
                row is None
                or row.judge_result is None
                or row.status != "running"
                or str(row.lease_token) != lease_token
                or row.lease_expires_at is None
                or row.lease_expires_at <= now
            ):
                await session.rollback()
                return False
            row.status = "completed"
            row.lease_expires_at = None
            row.lease_token = None
            row.last_error = None
            row.updated_at = now
            await session.commit()
            return True

    async def retry_or_fail(
        self,
        job: GuardJudgeOutboxJob,
        *,
        error: str,
        max_attempts: int,
        backoff_seconds: int,
        queue_stage: bool = False,
    ) -> bool:
        attempts = job.queue_attempt_count if queue_stage else job.attempt_count
        status = "queue_pending" if queue_stage else "pending"
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardJudgeEvaluationRow)
                    .where(GuardJudgeEvaluationRow.id == UUID(job.id))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if (
                row is None
                or row.status != "running"
                or str(row.lease_token) != job.lease_token
                or row.lease_expires_at is None
                or row.lease_expires_at <= now
            ):
                await session.rollback()
                return False
            row.status = status if attempts < max_attempts else "failed"
            row.last_error = error[:500]
            row.lease_expires_at = None
            row.lease_token = None
            row.next_attempt_at = now + timedelta(seconds=backoff_seconds)
            row.updated_at = now
            await session.commit()
            return True

    async def latest_snapshot_for_assessment(
        self, *, guard_type: str, assessment_id: str
    ) -> GuardJudgeOutboxJob | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardJudgeEvaluationRow)
                    .where(
                        GuardJudgeEvaluationRow.guard_type == guard_type,
                        GuardJudgeEvaluationRow.assessment_id == UUID(assessment_id),
                    )
                    .order_by(GuardJudgeEvaluationRow.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            return _to_job(row)

    async def cleanup_terminal_before(
        self, *, cutoff: datetime, limit: int = 500
    ) -> int:
        async with self._session_factory() as session:
            old_ids = list(
                (
                    await session.execute(
                        select(GuardJudgeEvaluationRow.id)
                        .where(
                            GuardJudgeEvaluationRow.status.in_(
                                ("completed", "failed", "skipped")
                            ),
                            GuardJudgeEvaluationRow.created_at < cutoff,
                        )
                        .order_by(GuardJudgeEvaluationRow.created_at)
                        .limit(limit)
                        .with_for_update(skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            if not old_ids:
                await session.rollback()
                return 0
            await session.execute(
                delete(GuardJudgeEvaluationRow).where(
                    GuardJudgeEvaluationRow.id.in_(old_ids)
                )
            )
            await session.commit()
            return len(old_ids)

    async def skip(self, job: GuardJudgeOutboxJob, *, reason: str) -> bool:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardJudgeEvaluationRow)
                    .where(GuardJudgeEvaluationRow.id == UUID(job.id))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if (
                row is None
                or row.status != "running"
                or str(row.lease_token) != job.lease_token
                or row.lease_expires_at is None
                or row.lease_expires_at <= now
            ):
                await session.rollback()
                return False
            row.status = "skipped"
            row.last_error = reason[:500]
            row.lease_expires_at = None
            row.lease_token = None
            row.updated_at = now
            await session.commit()
            return True


class InMemoryGuardJudgeEvaluationRepository:
    def __init__(self) -> None:
        self.jobs: list[GuardJudgeOutboxJob] = []
        self._budget_lock = asyncio.Lock()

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
            payload.situation_key or "",
        )
        if any(
            (
                job.child_user_id,
                job.guard_type,
                job.assessment_id,
                job.judge_prompt_version,
                job.situation_key or "",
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
                situation_key=payload.situation_key,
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
                created_at=datetime.now(timezone.utc),
            )
        )

    async def claim_due(
        self, *, limit: int = 20, lease_seconds: int = 300
    ) -> list[GuardJudgeOutboxJob]:
        if limit <= 0:
            return []
        claimed = []
        now = datetime.now(timezone.utc)
        for index, job in enumerate(self.jobs):
            if job.status not in {"pending", "queue_pending", "running"}:
                continue
            if job.next_attempt_at is not None and job.next_attempt_at > now:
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
                lease_token=str(uuid4()),
                lease_expires_at=now + timedelta(seconds=lease_seconds),
            )
            self.jobs[index] = claimed_job
            claimed.append(claimed_job)
            if len(claimed) >= limit:
                break
        return claimed

    async def latest_snapshot_for_assessment(
        self, *, guard_type: str, assessment_id: str
    ) -> GuardJudgeOutboxJob | None:
        matches = [
            job
            for job in self.jobs
            if job.guard_type == guard_type and job.assessment_id == assessment_id
        ]
        if not matches:
            return None
        return max(
            matches,
            key=lambda job: job.created_at or datetime.min.replace(tzinfo=timezone.utc),
        )

    async def reserve_daily_budget(
        self,
        job: GuardJudgeOutboxJob,
        *,
        daily_limit_usd: float | None,
        reservation_usd: float,
    ) -> bool:
        async with self._budget_lock:
            current_day = datetime.now(timezone.utc).date()
            reserved = sum(
                item.reserved_cost_usd or 0
                for item in self.jobs
                if item.budget_date == current_day
            )
            current = next((item for item in self.jobs if item.id == job.id), None)
            if (
                current is None
                or current.lease_token != job.lease_token
                or current.lease_expires_at is None
                or current.lease_expires_at <= datetime.now(timezone.utc)
            ):
                return False
            if daily_limit_usd is None:
                return True
            if (
                current.budget_date == current_day
                and current.reserved_cost_usd is not None
            ):
                return True
            if (
                daily_limit_usd is not None
                and reserved + reservation_usd > daily_limit_usd
            ):
                return False
            self._update(
                job.id,
                budget_date=current_day,
                reserved_cost_usd=reservation_usd,
            )
            return True

    async def defer_for_budget(self, job: GuardJudgeOutboxJob) -> bool:
        current = next((item for item in self.jobs if item.id == job.id), None)
        now = datetime.now(timezone.utc)
        if (
            current is None
            or current.lease_token != job.lease_token
            or current.lease_expires_at is None
            or current.lease_expires_at <= now
        ):
            return False
        tomorrow = datetime.combine(
            now.date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc
        )
        self._update(
            job.id,
            status="pending",
            next_attempt_at=tomorrow,
            lease_expires_at=None,
            lease_token=None,
            last_error="daily cost limit reached",
        )
        return True

    async def save_judgment(
        self, job_id: str, *, lease_token: str, **values: Any
    ) -> bool:
        for index, job in enumerate(self.jobs):
            if (
                job.id == job_id
                and job.lease_token == lease_token
                and job.lease_expires_at is not None
                and job.lease_expires_at > datetime.now(timezone.utc)
                and job.judge_result is None
            ):
                result = values["result"]
                actual = values["estimated_cost_usd"]
                actual = float(actual) if actual is not None else None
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
                    lease_token=None,
                    reserved_cost_usd=(
                        actual if actual is not None else job.reserved_cost_usd
                    ),
                )
                return True
        return False

    async def mark_completed(self, job_id: str, *, lease_token: str) -> bool:
        current = next((job for job in self.jobs if job.id == job_id), None)
        if (
            current is None
            or current.lease_token != lease_token
            or current.lease_expires_at is None
            or current.lease_expires_at <= datetime.now(timezone.utc)
        ):
            return False
        self._update(
            job_id,
            status="completed",
            lease_expires_at=None,
            lease_token=None,
            last_error=None,
        )
        return True

    async def retry_or_fail(
        self,
        job: GuardJudgeOutboxJob,
        *,
        error: str,
        max_attempts: int,
        backoff_seconds: int,
        queue_stage: bool = False,
    ) -> bool:
        current = next((item for item in self.jobs if item.id == job.id), None)
        if (
            current is None
            or current.lease_token != job.lease_token
            or current.lease_expires_at is None
            or current.lease_expires_at <= datetime.now(timezone.utc)
        ):
            return False
        attempts = job.queue_attempt_count if queue_stage else job.attempt_count
        self._update(
            job.id,
            status=("queue_pending" if queue_stage else "pending")
            if attempts < max_attempts
            else "failed",
            lease_expires_at=None,
            lease_token=None,
            next_attempt_at=datetime.now(timezone.utc)
            + timedelta(seconds=backoff_seconds),
            last_error=error,
        )
        return True

    async def cleanup_terminal_before(
        self, *, cutoff: datetime, limit: int = 500
    ) -> int:
        removed = 0
        retained = []
        for job in self.jobs:
            expired = (
                job.status in {"completed", "failed", "skipped"}
                and job.created_at is not None
                and job.created_at < cutoff
            )
            if expired and removed < limit:
                removed += 1
            else:
                retained.append(job)
        self.jobs = retained
        return removed

    async def skip(self, job: GuardJudgeOutboxJob, *, reason: str) -> bool:
        current = next((item for item in self.jobs if item.id == job.id), None)
        if (
            current is None
            or current.lease_token != job.lease_token
            or current.lease_expires_at is None
            or current.lease_expires_at <= datetime.now(timezone.utc)
        ):
            return False
        self._update(
            job.id,
            status="skipped",
            lease_expires_at=None,
            lease_token=None,
            last_error=reason,
        )
        return True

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
        situation_key=row.situation_key,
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
        lease_token=str(row.lease_token) if row.lease_token is not None else None,
        created_at=row.created_at,
        reserved_cost_usd=(
            float(row.reserved_cost_usd) if row.reserved_cost_usd is not None else None
        ),
        budget_date=row.budget_date,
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
