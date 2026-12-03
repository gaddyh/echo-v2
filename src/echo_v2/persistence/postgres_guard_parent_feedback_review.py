"""Postgres persistence for Guard parent-feedback review delivery jobs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import TracebackType
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)

from echo_v2.domain.guard_parent_feedback_review import (
    REVIEW_JOB_TERMINAL_STATUSES,
    GuardParentFeedbackReviewJob,
)
from echo_v2.persistence.orm import GuardParentFeedbackReviewJobRow

__all__ = ["PostgresGuardParentFeedbackReviewJobRepository"]


class _SessionContext:
    """Async context manager for session lifecycle (standalone vs shared)."""

    def __init__(self, session: AsyncSession | None, *, owns: bool) -> None:
        if session is None:  # pragma: no cover
            raise RuntimeError("No session available")
        self._session = session
        self._owns = owns

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if not self._owns:
            return
        try:
            if exc_type is None:
                await self._session.commit()
            else:
                await self._session.rollback()
        finally:
            await self._session.close()


def _to_domain(row: GuardParentFeedbackReviewJobRow) -> GuardParentFeedbackReviewJob:
    return GuardParentFeedbackReviewJob(
        id=str(row.id),
        inbound_message_id=row.inbound_message_id,
        notification_action_id=str(row.notification_action_id),
        guardian_user_id=str(row.guardian_user_id),
        child_user_id=str(row.child_user_id),
        guard_type=row.guard_type,
        assessment_id=str(row.assessment_id) if row.assessment_id else None,
        status=row.status,
        attempt_count=row.attempt_count,
        queue_attempt_count=row.queue_attempt_count,
        next_attempt_at=row.next_attempt_at,
        lease_expires_at=row.lease_expires_at,
        lease_token=str(row.lease_token) if row.lease_token else None,
        langsmith_run_id=row.langsmith_run_id,
        queue_id=row.queue_id,
        skip_reason=row.skip_reason,
        last_error=row.last_error,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _fenced(
    row: GuardParentFeedbackReviewJobRow | None,
    *,
    lease_token: str,
    now: datetime,
) -> bool:
    return bool(
        row is not None
        and row.status in ("running", "queue_pending")
        and str(row.lease_token) == lease_token
        and row.lease_expires_at is not None
        and row.lease_expires_at > now
    )


class PostgresGuardParentFeedbackReviewJobRepository:
    """Durable review-delivery jobs (judge-outbox claim/lease semantics).

    Supports standalone mode (own session per call) and UoW mode (shared
    session — the enclosing unit of work owns the transaction boundary)
    so the enqueue participates atomically in the feedback-handler
    transaction.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._shared_session = session

    def _session(self) -> _SessionContext:
        if self._shared_session is not None:
            return _SessionContext(self._shared_session, owns=False)
        return _SessionContext(self._session_factory(), owns=True)

    async def enqueue_negative_review(
        self,
        *,
        inbound_message_id: str,
        notification_action_id: str,
        guardian_user_id: str,
        child_user_id: str,
        guard_type: str,
        assessment_id: str | None,
    ) -> None:
        async with self._session() as session:
            await session.execute(
                pg_insert(GuardParentFeedbackReviewJobRow)
                .values(
                    inbound_message_id=inbound_message_id,
                    notification_action_id=UUID(notification_action_id),
                    guardian_user_id=UUID(guardian_user_id),
                    child_user_id=UUID(child_user_id),
                    guard_type=guard_type,
                    assessment_id=UUID(assessment_id) if assessment_id else None,
                    status="pending",
                )
                .on_conflict_do_nothing(
                    constraint="guard_parent_feedback_review_jobs_inbound_key"
                )
            )

    async def claim_due(
        self, *, limit: int = 5, lease_seconds: int = 300
    ) -> list[GuardParentFeedbackReviewJob]:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(GuardParentFeedbackReviewJobRow)
                        .where(
                            GuardParentFeedbackReviewJobRow.status.in_(
                                ("pending", "queue_pending", "running")
                            ),
                            GuardParentFeedbackReviewJobRow.next_attempt_at <= now,
                            (
                                GuardParentFeedbackReviewJobRow.lease_expires_at.is_(
                                    None
                                )
                                | (
                                    GuardParentFeedbackReviewJobRow.lease_expires_at
                                    <= now
                                )
                            ),
                        )
                        .order_by(
                            GuardParentFeedbackReviewJobRow.next_attempt_at,
                            GuardParentFeedbackReviewJobRow.created_at,
                        )
                        .limit(limit)
                        .with_for_update(skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            jobs: list[GuardParentFeedbackReviewJob] = []
            for row in rows:
                row.status = "running"
                row.lease_token = str(uuid4())
                row.lease_expires_at = now + timedelta(seconds=lease_seconds)
                if row.langsmith_run_id:
                    row.queue_attempt_count += 1
                else:
                    row.attempt_count += 1
                row.updated_at = now
                jobs.append(_to_domain(row))
            await session.commit()
            return jobs

    async def mark_run_created(
        self,
        job_id: str,
        *,
        lease_token: str,
        langsmith_run_id: str,
        queue_id: str,
    ) -> bool:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardParentFeedbackReviewJobRow)
                    .where(GuardParentFeedbackReviewJobRow.id == UUID(job_id))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if not _fenced(row, lease_token=lease_token, now=now):
                await session.rollback()
                return False
            assert row is not None
            row.langsmith_run_id = langsmith_run_id
            row.queue_id = queue_id
            row.status = "queue_pending"
            row.next_attempt_at = now
            row.updated_at = now
            await session.commit()
            return True

    async def mark_completed(self, job_id: str, *, lease_token: str) -> bool:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardParentFeedbackReviewJobRow)
                    .where(GuardParentFeedbackReviewJobRow.id == UUID(job_id))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if not _fenced(row, lease_token=lease_token, now=now):
                await session.rollback()
                return False
            assert row is not None
            row.status = "completed"
            row.lease_expires_at = None
            row.lease_token = None
            row.last_error = None
            row.updated_at = now
            await session.commit()
            return True

    async def skip(self, job_id: str, *, lease_token: str, reason: str) -> bool:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardParentFeedbackReviewJobRow)
                    .where(GuardParentFeedbackReviewJobRow.id == UUID(job_id))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if not _fenced(row, lease_token=lease_token, now=now):
                await session.rollback()
                return False
            assert row is not None
            row.status = "skipped"
            row.skip_reason = reason[:500]
            row.lease_expires_at = None
            row.lease_token = None
            row.updated_at = now
            await session.commit()
            return True

    async def retry_or_fail(
        self,
        job: GuardParentFeedbackReviewJob,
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
                    select(GuardParentFeedbackReviewJobRow)
                    .where(GuardParentFeedbackReviewJobRow.id == UUID(job.id))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if not _fenced(row, lease_token=job.lease_token or "", now=now):
                await session.rollback()
                return False
            assert row is not None
            row.status = status if attempts < max_attempts else "failed"
            row.last_error = error[:500]
            row.lease_expires_at = None
            row.lease_token = None
            row.next_attempt_at = now + timedelta(seconds=backoff_seconds)
            row.updated_at = now
            await session.commit()
            return True

    async def expire_before(self, *, cutoff: datetime) -> int:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            result = await session.execute(
                select(GuardParentFeedbackReviewJobRow)
                .where(
                    GuardParentFeedbackReviewJobRow.status.notin_(
                        REVIEW_JOB_TERMINAL_STATUSES
                    ),
                    GuardParentFeedbackReviewJobRow.created_at < cutoff,
                )
                .with_for_update(skip_locked=True)
            )
            rows = list(result.scalars().all())
            for row in rows:
                row.status = "expired"
                row.skip_reason = "retention_expired"
                row.lease_expires_at = None
                row.lease_token = None
                row.updated_at = now
            await session.commit()
            return len(rows)

    async def cleanup_terminal_before(
        self, *, cutoff: datetime, limit: int = 500
    ) -> int:
        async with self._session_factory() as session:
            old_ids = list(
                (
                    await session.execute(
                        select(GuardParentFeedbackReviewJobRow.id)
                        .where(
                            GuardParentFeedbackReviewJobRow.status.in_(
                                REVIEW_JOB_TERMINAL_STATUSES
                            ),
                            GuardParentFeedbackReviewJobRow.created_at < cutoff,
                        )
                        .order_by(GuardParentFeedbackReviewJobRow.created_at)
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
                delete(GuardParentFeedbackReviewJobRow).where(
                    GuardParentFeedbackReviewJobRow.id.in_(old_ids)
                )
            )
            await session.commit()
            return len(old_ids)

    async def stats(self) -> dict[str, int]:
        async with self._session_factory() as session:
            result = await session.execute(
                select(
                    GuardParentFeedbackReviewJobRow.status,
                    GuardParentFeedbackReviewJobRow.skip_reason,
                    func.count(GuardParentFeedbackReviewJobRow.id),
                ).group_by(
                    GuardParentFeedbackReviewJobRow.status,
                    GuardParentFeedbackReviewJobRow.skip_reason,
                )
            )
            counters: dict[str, int] = {}
            for status, skip_reason, count in result.all():
                counters[f"status_{status}"] = (
                    counters.get(f"status_{status}", 0) + count
                )
                if status == "skipped" and skip_reason:
                    key = f"skipped_{skip_reason}"
                    counters[key] = counters.get(key, 0) + count
            return counters
